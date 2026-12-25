package main

import (
	"bytes"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math/rand"
	"net/http"
	"net/url"
	"os"
	"os/user"
	"runtime"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"
)

const wsMax = 1024 * 1024

// processInst names this process to the server: jobs parked by a session of
// another process can never be answered, so the server fails them at once.
var processInst = fmt.Sprintf("%016x", rand.Uint64())

// Overridable so tests can trust httptest's certificate. Production keeps
// the default verification. The session cache lives as long as the process,
// so a reconnect resumes TLS instead of a full handshake; every account's
// session shares it, so it holds one ticket per server (default size, 64).
var tlsConfig = &tls.Config{MinVersion: tls.VersionTLS12, ClientSessionCache: tls.NewLRUClientSessionCache(0)}

type session struct {
	cfg           *agentConfig
	mu            sync.Mutex
	writeMu       sync.Mutex // one websocket writer at a time (gorilla)
	conn          *websocket.Conn
	stop          chan struct{}
	ended         bool // permanent shutdown, not a reconnect
	wake          chan int
	jobs          *jobHub
	status        string
	ready         bool
	results       []jobRes
	ctrl          []any    // pings, pongs and stats, sent by the writer ahead of results
	refusals      []jobRes // refusals that found the queue full and no link
	resultSeq     uint64
	resultSpace   *sync.Cond
	resultReady   *sync.Cond
	droppedChunks map[string]bool
	nextUpdate    time.Time
	ptys          *ptyHub
	unread        func() int // frames the pump has not read yet, while it runs
	connAt        time.Time  // when conn's dial started
	wakeAt        time.Time  // the latest resume or network notification
	wakeReason    int        // its reason, until fireWake takes it
	wakeTimer     *time.Timer
	saved         chan struct{} // closed once the latest token save is done
}

// Chunks leave this many result slots free for terminal results.
const streamReserve = 16

// reserveUpdateAdmission pauses job intake and verifies nothing is in flight.
// The hold must span swapAndRelaunch plus process exit: intake refusal makes
// the invariant durable for the minutes between the reservation and the
// exit, instead of a one-off idle check racing the pump.
func (s *session) reserveUpdateAdmission() (hold func(), ok bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.ended || isStopped(s.stop) || len(s.results) != 0 || len(s.refusals) != 0 || s.savingLocked() {
		return nil, false
	}
	// Frames waiting unread would be dropped by the exit.
	if s.unread != nil && s.unread() != 0 {
		return nil, false
	}
	s.jobs.mu.Lock()
	defer s.jobs.mu.Unlock()
	if len(s.jobs.live) != 0 || xferActive(s) {
		return nil, false
	}
	s.jobs.paused = true
	return func() {
		s.jobs.mu.Lock()
		s.jobs.paused = false
		s.jobs.mu.Unlock()
	}, true
}

// agentOS names this build's system in hello and in its binaries' names.
func agentOS() string {
	if runtime.GOOS == "darwin" {
		return "macos"
	}
	return "windows"
}

func archSKU() string {
	if runtime.GOARCH == "arm64" {
		return agentOS() + "-arm64"
	}
	return agentOS() + "-amd64"
}

func hostnameUser() (string, string) {
	host, _ := os.Hostname()
	if host == "" {
		host = agentOS()
	}
	u := os.Getenv("USERNAME")
	if u == "" {
		if cu, err := user.Current(); err == nil {
			u = cu.Username
		}
	}
	if i := strings.LastIndexAny(u, `/\`); i >= 0 {
		u = u[i+1:]
	}
	if u == "" {
		u = "user"
	}
	return host, u
}

func connectURL(base string) (string, error) {
	u, err := url.Parse(strings.TrimRight(base, "/"))
	if err != nil {
		return "", err
	}
	if u.Scheme != "https" && u.Scheme != "wss" {
		return "", fmt.Errorf("https required")
	}
	u.Scheme = "wss"
	// Keep a path prefix (Fuse served under one), as the update fetch does.
	u.Path = strings.TrimRight(u.Path, "/") + "/agent/v1/connect"
	u.RawQuery = ""
	u.Fragment = ""
	return u.String(), nil
}

func dialAgent(raw string) (*websocket.Conn, error) {
	ws, err := connectURL(raw)
	if err != nil {
		return nil, err
	}
	d := websocket.Dialer{
		HandshakeTimeout: connectTimeout * time.Millisecond,
		TLSClientConfig:  tlsConfig,
		WriteBufferSize:  64 << 10,
	}
	hdr := http.Header{}
	hdr.Set("User-Agent", "fuse-agent/"+version)
	conn, _, err := d.Dial(ws, hdr)
	if err != nil {
		return nil, err
	}
	conn.SetReadLimit(wsMax)
	// Default handler answers pings from the reader, so a full inbound queue
	// stalls the pong past the server's ping budget and the socket is closed.
	conn.SetPingHandler(func(data string) error {
		return conn.WriteControl(websocket.PongMessage, []byte(data), time.Now().Add(ioTimeoutMS*time.Millisecond))
	})
	conn.SetPongHandler(func(string) error { return nil })
	return conn, nil
}

// writeTimeout grows with the frame, so a large one on a slow uplink is not
// cut and retried forever at the head of the queue: ioTimeoutMS plus
// writeMinRate for the bytes, at most writeMaxMS for a peer that only
// trickles.
const (
	writeMinRate = 16 << 10 // bytes per second
	writeMaxMS   = 120000
)

func writeTimeout(n int) time.Duration {
	return min(ioTimeoutMS*time.Millisecond+time.Duration(n)*time.Second/writeMinRate, writeMaxMS*time.Millisecond)
}

// wireJSON is v's frame. Unlike json.Marshal it leaves < > & as they are:
// output full of them would otherwise grow 6 bytes for each.
func wireJSON(v any) ([]byte, error) {
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return nil, err
	}
	return bytes.TrimSuffix(b.Bytes(), []byte("\n")), nil
}

func (s *session) write(conn *websocket.Conn, v any) error {
	b, err := wireJSON(v)
	if err != nil {
		return err
	}
	s.writeMu.Lock()
	defer s.writeMu.Unlock()
	conn.SetWriteDeadline(time.Now().Add(writeTimeout(len(b))))
	return conn.WriteMessage(websocket.TextMessage, b)
}

func (s *session) writeBinary(conn *websocket.Conn, b []byte) error {
	s.writeMu.Lock()
	defer s.writeMu.Unlock()
	conn.SetWriteDeadline(time.Now().Add(writeTimeout(len(b))))
	return conn.WriteMessage(websocket.BinaryMessage, b)
}

// kickWriter wakes the writer for terminal output. Taking s.mu orders it
// after the writer's pending check, so the wakeup is never lost.
func (s *session) kickWriter() {
	s.mu.Lock()
	s.condsLocked()
	s.resultReady.Broadcast()
	s.mu.Unlock()
}

func (s *session) sendJSON(v any) error {
	s.mu.Lock()
	c := s.conn
	s.mu.Unlock()
	if c == nil {
		return io.ErrClosedPipe
	}
	return s.write(c, v)
}

// ctrlMax bounds control frames held while the writer is busy; beyond it a
// new one is dropped (the next ping, pong or stats tick replaces it).
const ctrlMax = 8

// sendCtrl hands a ping, pong or stats frame to the writer, so the pump
// never waits behind a slow write and cancels and jobs keep flowing.
func (s *session) sendCtrl(v any) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.conn == nil {
		return io.ErrClosedPipe
	}
	s.condsLocked()
	if len(s.ctrl) < ctrlMax {
		s.ctrl = append(s.ctrl, v)
		s.resultReady.Signal()
	}
	return nil
}

// condsLocked creates the queue conditions on first use (s.mu held).
func (s *session) condsLocked() {
	if s.resultSpace == nil {
		s.resultSpace = sync.NewCond(&s.mu)
		s.resultReady = sync.NewCond(&s.mu)
	}
}

func (s *session) enqueueLocked(res jobRes) {
	s.resultSeq++
	res.seq = s.resultSeq
	s.results = append(s.results, res)
	s.resultReady.Signal()
}

// Job results survive a connection flap and must never precede hello_ok.
// The hub's in-flight limit bounds this queue during disconnection. Only
// the connection's writer goroutine touches the network.
func (s *session) sendResult(res jobRes) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.condsLocked()
	for !s.ended && len(s.results) >= maxJobs {
		s.resultSpace.Wait()
	}
	if s.ended {
		return
	}
	if res.T == "res" && s.droppedChunks[res.ID] {
		res.Truncated = true
		delete(s.droppedChunks, res.ID)
	}
	s.enqueueLocked(res)
}

// markOutputLost flags id's coming result truncated (sendResult).
func (s *session) markOutputLost(id string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.droppedChunks == nil {
		s.droppedChunks = make(map[string]bool)
	}
	s.droppedChunks[id] = true
}

// chunkMerge caps a queued chunk that later output of its stream is
// appended to.
const chunkMerge = 32 << 10

// mergeChunkLocked appends data to id's last queued entry when that is a
// chunk of the same stream with room, so a chatty pipe does not cost a frame
// per read. Never results[0]: the writer may be sending it unlocked.
func (s *session) mergeChunkLocked(id, stream, data string) bool {
	for i := len(s.results) - 1; i > 0; i-- {
		r := &s.results[i]
		if r.ID != id {
			continue
		}
		if r.T != "chunk" || r.Stream != stream || len(r.Data)+len(data) > chunkMerge {
			return false
		}
		r.Data += data
		return true
	}
	return false
}

// sendChunk waits for room like the C connector (the command blocks on its
// pipe meanwhile), leaving streamReserve slots for terminal results. It
// gives up - flagging the job's result truncated - once stop closes or
// until passes, so a dead link cannot hold the job past its deadline.
func (s *session) sendChunk(id, stream, data string, stop <-chan struct{}, until time.Time) {
	if data == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.condsLocked()
	if s.mergeChunkLocked(id, stream, data) {
		return
	}
	if len(s.results) >= maxJobs-streamReserve {
		// Besides room (drainResults), stop and the deadline wake the wait.
		wake := func() {
			s.mu.Lock()
			s.resultSpace.Broadcast()
			s.mu.Unlock()
		}
		t := time.AfterFunc(time.Until(until), wake)
		defer t.Stop()
		if stop != nil {
			done := make(chan struct{})
			defer close(done)
			go func() {
				select {
				case <-stop:
					wake()
				case <-done:
				}
			}()
		}
	}
	for len(s.results) >= maxJobs-streamReserve {
		if s.ended || isStopped(stop) || !time.Now().Before(until) {
			if s.droppedChunks == nil {
				s.droppedChunks = make(map[string]bool)
			}
			s.droppedChunks[id] = true
			return
		}
		s.resultSpace.Wait()
	}
	s.enqueueLocked(jobRes{V: 1, T: "chunk", ID: id, Stream: stream, Data: data})
}

// Refusals run on the pump, which must never wait for queue space or a
// write (the writer may hold writeMu for writeMaxMS): with results full one
// is held for the writer, which queues it as soon as a send makes room.
// Dropped, the server would wait out its own timeout on a job that never
// ran.
func (s *session) sendRefusal(id, reason string) {
	res := jobRes{V: 1, T: "res", ID: id, Exit: 1, Error: reason, TerminationConfirmed: true}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.condsLocked()
	if len(s.results) < maxJobs {
		s.enqueueLocked(res)
		return
	}
	s.refusals = append(s.refusals, res)
	s.resultReady.Signal()
}

// queueRefusalsLocked moves held refusals into results as room allows
// (s.mu held).
func (s *session) queueRefusalsLocked() {
	for len(s.refusals) > 0 && len(s.results) < maxJobs {
		s.enqueueLocked(s.refusals[0])
		s.refusals[0] = jobRes{}
		s.refusals = s.refusals[1:]
	}
}

// ptyRoundAfter is how many result bytes the writer sends between terminal
// rounds, so a streaming job never freezes a terminal.
const ptyRoundAfter = 64 << 10

// heldJobs lists the jobs still held here for hello, each once: running, or
// ended with output or a result not sent yet (never nil: the server reads a
// list). Live jobs first: a job queues its result before it leaves live.
func (s *session) heldJobs() []string {
	ids, seen := []string{}, map[string]bool{}
	add := func(id string) {
		if !seen[id] {
			seen[id] = true
			ids = append(ids, id)
		}
	}
	s.jobs.mu.Lock()
	for id := range s.jobs.live {
		add(id)
	}
	s.jobs.mu.Unlock()
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, r := range s.results {
		add(r.ID)
	}
	for _, r := range s.refusals {
		add(r.ID)
	}
	return ids
}

// nextResultLocked picks the result to send: the first one that is not a
// chunk and has none of its own job's chunks ahead of it, so a short result
// never waits behind another job's stream; else the oldest. A chunk is only
// ever sent from index 0.
func (s *session) nextResultLocked() int {
	var streaming map[string]bool
	for i, r := range s.results {
		if r.T == "chunk" {
			if streaming == nil {
				streaming = map[string]bool{}
			}
			streaming[r.ID] = true
		} else if !streaming[r.ID] {
			return i
		}
	}
	return 0
}

// drainResults sends queued results (nextResultLocked's order), popping each
// only after its send succeeded, and returns after ptyRoundAfter bytes.
// Called with s.mu held; send runs without it, so producers and pings never
// wait on the network. A result popped meanwhile (the link was replaced) is
// not popped twice.
func (s *session) drainResults(send func(jobRes) error) error {
	for sent := 0; len(s.results) > 0 && len(s.ctrl) == 0 && sent < ptyRoundAfter; {
		res := s.results[s.nextResultLocked()]
		s.mu.Unlock()
		err := send(res)
		s.mu.Lock()
		if err != nil {
			return err
		}
		if i := slices.IndexFunc(s.results, func(r jobRes) bool { return r.seq == res.seq }); i >= 0 {
			s.results = slices.Delete(s.results, i, i+1)
			s.queueRefusalsLocked()
		}
		sent += len(res.Data) + len(res.Out) + len(res.Err)
		if s.resultSpace != nil {
			s.resultSpace.Broadcast()
		}
	}
	return nil
}

// writer delivers queued results on conn until it is replaced or closed,
// and terminal output in bounded rounds when they run out or after every
// ptyRoundAfter bytes of them, so a terminal flood never delays a result and
// a stream never freezes a terminal. A failed write closes conn, so the
// reader errors and the session reconnects at once instead of waiting for a
// ping timeout.
func (s *session) writer(conn *websocket.Conn) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.condsLocked()
	flushPtys := func() error {
		s.mu.Unlock()
		defer s.mu.Lock()
		return s.ptys.flush(func(v any, bin []byte) error {
			if bin != nil {
				return s.writeBinary(conn, bin)
			}
			return s.write(conn, v)
		})
	}
	for s.conn == conn {
		var err error
		s.queueRefusalsLocked()
		if len(s.ctrl) > 0 {
			v := s.ctrl[0]
			s.ctrl[0] = nil
			s.ctrl = s.ctrl[1:]
			s.mu.Unlock()
			err = s.write(conn, v)
			s.mu.Lock()
		} else if len(s.results) > 0 {
			err = s.drainResults(func(res jobRes) error { return s.write(conn, res.wire()) })
			if err == nil && len(s.ctrl) == 0 && s.ptys.pending() {
				err = flushPtys()
			}
		} else if s.ptys.pending() {
			err = flushPtys()
		} else {
			s.resultReady.Wait()
		}
		if err != nil {
			s.mu.Unlock()
			_ = conn.Close()
			s.mu.Lock()
			return
		}
	}
}

// saveToken adds tok to the config at path (in place of old) as it is on
// disk then, without holding up the session: pings go unanswered until the
// pump runs, and the save waits for the config lock and an fsync. Saves run
// one at a time in order, so an older token never lands after a newer one,
// and an update waits for them (savingLocked).
func (s *session) saveToken(path, url, old, tok string) {
	s.mu.Lock()
	prev := s.saved
	done := make(chan struct{})
	s.saved = done
	s.mu.Unlock()
	go func() {
		defer close(done)
		if prev != nil {
			<-prev
		}
		if err := updateConfig(path, func(c *agentConfig) { c.addToken(url, old, tok) }); err != nil {
			log.Printf("fuse-agent: could not save the device token to %s: %v; this connector will need a new install code after it restarts", path, err)
		}
	}()
}

func (s *session) savingLocked() bool {
	if s.saved == nil {
		return false
	}
	select {
	case <-s.saved:
		return false
	default:
		return true
	}
}

// waitSaves returns once every token save so far is on disk.
func (s *session) waitSaves() {
	s.mu.Lock()
	done := s.saved
	s.mu.Unlock()
	if done != nil {
		<-done
	}
}

func (s *session) idleForUpdate() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.ended || isStopped(s.stop) || len(s.results) != 0 || len(s.refusals) != 0 || s.savingLocked() {
		return false
	}
	s.jobs.mu.Lock()
	defer s.jobs.mu.Unlock()
	return len(s.jobs.live) == 0 && !xferActive(s)
}

func (s *session) setStatus(st string) {
	s.mu.Lock()
	s.status = st
	s.mu.Unlock()
	traySetStatus(aggregateStatus())
}

func (s *session) Status() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.status == "" {
		return "offline"
	}
	return s.status
}

func (s *session) closeConn() {
	s.mu.Lock()
	c := s.closeConnLocked()
	s.mu.Unlock()
	if c != nil {
		_ = c.Close()
	}
}

// closeConnLocked detaches the connection and returns it for the caller to
// close once s.mu is released.
func (s *session) closeConnLocked() *websocket.Conn {
	c := s.conn
	s.conn = nil
	s.ready = false
	s.ctrl = nil
	if s.resultReady != nil {
		s.resultReady.Broadcast() // the writer exits
	}
	return c
}

// wakeSettle collects a burst of resume and network notifications (an
// adapter, a VPN or a Wi-Fi roam fires several, a resume two) into one
// reconnect, made once the burst has been quiet this long.
const wakeSettle = 500 * time.Millisecond

func (s *session) requestWake(reason int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.wakeAt = time.Now()
	s.wakeReason = reason
	if s.wakeTimer == nil {
		s.wakeTimer = time.AfterFunc(wakeSettle, s.fireWake)
	} else {
		s.wakeTimer.Reset(wakeSettle)
	}
}

// fireWake ends a settled burst: it drops a connection dialed before the
// burst's last notification (never a newer one) and rings s.wake, which
// holds one wake, so queued ones collapse.
func (s *session) fireWake() {
	s.mu.Lock()
	reason := s.wakeReason
	s.wakeReason = wakeNone
	var c *websocket.Conn
	if reason != wakeNone && s.conn != nil && s.connAt.Before(s.wakeAt) {
		c = s.closeConnLocked()
	}
	s.mu.Unlock()
	if reason == wakeNone {
		return
	}
	select {
	case s.wake <- reason:
	default:
	}
	if c != nil {
		_ = c.Close()
	}
}

// wokeSinceDial: a notification came after the current connection's dial
// started, so the wake s.wake rang is not a stale one.
func (s *session) wokeSinceDial() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.wakeAt.After(s.connAt)
}

// pairOnce runs one hello. With a code, have names the tokens this config
// already holds for the same url; dead returns those the server no longer
// knows.
func pairOnce(cfg *agentConfig, have []string) (dead []string, err error) {
	conn, err := dialAgent(cfg.URL)
	if err != nil {
		return nil, fmt.Errorf("tls connect failed (need outbound HTTPS to %s): %w", cfg.URL, err)
	}
	defer conn.Close()
	host, userName := hostnameUser()
	hello := map[string]any{
		"v": 1, "t": "hello",
		"hostname": host, "user": userName,
		"os": agentOS(), "arch": archSKU(), "ver": version, "inst": processInst,
	}
	if cfg.Code != "" {
		hello["code"] = cfg.Code
		if len(have) > 0 {
			hello["have"] = have
		}
	}
	if cfg.Token != "" {
		hello["token"] = cfg.Token
	}
	conn.SetWriteDeadline(time.Now().Add(ioTimeoutMS * time.Millisecond))
	if err := conn.WriteJSON(hello); err != nil {
		return nil, fmt.Errorf("hello failed: %w", err)
	}
	conn.SetReadDeadline(time.Now().Add(15 * time.Second))
	_, data, err := conn.ReadMessage()
	if err != nil {
		return nil, fmt.Errorf("no hello reply: %w", err)
	}
	var reply map[string]any
	if err := json.Unmarshal(data, &reply); err != nil {
		return nil, fmt.Errorf("pairing failed")
	}
	if fmt.Sprint(reply["t"]) != "hello_ok" {
		errText := fmt.Sprint(reply["error"])
		if errText == "" || errText == "<nil>" {
			errText = "pairing failed"
		}
		return nil, fmt.Errorf("%s", errText)
	}
	if tok, _ := reply["token"].(string); tok != "" {
		cfg.Token = tok
		cfg.Code = ""
	}
	alias, _ := reply["alias"].(string)
	if alias == "" {
		alias = "machine"
	}
	// Only tokens offered in have may be dropped.
	list, _ := reply["dead"].([]any)
	for _, d := range list {
		if tok, _ := d.(string); slices.Contains(have, tok) {
			dead = append(dead, tok)
		}
	}
	log.Printf("fuse-agent: paired as %s", alias)
	return dead, nil
}

// shutdown runs after the last pump, never on a connection flap. No writer
// will free queue space, and a chunk waiting on a gap needs its transfer
// aborted before we join the workers.
func (s *session) shutdown() {
	s.jobs.cancelAll()
	s.mu.Lock()
	s.ended = true
	if s.resultSpace != nil {
		s.resultSpace.Broadcast()
	}
	s.mu.Unlock()
	xferAbortAll(s)
	s.jobs.workers.Wait()
	xferMu.Lock()
	delete(xferGen, s)
	xferMu.Unlock()
	s.waitSaves()
}

// runSession serves one profile until stop closes. It returns true early
// when the account was removed (revokedDropAfter revoked replies in a row):
// the profile is gone from the config and its jobs are cancelled.
func runSession(cfg *agentConfig, stop chan struct{}) (revoked bool) {
	s := &session{
		cfg:  cfg,
		stop: stop,
		wake: make(chan int, 1),
		jobs: newJobHub(),
	}
	s.ptys = newPtyHub(s.kickWriter)
	addSession(s)
	defer removeSession(s)
	defer s.shutdown()
	startWatch()
	host, userName := hostnameUser()
	failIndex := 0
	authBackoff := 0
	strikes := 0
	ever := false
	attempts := 0
	s.setStatus("offline")
	for {
		select {
		case <-stop:
			s.setStatus("offline")
			return
		default:
		}
		attempts++
		wake := 0
		select {
		case wake = <-s.wake:
		default:
		}
		// No update fetch before connecting (an extra HTTPS round trip on
		// every reconnect): the pump checks soon after hello_ok instead.
		if wake == wakeResume {
			log.Printf("fuse-agent: resume detected")
		} else if wake == wakeNetwork {
			log.Printf("fuse-agent: network up")
		}
		if ever || attempts > 1 {
			log.Printf("fuse-agent: reconnect attempt %d", attempts)
		}
		s.setStatus("reconnecting")
		dialed := time.Now()
		conn, err := dialAgent(cfg.URL)
		if err != nil {
			if failIndex < backoffMaxIndex {
				failIndex++
			}
			wait := reconnectBackoffMS(failIndex, rand.Uint32())
			log.Printf("fuse-agent: connect failed; retry in %dms", wait)
			if sleepStop(stop, s.wake, time.Duration(wait)*time.Millisecond) {
				return
			}
			continue
		}
		hello := map[string]any{
			"v": 1, "t": "hello",
			"hostname": host, "user": userName,
			"os": agentOS(), "arch": archSKU(), "ver": version, "inst": processInst,
			// Still open here: the server cancels those it has no session for.
			"ptys": s.ptys.ids(),
			// Commands it started before a restart go on; one missing here is lost.
			"jobs": s.heldJobs(),
		}
		ptyHello(hello)
		if cfg.Code != "" {
			hello["code"] = cfg.Code
		}
		if cfg.Token != "" {
			hello["token"] = cfg.Token
		}
		s.mu.Lock()
		if isStopped(stop) {
			s.mu.Unlock()
			_ = conn.Close()
			return
		}
		s.conn = conn
		s.connAt = dialed
		s.ready = false
		s.mu.Unlock()
		if err := s.sendJSON(hello); err != nil {
			s.closeConn()
			if failIndex < backoffMaxIndex {
				failIndex++
			}
			wait := reconnectBackoffMS(failIndex, rand.Uint32())
			log.Printf("fuse-agent: disconnected (hello failed); reconnecting")
			if sleepStop(stop, s.wake, time.Duration(wait)*time.Millisecond) {
				return
			}
			continue
		}
		conn.SetReadDeadline(time.Now().Add(15 * time.Second))
		_, data, err := conn.ReadMessage()
		if err != nil {
			s.closeConn()
			if failIndex < backoffMaxIndex {
				failIndex++
			}
			wait := reconnectBackoffMS(failIndex, rand.Uint32())
			log.Printf("fuse-agent: disconnected (no hello reply); reconnecting")
			if sleepStop(stop, s.wake, time.Duration(wait)*time.Millisecond) {
				return
			}
			continue
		}
		var reply map[string]any
		_ = json.Unmarshal(data, &reply)
		if fmt.Sprint(reply["t"]) != "hello_ok" {
			errText := fmt.Sprint(reply["error"])
			log.Printf("fuse-agent: %s", errText)
			s.closeConn()
			if strikes = revokedStrikes(strikes, reply); strikes >= revokedDropAfter {
				s.waitSaves()
				s.dropRevoked()
				s.setStatus("offline")
				return true
			}
			// A server that sends "code" says auth outright; older ones are
			// classified by their wording.
			code, _ := reply["code"].(string)
			auth := code == "auth"
			if code == "" {
				auth = strings.Contains(errText, "invalid") || strings.Contains(errText, "expired") || strings.Contains(errText, "token")
			}
			if auth {
				if authBackoff < 60 {
					authBackoff = 60
				} else {
					authBackoff *= 2
					if authBackoff > 600 {
						authBackoff = 600
					}
				}
				if sleepStop(stop, s.wake, time.Duration(authBackoff)*time.Second) {
					return
				}
				continue
			}
			if failIndex < backoffMaxIndex {
				failIndex++
			}
			wait := reconnectBackoffMS(failIndex, rand.Uint32())
			if sleepStop(stop, s.wake, time.Duration(wait)*time.Millisecond) {
				return
			}
			continue
		}
		strikes = 0
		if tok, _ := reply["token"].(string); tok != "" {
			old := cfg.Token
			cfg.Token = tok
			cfg.Code = ""
			s.saveToken(cfg.Path, cfg.URL, old, tok)
		}
		alias, _ := reply["alias"].(string)
		if alias == "" {
			alias = "machine"
		}
		log.Printf("fuse-agent: connected as %s", alias)
		authBackoff = 0
		attempts = 0
		ever = true
		s.setStatus("online")
		s.mu.Lock()
		s.ready = true
		// A server restart drops every session: check for an update soon.
		if soon := time.Now().Add(time.Minute); s.nextUpdate.IsZero() || s.nextUpdate.After(soon) {
			s.nextUpdate = soon
		}
		s.mu.Unlock()
		s.ptys.reconnected()
		go s.writer(conn)
		sessionStart := nowMonoMS()
		replaced, drop, gotFrame := s.pump(conn, stop, cfg)
		s.closeConn()
		s.setStatus("offline")
		if isStopped(stop) {
			return
		}
		// The server forgets its transfers with the session: drop their part files.
		xferAbortAll(s)
		if replaced {
			wait := 120 + rand.Intn(61)
			log.Printf("fuse-agent: replaced by another instance; retrying in %ds", wait)
			if sleepStop(stop, s.wake, time.Duration(wait)*time.Second) {
				return
			}
			continue
		}
		if drop == "resume" {
			log.Printf("fuse-agent: resume detected")
		} else if drop == "network change" {
			log.Printf("fuse-agent: network up")
		}
		failIndex = failIndexAfterSession(failIndex, nowMonoMS()-sessionStart, gotFrame)
		wait := reconnectBackoffMS(failIndex, rand.Uint32())
		log.Printf("fuse-agent: disconnected (%s); reconnecting in %dms", emptyAs(drop, "socket closed"), wait)
		if sleepStop(stop, s.wake, time.Duration(wait)*time.Millisecond) {
			return
		}
		if failIndex == 0 {
			attempts = 0
		}
	}
}

func emptyAs(s, fallback string) string {
	if s == "" {
		return fallback
	}
	return s
}

func (s *session) pump(conn *websocket.Conn, stop chan struct{}, cfg *agentConfig) (replaced bool, drop string, gotFrame bool) {
	var watch connWatch
	connWatchInit(&watch, nowMonoMS(), nowBootMS())
	connWatchGotRx(&watch, nowMonoMS())
	conn.SetReadDeadline(time.Time{})
	type frame struct {
		binary bool
		data   []byte
	}
	incoming := make(chan frame, 8)
	done := make(chan struct{})
	defer close(done)
	go func() {
		// EOF follows every queued frame, including a final cancel or bye.
		defer close(incoming)
		for {
			kind, data, err := conn.ReadMessage()
			if err != nil {
				return
			}
			select {
			case incoming <- frame{kind == websocket.BinaryMessage, data}:
			case <-done:
				return
			}
		}
	}()
	s.mu.Lock()
	s.unread = func() int { return len(incoming) }
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		s.unread = nil
		s.mu.Unlock()
	}()
	// Fires at the next ping/pong deadline (at most 1 s): a fixed 50 ms
	// ticker woke an idle connector 20 times a second.
	timer := time.NewTimer(time.Duration(connWatchWaitMS(&watch, nowMonoMS())) * time.Millisecond)
	defer timer.Stop()
	// The server asks again on the next session if someone still watches.
	var stats statsLoop
	defer stats.stop()
	for {
		select {
		case <-stop:
			return false, "stop", gotFrame
		case wake := <-s.wake:
			if !s.wokeSinceDial() {
				continue
			}
			d, _ := connWatchTick(&watch, nowMonoMS(), nowBootMS(), wake)
			if d != "" {
				return false, d, gotFrame
			}
		case in, ok := <-incoming:
			if !ok {
				return false, "socket closed", gotFrame
			}
			connWatchGotRx(&watch, nowMonoMS())
			gotFrame = true
			if in.binary {
				s.ptys.input(in.data)
				continue
			}
			var msg map[string]any
			if json.Unmarshal(in.data, &msg) != nil {
				continue
			}
			switch fmt.Sprint(msg["t"]) {
			case "job":
				s.jobs.handle(s, msg)
			case "cancel":
				s.jobs.cancel(fmt.Sprint(msg["id"]))
			case "pty_resize":
				s.ptys.resize(jsonStr(msg, "id", ""), jsonInt(msg, "cols", 0), jsonInt(msg, "rows", 0))
			case "pty_ack":
				if n, ok := msg["n"].(float64); ok {
					s.ptys.ack(jsonStr(msg, "id", ""), n)
				}
			case "bye":
				if fmt.Sprint(msg["reason"]) == "replaced" {
					return true, "replaced", gotFrame
				}
				return false, "server bye", gotFrame
			case "ping":
				_ = s.sendCtrl(map[string]any{"v": 1, "t": "pong"})
			case "pong":
			case "stats":
				on, _ := msg["on"].(bool)
				ms, ok := msg["ms"].(float64)
				if !ok {
					ms = 2000
				}
				// Bound to conn: a frame sampled late never reaches the next
				// connection ahead of its hello.
				stats.set(on, int(ms), func(v any) error { return s.write(conn, v) })
			}
		case <-timer.C:
			d, send := connWatchTick(&watch, nowMonoMS(), nowBootMS(), wakeNone)
			if d != "" {
				return false, d, gotFrame
			}
			xferReap(time.Now()) // the timer fires at least once a second
			s.mu.Lock()
			due := !time.Now().Before(s.nextUpdate)
			s.mu.Unlock()
			if due && allIdleForUpdate() {
				s.mu.Lock()
				s.nextUpdate = time.Now().Add(updateEvery)
				s.mu.Unlock()
				// Off the pump: jobs, cancels and pings keep flowing while the
				// manifest and binary download.
				go func() {
					// The restart ends every session: all must admit it.
					err := maybeUpdate(cfg, false, reserveAllUpdateAdmission)
					if errors.Is(err, errUpdateDeferred) {
						s.mu.Lock()
						s.nextUpdate = time.Now().Add(time.Minute)
						s.mu.Unlock()
					}
					logUpdate(err)
				}()
			}
			if send {
				if err := s.sendCtrl(map[string]any{"v": 1, "t": "ping"}); err != nil {
					return false, "io error", gotFrame
				}
				connWatchSentPing(&watch, nowMonoMS())
			}
			timer.Reset(time.Duration(connWatchWaitMS(&watch, nowMonoMS())) * time.Millisecond)
		}
	}
}

func sleepStop(stop chan struct{}, wake chan int, d time.Duration) bool {
	if d <= 0 {
		select {
		case <-stop:
			return true
		default:
			return false
		}
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-stop:
		return true
	case <-wake:
		return false
	case <-t.C:
		return false
	}
}

func isStopped(stop <-chan struct{}) bool {
	select {
	case <-stop:
		return true
	default:
		return false
	}
}

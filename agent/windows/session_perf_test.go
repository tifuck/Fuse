package main

import (
	"bytes"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/gorilla/websocket"
)

// testWS dials a websocket server that hands every frame it reads to got
// (when not nil) until the connection closes.
func testWS(t *testing.T, got chan<- int) *websocket.Conn {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()
		for {
			kind, _, err := c.ReadMessage()
			if err != nil {
				return
			}
			if got != nil {
				got <- kind
			}
		}
	}))
	t.Cleanup(srv.Close)
	conn, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(srv.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	return conn
}

// A job's result goes ahead of other jobs' queued chunks, never ahead of
// its own.
func TestResultOvertakesOtherJobsChunksNotItsOwn(t *testing.T) {
	s := &session{}
	for _, id := range []string{"a", "b", "a", "a"} {
		s.sendResult(jobRes{V: 1, T: "chunk", ID: id, Stream: "out", Data: "x"})
	}
	s.sendRes("b", true, 0, "", "", "")
	s.sendRes("a", true, 0, "", "", "")
	var got []string
	s.mu.Lock()
	err := s.drainResults(func(r jobRes) error { got = append(got, r.T+":"+r.ID); return nil })
	s.mu.Unlock()
	if want := "chunk:a chunk:b res:b chunk:a chunk:a res:a"; err != nil || strings.Join(got, " ") != want {
		t.Fatalf("got %v, want %s", got, want)
	}
}

// Terminal output gets a round after ptyRoundAfter bytes of results, not
// only once a stream has run out.
func TestPtyGetsARoundAfterTheResultBudget(t *testing.T) {
	got := make(chan int, 16)
	conn := testWS(t, got)
	s := &session{}
	s.ptys = newPtyHub(s.kickWriter)
	p, _ := s.ptys.open(testPtyID, 80, 24)
	s.ptys.putOut(p, []byte("$ "))
	for range 4 {
		s.sendResult(jobRes{V: 1, T: "chunk", ID: "job", Stream: "out", Data: strings.Repeat("x", 32<<10)})
	}
	s.mu.Lock()
	s.conn, s.ready = conn, true
	s.mu.Unlock()
	defer s.closeConn()
	go s.writer(conn)
	var kinds []int
	for range 5 {
		select {
		case k := <-got:
			kinds = append(kinds, k)
		case <-time.After(2 * time.Second):
			t.Fatalf("only %v delivered", kinds)
		}
	}
	tx, bin := websocket.TextMessage, websocket.BinaryMessage
	if fmt.Sprint(kinds) != fmt.Sprint([]int{tx, tx, bin, tx, tx}) {
		t.Fatalf("frame kinds %v: the terminal waited for the whole stream", kinds)
	}
}

// A refusal meeting a full queue while the writer holds writeMu (a slow
// link) neither waits nor writes: it is held, never dropped, and queued as
// sends make room.
func TestRefusalWithAFullQueueDoesNotBlock(t *testing.T) {
	s := &session{conn: &websocket.Conn{}, ready: true}
	for range maxJobs {
		s.results = append(s.results, jobRes{T: "res", ID: "busy"})
	}
	s.writeMu.Lock()
	defer s.writeMu.Unlock()
	done := make(chan struct{})
	go func() {
		for i := range 100 {
			s.sendRefusal(fmt.Sprint("job", i), "busy")
		}
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("refusal waited for the writer")
	}
	if len(s.refusals) != 100 {
		t.Fatalf("refusals held: %d", len(s.refusals))
	}
	var got []string
	s.mu.Lock()
	_ = s.drainResults(func(r jobRes) error { got = append(got, r.ID); return nil })
	s.mu.Unlock()
	if len(got) != maxJobs+100 || got[maxJobs] != "job0" || got[len(got)-1] != "job99" || len(s.refusals) != 0 {
		t.Fatalf("refusals not delivered: %d sent, %d held", len(got), len(s.refusals))
	}
}

func connIs(s *session, c *websocket.Conn) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.conn == c
}

// A burst of notifications drops the connection once, after it settles,
// and leaves one wake for the reconnect loop; the connection made after it
// stays up.
func TestWakeBurstReconnectsOnce(t *testing.T) {
	s := &session{wake: make(chan int, 1)}
	old := testWS(t, nil)
	s.conn, s.connAt = old, time.Now()
	for range 5 {
		s.requestWake(wakeNetwork)
		time.Sleep(50 * time.Millisecond)
	}
	if !connIs(s, old) {
		t.Fatal("dropped before the burst settled")
	}
	time.Sleep(wakeSettle + 500*time.Millisecond)
	if !connIs(s, nil) || len(s.wake) != 1 {
		t.Fatalf("settled burst: conn dropped %v, wakes %d", connIs(s, nil), len(s.wake))
	}
	if w := <-s.wake; w != wakeNetwork {
		t.Fatalf("wake reason %d", w)
	}
	fresh := testWS(t, nil)
	s.mu.Lock()
	s.conn, s.connAt = fresh, time.Now()
	s.mu.Unlock()
	time.Sleep(wakeSettle + 500*time.Millisecond)
	if !connIs(s, fresh) || len(s.wake) != 0 {
		t.Fatal("one burst reconnected twice")
	}
}

func TestShutdownUnblocksFullResultQueue(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		s := &session{jobs: newJobHub(), results: make([]jobRes, maxJobs)}
		s.jobs.handle(s, map[string]any{"id": "held", "op": "unknown"})
		synctest.Wait()
		if s.jobs.liveOf("held") == nil {
			t.Fatal("job did not wait for result space")
		}
		s.shutdown()
		if s.jobs.liveOf("held") != nil {
			t.Fatal("worker still blocked after shutdown")
		}
	})
}

func TestStopCancelsJobsAndRemovesPartsBeforeReturning(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "target")
	opened := make(chan struct{})
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()
		var hello map[string]any
		if c.ReadJSON(&hello) != nil || hello["t"] != "hello" {
			return
		}
		_ = c.WriteJSON(map[string]string{"t": "hello_ok"})
		_ = c.WriteJSON(map[string]any{"t": "job", "id": "open", "op": "write_binary", "action": "open", "path": path, "transfer": xferID, "size": 1})
		var res jobRes
		if c.ReadJSON(&res) == nil && res.ID == "open" && res.OK {
			close(opened)
		}
		_, _, _ = c.NextReader()
	}))
	defer srv.Close()
	saved := tlsConfig
	tlsConfig = srv.Client().Transport.(*http.Transport).TLSClientConfig
	defer func() { tlsConfig = saved }()
	stop := make(chan struct{})
	wait := startAll(&agentConfig{URL: srv.URL, Token: "fa_test"}, stop)
	defer func() {
		if !isStopped(stop) {
			close(stop)
		}
		wait()
	}()
	select {
	case <-opened:
	case <-time.After(3 * time.Second):
		t.Fatal("transfer not opened")
	}
	s := liveSessions()[0]
	mu := mutationLock(path)
	mu.Lock()
	s.jobs.handle(s, map[string]any{"id": "write", "op": "write", "path": path, "content": "never"})
	job := s.jobs.liveOf("write")
	close(stop)
	select {
	case <-job.cancel:
		mu.Unlock()
	case <-time.After(3 * time.Second):
		mu.Unlock()
		t.Fatal("stop did not cancel the queued job")
	}
	wait()
	if len(liveSessions()) != 0 || s.jobs.liveOf("write") != nil || partExists(dir, xferID) {
		t.Fatal("stop returned before draining the session")
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("cancelled write landed: %v", err)
	}
}

func TestPumpHandlesCancelAndByeBeforeSocketClose(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()
		_ = c.WriteJSON(map[string]string{"t": "cancel", "id": "job"})
		_ = c.WriteJSON(map[string]string{"t": "bye", "reason": "replaced"})
	}))
	defer srv.Close()
	conn, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(srv.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	s := &session{jobs: newJobHub(), nextUpdate: time.Now().Add(time.Hour)}
	job := &liveJob{cancel: make(chan struct{})}
	s.jobs.live["job"] = job
	replaced, drop, got := s.pump(conn, nil, &agentConfig{})
	if !isStopped(job.cancel) || !replaced || drop != "replaced" || !got {
		t.Fatalf("final frames lost: cancelled=%v, replaced=%v, drop=%q, got=%v", isStopped(job.cancel), replaced, drop, got)
	}
}

// A wake still queued from before this connection's dial does not end its
// pump; one after it does.
func TestStaleWakeKeepsANewConnection(t *testing.T) {
	s := &session{wake: make(chan int, 1), jobs: newJobHub(), nextUpdate: time.Now().Add(time.Hour)}
	s.ptys = newPtyHub(s.kickWriter)
	s.wakeAt = time.Now()
	s.wake <- wakeNetwork
	conn := testWS(t, nil)
	s.conn, s.connAt = conn, time.Now()
	stop := make(chan struct{})
	defer close(stop)
	done := make(chan string, 1)
	go func() {
		_, drop, _ := s.pump(conn, stop, &agentConfig{})
		done <- drop
	}()
	select {
	case drop := <-done:
		t.Fatalf("stale wake dropped the new connection: %s", drop)
	case <-time.After(300 * time.Millisecond):
	}
	s.requestWake(wakeNetwork)
	select {
	case drop := <-done:
		if drop != "network change" && drop != "socket closed" {
			t.Fatalf("drop %q", drop)
		}
	case <-time.After(wakeSettle + 2*time.Second):
		t.Fatal("a fresh wake did not drop the connection")
	}
}

// Output joins its stream's last queued chunk, never results[0] (the
// writer may be sending it), never past chunkMerge, never ahead of a later
// entry of its job.
func TestChunkMergeNeverTouchesTheHead(t *testing.T) {
	s := &session{}
	forever := time.Now().Add(time.Hour)
	big := strings.Repeat("x", chunkMerge)
	for _, c := range [][3]string{
		{"job", "out", "a"}, {"job", "out", "b"}, {"job", "out", "c"}, {"job", "err", "e"},
		{"job", "out", "d"}, {"other", "out", "o"}, {"job", "out", "f"}, {"job", "out", big},
	} {
		s.sendChunk(c[0], c[1], c[2], nil, forever)
	}
	var got []string
	for _, r := range s.results {
		got = append(got, r.Data)
	}
	if want := []string{"a", "bc", "e", "df", "o", big}; fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("queue %q", got)
	}

	// A chunk held for room returns as soon as stop closes.
	full := &session{}
	for i := range maxJobs - streamReserve {
		full.sendResult(jobRes{T: "chunk", ID: fmt.Sprint(i)})
	}
	stop := make(chan struct{})
	held := make(chan struct{})
	go func() { full.sendChunk("job", "out", "held", stop, forever); close(held) }()
	time.Sleep(50 * time.Millisecond)
	close(stop)
	select {
	case <-held:
	case <-time.After(time.Second):
		t.Fatal("held chunk ignored stop")
	}
	full.mu.Lock()
	defer full.mu.Unlock()
	if !full.droppedChunks["job"] {
		t.Fatal("dropped chunk not marked")
	}
}

func TestWireJSONKeepsHTML(t *testing.T) {
	data := `<a href="x">&</a>`
	b, err := wireJSON(jobRes{V: 1, T: "chunk", ID: "job", Stream: "out", Data: data})
	if err != nil || !bytes.Contains(b, []byte(`"data":"<a href=\"x\">&</a>"`)) || b[len(b)-1] != '}' {
		t.Fatalf("frame %s %v", b, err)
	}
	var back jobRes
	if err := json.Unmarshal(b, &back); err != nil || back.Data != data {
		t.Fatalf("round trip %q %v", back.Data, err)
	}
}

// A rotated token's save waits for the config lock off the session, saves
// land in order, and an update waits for them.
func TestTokenSavesDoNotHoldTheSessionAndKeepOrder(t *testing.T) {
	path := filepath.Join(t.TempDir(), "agent.conf")
	if err := os.WriteFile(path, []byte("url=https://a.example\ntoken=fa_old\nauto_update=1\n"), 0600); err != nil {
		t.Fatal(err)
	}
	lf, err := os.OpenFile(path+".lock", os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer lf.Close()
	if err := lockUpdateFileBlocking(lf); err != nil { // another process holds it
		t.Fatal(err)
	}
	s := &session{jobs: newJobHub()}
	start := time.Now()
	s.saveToken(path, "https://a.example", "fa_old", "fa_one")
	s.saveToken(path, "https://a.example", "fa_one", "fa_two")
	if time.Since(start) > time.Second {
		t.Fatal("save held the session")
	}
	if s.idleForUpdate() {
		t.Fatal("an update would exit before the token is saved")
	}
	unlockUpdateFile(lf)
	s.waitSaves()
	cfg, err := loadConfig(path)
	if got := cfg.profiles(); err != nil || len(got) != 1 || got[0].Token != "fa_two" {
		t.Fatalf("saved %+v %v", got, err)
	}
	if !s.idleForUpdate() {
		t.Fatal("finished saves still hold updates")
	}
}

// The session-start path end to end: with the config locked, a rotated
// token still lets the pump answer the server's ping.
func TestRotatedTokenSaveDoesNotHoldThePump(t *testing.T) {
	pong := make(chan struct{})
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()
		var m map[string]any
		if c.ReadJSON(&m) != nil || m["t"] != "hello" {
			return
		}
		_ = c.WriteJSON(map[string]any{"v": 1, "t": "hello_ok", "token": "fa_new", "alias": "box"})
		_ = c.WriteJSON(map[string]any{"v": 1, "t": "ping"})
		for c.ReadJSON(&m) == nil {
			if m["t"] == "pong" {
				close(pong)
				break
			}
		}
		c.SetReadDeadline(time.Now().Add(5 * time.Second))
		_, _, _ = c.NextReader()
	}))
	defer srv.Close()
	saved := tlsConfig
	tlsConfig = &tls.Config{InsecureSkipVerify: true}
	defer func() { tlsConfig = saved }()
	path := filepath.Join(t.TempDir(), "agent.conf")
	if err := os.WriteFile(path, []byte("url="+srv.URL+"\ntoken=fa_old\nauto_update=1\n"), 0600); err != nil {
		t.Fatal(err)
	}
	lf, err := os.OpenFile(path+".lock", os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer lf.Close()
	if err := lockUpdateFileBlocking(lf); err != nil {
		t.Fatal(err)
	}
	stop := make(chan struct{})
	ended := make(chan struct{})
	go func() {
		runSession(&agentConfig{URL: srv.URL, Token: "fa_old", Path: path}, stop)
		close(ended)
	}()
	select {
	case <-pong:
	case <-time.After(3 * time.Second):
		t.Fatal("the pump did not run while the token save waited")
	}
	unlockUpdateFile(lf)
	close(stop)
	<-ended
	for deadline := time.Now().Add(3 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		if cfg, _ := loadConfig(path); cfg.Token == "fa_new" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("rotated token never saved")
		}
	}
}

// Every account's session shares one TLS cache: two servers dialed in turn
// both resume.
func TestSessionCacheHoldsEveryServer(t *testing.T) {
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()
		_ = c.WriteMessage(websocket.TextMessage, []byte("hi"))
		c.SetReadDeadline(time.Now().Add(2 * time.Second))
		_, _, _ = c.NextReader()
	})
	a, b := httptest.NewTLSServer(handler), httptest.NewTLSServer(handler)
	defer a.Close()
	defer b.Close()
	saved := tlsConfig
	tlsConfig = &tls.Config{InsecureSkipVerify: true, ClientSessionCache: saved.ClientSessionCache}
	defer func() { tlsConfig = saved }()
	// Two server names, so two cache entries.
	urls := []string{a.URL, strings.Replace(b.URL, "127.0.0.1", "localhost", 1)}
	for i := range 4 {
		conn, err := dialAgent(urls[i%2])
		if err != nil {
			t.Fatal(err)
		}
		conn.SetReadDeadline(time.Now().Add(2 * time.Second))
		if _, _, err := conn.ReadMessage(); err != nil {
			t.Fatal(err)
		}
		resumed := conn.UnderlyingConn().(*tls.Conn).ConnectionState().DidResume
		conn.Close()
		if i >= 2 && !resumed {
			t.Fatalf("dial %d to %s did not resume", i, urls[i%2])
		}
	}
}

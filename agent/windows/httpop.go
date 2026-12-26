package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	httpReqMax   = 65536
	httpChunk    = 32768
	httpMaxBytes = 32 * 1024 * 1024
)

// nil means the system roots. Overridable so tests can trust httptest's
// certificate; chain and hostname verification stay on either way.
var httpOpRoots *x509.CertPool

// httpOpSessions lets the next op to a host resume TLS instead of a full
// handshake (keyed by host, default size 64). A resumed session's chain is
// checked against the roots again.
var httpOpSessions = tls.NewLRUClientSessionCache(0)

// httpFillWait is how long a read waits for the next TLS record once it has
// data: records that arrive together fill one chunk (a read returns at most
// one 16 KiB record), and a peer that holds the connection open after its
// response never holds back what it sent (the server cancels the op once
// it has the whole response).
const httpFillWait = 5 * time.Millisecond

// Strict reuse filter only, mirroring httpop.c. The original bytes still
// go to h11. Return 0 for a safe request (host set), the response body
// length for a safe response, or -1 for anything else.
const httpHeadMax = 16384

func httpKeepHead(head []byte, host string, port int) int {
	if len(head) > httpHeadMax || !bytes.HasSuffix(head, []byte("\r\n\r\n")) {
		return -1
	}
	length := -1
	connection, authority := false, false
	for i, line := range strings.Split(string(head[:len(head)-4]), "\r\n") {
		for j := range len(line) {
			if line[j] < ' ' || line[j] > '~' {
				return -1
			}
		}
		if i == 0 {
			if host != "" {
				if !strings.HasPrefix(line, "GET /") || !strings.HasSuffix(line, " HTTP/1.1") || strings.Count(line, " ") != 2 {
					return -1
				}
			} else if !strings.HasPrefix(line, "HTTP/1.1 200 ") {
				return -1
			}
			continue
		}
		name, value, ok := strings.Cut(line, ":")
		if !ok || name == "" || strings.Trim(name, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-") != "" {
			return -1
		}
		value = strings.Trim(value, " ")
		switch strings.ToLower(name) {
		case "transfer-encoding", "upgrade", "proxy-connection", "trailer":
			return -1
		case "connection":
			if connection || !strings.EqualFold(value, "keep-alive") {
				return -1
			}
			connection = true
		case "content-length":
			n, err := strconv.ParseUint(value, 10, 32)
			if length >= 0 || len(value) > 8 || err != nil || n > httpMaxBytes {
				return -1
			}
			length = int(n)
		case "host":
			if host != "" && (authority || !strings.EqualFold(value, host) && !strings.EqualFold(value, net.JoinHostPort(host, strconv.Itoa(port)))) {
				return -1
			}
			authority = true
		case "authorization", "proxy-authorization", "expect":
			if host != "" {
				return -1
			}
		}
	}
	if host == "" {
		return length
	}
	if authority && connection && length <= 0 {
		return 0
	}
	return -1
}

// crypto/tls reads ahead and can retain a partial next record across a
// read deadline. Keep read-ahead here so even a fragment disqualifies an
// idle socket. TLS itself still validates every record.
type httpWire struct {
	net.Conn
	r    *bufio.Reader
	left int
}

func (w *httpWire) Read(p []byte) (int, error) {
	if w.left == 0 {
		header, err := w.r.Peek(5)
		if err != nil {
			return 0, err
		}
		w.left = 5 + int(binary.BigEndian.Uint16(header[3:]))
	}
	n, err := w.r.Read(p[:min(len(p), w.left)])
	w.left -= n
	return n, err
}

func httpQuiet(conn *tls.Conn) bool {
	wire := conn.NetConn().(*httpWire)
	if wire.left != 0 || wire.r.Buffered() != 0 || conn.SetDeadline(time.Now().Add(time.Millisecond)) != nil {
		return false
	}
	var b [1]byte
	n, err := conn.Read(b[:])
	return n == 0 && errors.Is(err, os.ErrDeadlineExceeded) && wire.left == 0 && wire.r.Buffered() == 0 && conn.SetDeadline(time.Time{}) == nil
}

type httpRoute struct {
	owner               *session
	gen                 uint64
	host, target, proxy string
	user, pass          [sha256.Size]byte
}

type httpIdle struct {
	conn    *tls.Conn
	expires time.Time
	timer   *time.Timer
}

var httpIdleMu sync.Mutex
var httpPool = map[httpRoute]*httpIdle{}

func (key httpRoute) take() *tls.Conn {
	httpIdleMu.Lock()
	entry := httpPool[key]
	delete(httpPool, key)
	httpIdleMu.Unlock()
	if entry != nil {
		entry.timer.Stop()
		if time.Now().Before(entry.expires) && httpQuiet(entry.conn) {
			return entry.conn
		}
		entry.conn.NetConn().Close()
	}
	return nil
}

func (key httpRoute) put(conn *tls.Conn) bool {
	httpIdleMu.Lock()
	defer httpIdleMu.Unlock()
	if len(httpPool) >= 8 || httpPool[key] != nil || key.gen != xferEpoch(key.owner) {
		return false
	}
	entry := &httpIdle{conn: conn, expires: time.Now().Add(10 * time.Second)}
	httpPool[key] = entry
	entry.timer = time.AfterFunc(time.Until(entry.expires), func() {
		httpIdleMu.Lock()
		defer httpIdleMu.Unlock()
		if httpPool[key] == entry {
			delete(httpPool, key)
			conn.NetConn().Close()
		}
	})
	return true
}

// httpOp is a pinned TLS pipe for the server's web search and page
// fetch requests: connect to exactly ip (the server resolved and vetted it;
// host is never looked up), verify the certificate for host, write the
// server's request bytes and relay the raw response as base64 chunks. The
// server builds and parses the HTTP itself (httpop.c mirrors this).
func (s *session) httpOp(id string, msg map[string]any, cancel <-chan struct{}) {
	host, _ := msg["host"].(string)
	ip, _ := msg["ip"].(string)
	enc, _ := msg["req"].(string)
	port := jsonInt(msg, "port", 443)
	maxBytes := min(max(jsonInt(msg, "max_bytes", 1048576), 1), httpMaxBytes)
	timeout := min(max(jsonInt(msg, "timeout_ms", 15000), 1000), 60000)
	req, err := base64.StdEncoding.DecodeString(enc)
	px, pxOK := socksArgs(msg["proxy"])
	if len(host) < 1 || len(host) > 253 || net.ParseIP(ip) == nil || port < 1 || port > 65535 ||
		err != nil || len(req) < 1 || len(req) > httpReqMax || !pxOK {
		s.sendRes(id, false, 1, "", "", "invalid args")
		return
	}
	// One deadline spans connect, handshake, write and read, and a cancel
	// ends it early. Either way the socket is closed, which unblocks
	// whatever is in flight at once.
	ctx, stop := context.WithTimeout(context.Background(), time.Duration(timeout)*time.Millisecond)
	defer stop()
	deadline, _ := ctx.Deadline()
	go func() {
		select {
		case <-cancel:
			stop()
		case <-ctx.Done():
		}
	}()
	fail := func(what string) {
		if isStopped(cancel) {
			what = "cancelled"
		} else if ctx.Err() != nil {
			what = "timed out"
		}
		s.sendRes(id, false, 1, "", "", what)
	}
	target := net.JoinHostPort(ip, strconv.Itoa(port))
	dialTo, dialFail := target, "connect failed"
	if px != nil {
		dialTo, dialFail = px.addr, "proxy failed"
	}
	keep, _ := msg["keep"].(bool)
	keep = keep && httpKeepHead(req, host, port) == 0
	var key httpRoute
	var conn *tls.Conn
	if keep {
		key = httpRoute{owner: s, gen: xferEpoch(s), host: host, target: target}
		if s.jobs != nil {
			if j := s.jobs.liveOf(id); j != nil && j.xferGen != key.gen {
				keep = false // admitted before a reconnect
			}
		}
		if px != nil {
			key.proxy = px.addr
			key.user, key.pass = sha256.Sum256([]byte(px.user)), sha256.Sum256([]byte(px.pass))
		}
		if keep {
			conn = key.take()
		}
	}
	var disarm func() bool
	defer func() {
		if conn != nil {
			disarm()
			conn.NetConn().Close()
		}
	}()
	buf := make([]byte, httpChunk)
	var head []byte
	expected, total := -1, 0
	for {
		reused := conn != nil && total == 0
		if conn == nil {
			raw, err := (&net.Dialer{}).DialContext(ctx, "tcp", dialTo)
			if err != nil {
				fail(dialFail)
				return
			}
			disarm = context.AfterFunc(ctx, func() { raw.Close() })
			if px != nil {
				if err := socksConnect(raw, net.ParseIP(ip), port, px); err != nil {
					disarm()
					raw.Close()
					fail("proxy failed")
					return
				}
			}
			var wire net.Conn = raw
			if keep {
				wire = &httpWire{Conn: raw, r: bufio.NewReader(raw)}
			}
			// The hello offers ALPN http/1.1, as a browser's does: Yahoo search
			// answers Go's default hello (no ALPN) with HTTP 500.
			conn = tls.Client(wire, &tls.Config{ServerName: host, MinVersion: tls.VersionTLS12, RootCAs: httpOpRoots,
				NextProtos: []string{"http/1.1"}, ClientSessionCache: httpOpSessions})
			if err := conn.HandshakeContext(ctx); err != nil {
				fail("tls failed")
				return
			}
		} else if reused {
			raw := conn.NetConn()
			disarm = context.AfterFunc(ctx, func() { raw.Close() })
		}
		if total == 0 {
			_, err = conn.Write(req)
		}
		n := 0
		writeFailed := err != nil
		if !writeFailed {
			n, err = httpFill(conn, buf[:min(httpChunk, maxBytes-total)])
		}
		if reused && n == 0 && err != nil && ctx.Err() == nil && !isStopped(cancel) && time.Now().Before(deadline) {
			// Stale between checkout and I/O: retry this safe GET once.
			disarm()
			conn.NetConn().Close()
			conn = nil
			continue
		}
		if writeFailed {
			fail("write failed")
			return
		}
		if n > 0 {
			if keep && expected < 0 {
				start := max(0, len(head)-3)
				head = append(head, buf[:min(n, httpHeadMax-len(head))]...)
				if i := bytes.Index(head[start:], []byte("\r\n\r\n")); i >= 0 {
					h := start + i + 4
					if length := httpKeepHead(head[:h], "", 0); length >= 0 {
						expected = h + length
					} else {
						keep = false
					}
				} else if len(head) == httpHeadMax {
					keep = false
				}
			}
			total += n
			// Detach cancellation before publishing the socket. h11 can
			// cancel this job as soon as the last chunk reaches the queue.
			if total == expected && total < maxBytes && err == nil && httpQuiet(conn) &&
				disarm() && ctx.Err() == nil && !isStopped(cancel) && time.Now().Before(deadline) && key.put(conn) {
				conn = nil
			}
			// sendResult, not sendChunk: these wait for queue space and are
			// never dropped, and stay ahead of this job's result.
			s.sendResult(jobRes{V: 1, T: "chunk", ID: id, Stream: "b64", Data: base64.StdEncoding.EncodeToString(buf[:n])})
		}
		if total >= maxBytes {
			s.sendRes(id, true, 0, "max", "", "")
			return
		}
		if expected >= 0 && total >= expected && err == nil {
			s.sendRes(id, true, 0, "eof", "", "")
			return
		}
		if err != nil {
			// Many servers close without close_notify; the Fuse server checks
			// the response length itself, so that is an end of stream too.
			if !isStopped(cancel) && ctx.Err() == nil && (err == io.EOF || errors.Is(err, io.ErrUnexpectedEOF)) {
				s.sendRes(id, true, 0, "eof", "", "")
			} else {
				fail("read failed")
			}
			return
		}
	}
}

// socksProxy is a SOCKS5 proxy (RFC 1928) the http op reaches its pinned
// address through, logging in with RFC 1929 user/password when user is set.
type socksProxy struct {
	addr, user, pass string
}

var errSocks = errors.New("socks5 refused")

// socksArgs reads the op's optional proxy: {ip, port, user, pass}, the
// address a literal like the op's own. ok is false for a malformed one.
func socksArgs(v any) (px *socksProxy, ok bool) {
	if v == nil {
		return nil, true
	}
	m, isMap := v.(map[string]any)
	if !isMap {
		return nil, false
	}
	ip, _ := m["ip"].(string)
	port := jsonInt(m, "port", 0)
	user, _ := m["user"].(string)
	pass, _ := m["pass"].(string)
	if net.ParseIP(ip) == nil || port < 1 || port > 65535 || len(user) > 255 || len(pass) > 255 {
		return nil, false
	}
	return &socksProxy{addr: net.JoinHostPort(ip, strconv.Itoa(port)), user: user, pass: pass}, true
}

// socksConnect asks the proxy on c for a tunnel to ip:port, never a name.
// The op's deadline and cancel close c, which ends any wait here.
func socksConnect(c net.Conn, ip net.IP, port int, px *socksProxy) error {
	method := byte(0)
	if px.user != "" {
		method = 2
	}
	b := make([]byte, 262)
	if _, err := c.Write([]byte{5, 1, method}); err != nil {
		return err
	}
	if _, err := io.ReadFull(c, b[:2]); err != nil {
		return err
	}
	if b[0] != 5 || b[1] != method {
		return errSocks
	}
	if method == 2 {
		auth := append([]byte{1, byte(len(px.user))}, px.user...)
		auth = append(append(auth, byte(len(px.pass))), px.pass...)
		if _, err := c.Write(auth); err != nil {
			return err
		}
		if _, err := io.ReadFull(c, b[:2]); err != nil {
			return err
		}
		if b[1] != 0 {
			return errSocks
		}
	}
	req := []byte{5, 1, 0}
	if v4 := ip.To4(); v4 != nil {
		req = append(append(req, 1), v4...)
	} else {
		req = append(append(req, 4), ip.To16()...)
	}
	if _, err := c.Write(append(req, byte(port>>8), byte(port))); err != nil {
		return err
	}
	if _, err := io.ReadFull(c, b[:4]); err != nil {
		return err
	}
	if b[0] != 5 || b[1] != 0 {
		return errSocks
	}
	// The bound address that follows is of no use here: read past it.
	skip := 0
	switch b[3] {
	case 1:
		skip = 6
	case 4:
		skip = 18
	case 3:
		if _, err := io.ReadFull(c, b[:1]); err != nil {
			return err
		}
		skip = int(b[0]) + 2
	default:
		return errSocks
	}
	_, err := io.ReadFull(c, b[:skip])
	return err
}

// httpFill reads into b until it is full, an error (EOF, a cancel or the
// deadline closing the socket) or httpFillWait passes with no more data.
func httpFill(conn *tls.Conn, b []byte) (int, error) {
	n, err := conn.Read(b)
	for err == nil && n < len(b) {
		conn.SetReadDeadline(time.Now().Add(httpFillWait))
		var k int
		k, err = conn.Read(b[n:])
		n += k
		if errors.Is(err, os.ErrDeadlineExceeded) {
			// A read timeout leaves a tls.Conn usable, a partial record kept.
			err = nil
			break
		}
	}
	conn.SetReadDeadline(time.Time{})
	return n, err
}

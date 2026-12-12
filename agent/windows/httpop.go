package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"io"
	"net"
	"os"
	"strconv"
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

// httpOp is a one-shot pinned TLS pipe for the server's web search and page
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
	raw, err := (&net.Dialer{}).DialContext(ctx, "tcp", dialTo)
	if err != nil {
		fail(dialFail)
		return
	}
	defer raw.Close()
	defer context.AfterFunc(ctx, func() { raw.Close() })()
	if px != nil {
		if err := socksConnect(raw, net.ParseIP(ip), port, px); err != nil {
			fail("proxy failed")
			return
		}
	}
	// The hello offers ALPN http/1.1, as a browser's does: Yahoo search
	// answers Go's default hello (no ALPN) with HTTP 500.
	conn := tls.Client(raw, &tls.Config{ServerName: host, MinVersion: tls.VersionTLS12, RootCAs: httpOpRoots,
		NextProtos: []string{"http/1.1"}, ClientSessionCache: httpOpSessions})
	if err := conn.HandshakeContext(ctx); err != nil {
		fail("tls failed")
		return
	}
	if _, err := conn.Write(req); err != nil {
		fail("write failed")
		return
	}
	buf := make([]byte, httpChunk)
	for total := 0; ; {
		n, err := httpFill(conn, buf[:min(httpChunk, maxBytes-total)])
		if n > 0 {
			// sendResult, not sendChunk: these wait for queue space and are
			// never dropped, and stay ahead of this job's result.
			s.sendResult(jobRes{V: 1, T: "chunk", ID: id, Stream: "b64", Data: base64.StdEncoding.EncodeToString(buf[:n])})
			total += n
		}
		if total >= maxBytes {
			s.sendRes(id, true, 0, "max", "", "")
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

package main

import (
	"bytes"
	"crypto/tls"
	"encoding/base64"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// httpOpFrames splits a finished job's queue into its decoded chunk bytes
// (in queue order) and the result, which must be the last frame.
func httpOpFrames(t *testing.T, s *session) (data []byte, chunks int, res jobRes) {
	t.Helper()
	if len(s.results) == 0 {
		t.Fatal("no result")
	}
	for i, r := range s.results {
		if i == len(s.results)-1 {
			if r.T != "res" {
				t.Fatalf("last frame is not the result: %+v", r)
			}
			return data, chunks, r
		}
		raw, err := base64.StdEncoding.DecodeString(r.Data)
		if r.T != "chunk" || r.Stream != "b64" || r.ID != "job" || err != nil || len(raw) < 1 || len(raw) > httpChunk {
			t.Fatalf("bad chunk frame %d: t=%q stream=%q id=%q err=%v len=%d", i, r.T, r.Stream, r.ID, err, len(raw))
		}
		data = append(data, raw...)
		chunks++
	}
	return
}

func httpOpTestServer(t *testing.T, h http.HandlerFunc) (srv *httptest.Server, ip string, port int) {
	t.Helper()
	srv = httptest.NewTLSServer(h)
	saved, sessions := httpOpRoots, httpOpSessions
	httpOpRoots = srv.Client().Transport.(*http.Transport).TLSClientConfig.RootCAs
	httpOpSessions = tls.NewLRUClientSessionCache(0)
	t.Cleanup(func() { httpOpRoots, httpOpSessions = saved, sessions; srv.Close() })
	addr := srv.Listener.Addr().(*net.TCPAddr)
	return srv, addr.IP.String(), addr.Port
}

// httptest's certificate is valid for example.com.
const httpOpGet = "GET / HTTP/1.1\r\nHost: example.com\r\nConnection: close\r\n\r\n"

func TestHTTPOpRejectsBadArgs(t *testing.T) {
	req := base64.StdEncoding.EncodeToString([]byte(httpOpGet))
	good := func() map[string]any {
		return map[string]any{"id": "job", "op": "http", "host": "example.com", "ip": "127.0.0.1", "port": 1, "req": req}
	}
	bad := map[string]func(m map[string]any){
		"hostname as ip": func(m map[string]any) { m["ip"] = "localhost" },
		"short ip":       func(m map[string]any) { m["ip"] = "127.1" },
		"zoned ip":       func(m map[string]any) { m["ip"] = "fe80::1%eth0" },
		"missing ip":     func(m map[string]any) { delete(m, "ip") },
		"missing host":   func(m map[string]any) { delete(m, "host") },
		"long host":      func(m map[string]any) { m["host"] = strings.Repeat("a", 254) },
		"port 0":         func(m map[string]any) { m["port"] = 0 },
		"port 65536":     func(m map[string]any) { m["port"] = 65536 },
		"missing req":    func(m map[string]any) { delete(m, "req") },
		"empty req":      func(m map[string]any) { m["req"] = "" },
		"req not base64": func(m map[string]any) { m["req"] = "GET / HTTP/1.1" },
		"req unpadded":   func(m map[string]any) { m["req"] = "R0VUIC8" },
		"req over 65536": func(m map[string]any) { m["req"] = base64.StdEncoding.EncodeToString(make([]byte, httpReqMax+1)) },
	}
	for name, change := range bad {
		m := good()
		change(m)
		s := &session{}
		newJobHub().run(s, m) // through the op switch
		if len(s.results) != 1 || s.results[0].OK || s.results[0].Exit != 1 || s.results[0].Error != "invalid args" {
			t.Fatalf("%s: want invalid args, got %+v", name, s.results)
		}
	}
}

func TestHTTPOpRelaysResponseAsOrderedChunks(t *testing.T) {
	body := make([]byte, 100000)
	for i := range body {
		body[i] = byte(i*7 + i>>8) // every byte value, NUL included
	}
	_, ip, port := httpOpTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Length", strconv.Itoa(len(body)))
		w.Write(body)
	})
	msg := func() map[string]any {
		return map[string]any{"host": "example.com", "ip": ip, "port": float64(port),
			"req": base64.StdEncoding.EncodeToString([]byte(httpOpGet)), "timeout_ms": float64(10000)}
	}

	s := &session{}
	s.httpOp("job", msg(), nil)
	data, chunks, res := httpOpFrames(t, s)
	if !res.OK || res.Exit != 0 || res.Out != "eof" || res.Error != "" {
		t.Fatalf("want eof, got %+v", res)
	}
	if chunks < 2 || !bytes.HasPrefix(data, []byte("HTTP/1.1 200 OK\r\n")) || !bytes.HasSuffix(data, body) {
		t.Fatalf("response lost or reordered: %d chunks, %d bytes", chunks, len(data))
	}

	// max_bytes stops the read exactly there.
	s = &session{}
	m := msg()
	m["max_bytes"] = float64(50000)
	s.httpOp("job", m, nil)
	short, _, res := httpOpFrames(t, s)
	if !res.OK || res.Out != "max" || !bytes.Equal(short, data[:50000]) {
		t.Fatalf("want the first 50000 bytes and max, got %d bytes, %+v", len(short), res)
	}

	// The pinned address does not replace the hostname check.
	s = &session{}
	m = msg()
	m["host"] = "other.test"
	s.httpOp("job", m, nil)
	if _, chunks, res := httpOpFrames(t, s); res.OK || res.Error != "tls failed" || chunks != 0 {
		t.Fatalf("certificate for another name accepted: %+v", res)
	}

	// Nor does anything trust an unknown issuer.
	httpOpRoots = nil
	s = &session{}
	s.httpOp("job", msg(), nil)
	if _, chunks, res := httpOpFrames(t, s); res.OK || res.Error != "tls failed" || chunks != 0 {
		t.Fatalf("untrusted certificate accepted: %+v", res)
	}
}

// The hello offers ALPN http/1.1, as a browser's does.
func TestHTTPOpOffersHTTP11ALPN(t *testing.T) {
	offered := make(chan []string, 1)
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
	srv.TLS = &tls.Config{GetConfigForClient: func(h *tls.ClientHelloInfo) (*tls.Config, error) {
		offered <- h.SupportedProtos
		return nil, nil
	}}
	srv.StartTLS()
	saved := httpOpRoots
	httpOpRoots = srv.Client().Transport.(*http.Transport).TLSClientConfig.RootCAs
	t.Cleanup(func() { httpOpRoots = saved; srv.Close() })
	addr := srv.Listener.Addr().(*net.TCPAddr)

	s := &session{}
	s.httpOp("job", map[string]any{"host": "example.com", "ip": addr.IP.String(), "port": float64(addr.Port),
		"req": base64.StdEncoding.EncodeToString([]byte(httpOpGet))}, nil)
	if _, _, res := httpOpFrames(t, s); !res.OK {
		t.Fatalf("want a response, got %+v", res)
	}
	if got, want := <-offered, []string{"http/1.1"}; !slices.Equal(got, want) {
		t.Fatalf("offered %v, want %v", got, want)
	}
}

const httpKeepGet = "GET / HTTP/1.1\r\nHost: example.com\r\nConnection: keep-alive\r\n\r\n"

func TestHTTPKeepFilter(t *testing.T) {
	for _, req := range []string{
		httpOpGet, strings.Replace(httpKeepGet, "GET", "POST", 1), httpKeepGet + "body",
		strings.Replace(httpKeepGet, "example.com", "other.test", 1),
		strings.Replace(httpKeepGet, "Host:", "Authorization: x\r\nHost:", 1),
		strings.Replace(httpKeepGet, "Host:", "Upgrade: websocket\r\nHost:", 1),
		strings.Replace(httpKeepGet, "Host:", "Content-Length: 1\r\nHost:", 1),
	} {
		if httpKeepHead([]byte(req), "example.com", 443) >= 0 {
			t.Errorf("unsafe request accepted: %q", req)
		}
	}
	const ok = "HTTP/1.1 200 OK\r\n"
	const length = "Content-Length: 1\r\n"
	for _, head := range []string{
		"HTTP/1.0 200 OK\r\n" + length, "HTTP/1.1 201 Created\r\n" + length, ok,
		ok + length + length, ok + length + "transfer-Encoding: chunked\r\n",
		ok + length + "Connection: keep-alive, Close\r\n", ok + length + "UPGRADE: h2c\r\n",
		ok + length + " X: folded\r\n", ok + length + "X: a\x00b\r\n",
		ok + "Content-Length: +1\r\n", ok + "Content-Length: 1, 1\r\n",
		ok + "Content-Length: 18446744073709551617\r\n", ok + "Content-Length : 1\r\n",
	} {
		if httpKeepHead([]byte(head+"\r\n"), "", 0) >= 0 {
			t.Errorf("unsafe response accepted: %q", head)
		}
	}
}

func TestHTTPKeepReusesOnlySameSessionAndRoute(t *testing.T) {
	_, ip, port := httpOpTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Length", strconv.Itoa(len(r.RemoteAddr)))
		w.Write([]byte(r.RemoteAddr))
	})
	s, other := &session{}, &session{}
	t.Cleanup(func() {
		httpIdleMu.Lock()
		defer httpIdleMu.Unlock()
		for key, entry := range httpPool {
			if key.owner == s || key.owner == other {
				delete(httpPool, key)
				entry.timer.Stop()
				entry.conn.NetConn().Close()
			}
		}
	})
	call := func(owner *session, req string, keep bool, proxy any) (string, jobRes) {
		owner.results = nil
		owner.httpOp("job", map[string]any{"host": "example.com", "ip": ip, "port": port,
			"keep": keep, "proxy": proxy, "req": base64.StdEncoding.EncodeToString([]byte(req)), "timeout_ms": 2000}, nil)
		data, _, res := httpOpFrames(t, owner)
		_, body, _ := bytes.Cut(data, []byte("\r\n\r\n"))
		return string(body), res
	}
	get := func(owner *session, proxy any) string {
		addr, res := call(owner, httpKeepGet, true, proxy)
		if !res.OK || addr == "" || res.Out != "eof" {
			t.Fatalf("expected framed response, got %+v %q", res, addr)
		}
		return addr
	}
	first := get(s, nil)
	if get(s, nil) != first || get(other, nil) == first {
		t.Fatal("socket not reused, or reused across accounts")
	}
	if addr, res := call(s, httpOpGet, false, nil); !res.OK || addr == first {
		t.Fatalf("legacy request reused idle socket: %q %+v", addr, res)
	}
	xferAbortAll(s)
	t.Cleanup(func() {
		xferMu.Lock()
		delete(xferGen, s)
		xferMu.Unlock()
	})
	after := get(s, nil)
	if after == first {
		t.Fatal("reused a socket after reconnect")
	}
	p, _ := socksTestServer(t)
	px := map[string]any{"ip": p.IP.String(), "port": p.Port, "user": "u", "pass": "p"}
	if via := get(s, px); via == after || get(s, px) != via {
		t.Fatal("proxy route not isolated or not reused")
	}
	px["pass"] = "wrong"
	if _, res := call(s, httpKeepGet, true, px); res.OK || res.Error != "proxy failed" {
		t.Fatalf("reused a socket with different credentials: %+v", res)
	}
}

func TestHTTPKeepRetriesOnlyBeforeFirstByte(t *testing.T) {
	for _, partial := range []bool{false, true} {
		seen := make(chan string, 4)
		_, ip, port := httpOpTestServer(t, func(w http.ResponseWriter, r *http.Request) {
			seen <- r.RemoteAddr
			if len(seen) == 2 {
				c, _, err := w.(http.Hijacker).Hijack()
				if err == nil {
					if partial {
						c.Write([]byte("HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nx"))
					}
					c.Close()
				}
				return
			}
			if len(seen) > 2 {
				w.Header().Set("Connection", "close")
			}
			w.Write([]byte("ok"))
		})
		s := &session{}
		for range 2 {
			s.results = nil
			s.httpOp("job", map[string]any{"host": "example.com", "ip": ip, "port": port, "keep": true,
				"req": base64.StdEncoding.EncodeToString([]byte(httpKeepGet)), "timeout_ms": 2000}, nil)
			if _, _, res := httpOpFrames(t, s); !res.OK {
				t.Fatal(res)
			}
		}
		want := 3
		if partial {
			want = 2
		}
		if len(seen) != want || <-seen != <-seen {
			t.Fatalf("wrong requests or socket on retry (partial=%v)", partial)
		}
	}
}

// A second op to the same host resumes the first one's TLS session.
func TestHTTPOpResumesTLS(t *testing.T) {
	resumed := make(chan bool, 2)
	_, ip, port := httpOpTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		resumed <- r.TLS.DidResume
		w.Write([]byte("ok"))
	})
	for range 2 {
		s := &session{}
		s.httpOp("job", map[string]any{"host": "example.com", "ip": ip, "port": float64(port),
			"req": base64.StdEncoding.EncodeToString([]byte(httpOpGet))}, nil)
		if _, _, res := httpOpFrames(t, s); !res.OK {
			t.Fatalf("want a response, got %+v", res)
		}
	}
	if first, second := <-resumed, <-resumed; first || !second {
		t.Fatalf("resumed: first %v, second %v", first, second)
	}
}

// A read takes every TLS record already there (one Read returns one
// record), up to the buffer, and returns what it has once no more comes,
// even while the peer holds the connection open.
func TestHTTPFillJoinsRecordsWithoutWaitingForMore(t *testing.T) {
	body := bytes.Repeat([]byte("y"), httpChunk+7232)
	written := make(chan struct{})
	release := make(chan struct{})
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, _, err := w.(http.Hijacker).Hijack()
		if err != nil {
			return
		}
		defer c.Close()
		c.Write(body) // many records: Go starts a connection with small ones
		close(written)
		<-release
	}))
	defer srv.Close()
	defer close(release)
	conn, err := tls.Dial("tcp", srv.Listener.Addr().String(), &tls.Config{ServerName: "example.com",
		RootCAs: srv.Client().Transport.(*http.Transport).TLSClientConfig.RootCAs})
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	if _, err := conn.Write([]byte(httpOpGet)); err != nil {
		t.Fatal(err)
	}
	<-written
	buf := make([]byte, httpChunk)
	if n, err := httpFill(conn, buf); n != httpChunk || err != nil {
		t.Fatalf("first read: %d bytes, %v", n, err)
	}
	start := time.Now()
	if n, err := httpFill(conn, buf); n != 7232 || err != nil || time.Since(start) > time.Second {
		t.Fatalf("rest: %d bytes, %v after %v", n, err, time.Since(start))
	}
}

// The server cancels once it has a whole response; a peer that never closes
// must not hold the job to its deadline, and relayed bytes stay relayed.
func TestHTTPOpCancelEndsAHeldRead(t *testing.T) {
	_, ip, port := httpOpTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte("partial"))
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	})
	h := newJobHub()
	h.live["job"] = &liveJob{id: "job", cancel: make(chan struct{})}
	s := &session{}
	done := make(chan struct{})
	go func() {
		h.run(s, map[string]any{"id": "job", "op": "http", "host": "example.com", "ip": ip, "port": float64(port),
			"req": base64.StdEncoding.EncodeToString([]byte(httpOpGet)), "timeout_ms": float64(30000)})
		close(done)
	}()
	time.Sleep(300 * time.Millisecond)
	h.cancel("job")
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("cancel did not end the read")
	}
	data, _, res := httpOpFrames(t, s)
	if res.OK || res.Exit != 1 || res.Error != "cancelled" || !bytes.Contains(data, []byte("partial")) {
		t.Fatalf("want cancelled after the relayed bytes, got %+v, %q", res, data)
	}
}

// socksTestServer is a SOCKS5 server for user "u", password "p": it reports
// each CONNECT target, connects there and relays both ways.
func socksTestServer(t *testing.T) (addr *net.TCPAddr, targets chan string) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	targets = make(chan string, 8)
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func() {
				defer c.Close()
				b := make([]byte, 512)
				if _, err := io.ReadFull(c, b[:2]); err != nil || b[0] != 5 {
					return
				}
				if _, err := io.ReadFull(c, b[:b[1]]); err != nil || !bytes.Contains(b[:b[1]], []byte{2}) {
					return
				}
				c.Write([]byte{5, 2})
				if _, err := io.ReadFull(c, b[:2]); err != nil {
					return
				}
				user := make([]byte, b[1])
				io.ReadFull(c, user)
				io.ReadFull(c, b[:1])
				pass := make([]byte, b[0])
				io.ReadFull(c, pass)
				if string(user) != "u" || string(pass) != "p" {
					c.Write([]byte{1, 1})
					return
				}
				c.Write([]byte{1, 0})
				if _, err := io.ReadFull(c, b[:10]); err != nil || b[3] != 1 {
					return
				}
				target := net.JoinHostPort(net.IP(b[4:8]).String(), strconv.Itoa(int(b[8])<<8|int(b[9])))
				targets <- target
				up, err := net.Dial("tcp", target)
				if err != nil {
					return
				}
				defer up.Close()
				// The bound address as a name, which the client must skip.
				c.Write([]byte{5, 0, 0, 3, 4, 'h', 'o', 's', 't', 0, 0})
				go io.Copy(up, c)
				io.Copy(c, up)
			}()
		}
	}()
	return ln.Addr().(*net.TCPAddr), targets
}

// Through a proxy the op asks for the pinned address, never a name, and
// still checks the certificate for the host end to end.
func TestHTTPOpThroughSocks5(t *testing.T) {
	_, ip, port := httpOpTestServer(t, func(w http.ResponseWriter, r *http.Request) { w.Write([]byte("via proxy")) })
	paddr, targets := socksTestServer(t)
	msg := func(host, pass string) map[string]any {
		return map[string]any{"host": host, "ip": ip, "port": float64(port),
			"req": base64.StdEncoding.EncodeToString([]byte(httpOpGet)), "timeout_ms": float64(10000),
			"proxy": map[string]any{"ip": "127.0.0.1", "port": float64(paddr.Port), "user": "u", "pass": pass}}
	}

	s := &session{}
	s.httpOp("job", msg("example.com", "p"), nil)
	data, _, res := httpOpFrames(t, s)
	if !res.OK || !bytes.HasSuffix(data, []byte("via proxy")) {
		t.Fatalf("want the page through the proxy, got %+v, %q", res, data)
	}
	if got, want := <-targets, net.JoinHostPort(ip, strconv.Itoa(port)); got != want {
		t.Fatalf("proxy asked for %s, want %s", got, want)
	}

	s = &session{}
	s.httpOp("job", msg("other.test", "p"), nil)
	if _, _, res := httpOpFrames(t, s); res.OK || res.Error != "tls failed" {
		t.Fatalf("certificate for another name accepted through the proxy: %+v", res)
	}
	<-targets

	s = &session{}
	s.httpOp("job", msg("example.com", "wrong"), nil)
	if _, chunks, res := httpOpFrames(t, s); res.OK || res.Error != "proxy failed" || chunks != 0 {
		t.Fatalf("want proxy failed for a wrong password, got %+v", res)
	}

	// A proxy by name, without an address, or not an object is refused before any connection.
	for _, px := range []any{
		map[string]any{"ip": "localhost", "port": float64(paddr.Port)},
		map[string]any{"port": float64(paddr.Port)},
		"socks5://127.0.0.1:1",
	} {
		m := msg("example.com", "p")
		m["proxy"] = px
		s = &session{}
		s.httpOp("job", m, nil)
		if len(s.results) != 1 || s.results[0].Error != "invalid args" {
			t.Fatalf("proxy %v: want invalid args, got %+v", px, s.results)
		}
	}

	// A proxy that is not there.
	dead, _ := net.Listen("tcp", "127.0.0.1:0")
	deadPort := dead.Addr().(*net.TCPAddr).Port
	dead.Close()
	m := msg("example.com", "p")
	m["proxy"] = map[string]any{"ip": "127.0.0.1", "port": float64(deadPort)}
	s = &session{}
	s.httpOp("job", m, nil)
	if _, _, res := httpOpFrames(t, s); res.OK || res.Error != "proxy failed" {
		t.Fatalf("want proxy failed for a dead proxy, got %+v", res)
	}
}

package main

import (
	"encoding/base64"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/gorilla/websocket"
)

func TestStreamWriterKeepsSplitUTF8Whole(t *testing.T) {
	var got []string
	w := &streamWriter{on: func(p []byte) { got = append(got, string(p)) }}
	text := []byte("a€b😀c")
	for i := range text { // one byte per pipe read: every split point
		_, _ = w.Write(text[i : i+1])
	}
	w.flush()
	all := strings.Join(got, "")
	if all != string(text) {
		t.Fatalf("got %q", all)
	}
	for _, part := range got {
		if !utf8.ValidString(part) {
			t.Fatalf("chunk %q is not valid UTF-8", part)
		}
	}
	// Invalid bytes are passed on, never held forever.
	got = nil
	_, _ = w.Write([]byte{0xff, 'x'})
	if strings.Join(got, "") != "\xffx" || len(w.carry) != 0 {
		t.Fatalf("invalid byte held: %q carry=%v", got, w.carry)
	}
}

type slowWriter struct {
	mu    sync.Mutex
	delay time.Duration
	got   []byte
}

func (w *slowWriter) Write(p []byte) (int, error) {
	time.Sleep(w.delay)
	w.mu.Lock()
	w.got = append(w.got, p...)
	w.mu.Unlock()
	return len(p), nil
}

// Output whose copy waits on our own full result queue at exit is waited
// for, not cut (exec's WaitDelay lost that tail); a pipe a background
// process holds open, idle or busy, is still cut shortly after.
func TestPipeCopyWaitsForQueueButCutsHeldPipe(t *testing.T) {
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	sw := &slowWriter{delay: 500 * time.Millisecond}
	c := startCopy(r, sw)
	_, _ = w.WriteString("tail")
	w.Close()
	time.Sleep(50 * time.Millisecond) // the copy is now inside the slow Write
	if c.finish(100*time.Millisecond, time.Now().Add(time.Minute)) {
		t.Fatal("copy blocked on the queue was cut")
	}
	if string(sw.got) != "tail" {
		t.Fatalf("tail lost: %q", sw.got)
	}

	r, w, err = os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	c = startCopy(r, &slowWriter{})
	start := time.Now()
	if !c.finish(100*time.Millisecond, time.Now().Add(time.Minute)) {
		t.Fatal("held pipe not reported cut")
	}
	if d := time.Since(start); d > time.Second {
		t.Fatalf("idle held pipe cut after %v", d)
	}

	r, w2, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer w2.Close()
	stop := make(chan struct{})
	defer close(stop)
	go func() {
		for !isStopped(stop) {
			if _, err := w2.WriteString("log line\n"); err != nil {
				return
			}
			time.Sleep(time.Millisecond)
		}
	}()
	c = startCopy(r, &slowWriter{})
	start = time.Now()
	if !c.finish(100*time.Millisecond, time.Now().Add(time.Minute)) {
		t.Fatal("busy held pipe not reported cut")
	}
	if d := time.Since(start); d > time.Second {
		t.Fatalf("busy held pipe cut after %v", d)
	}
}

// A background process holding both stdout and stderr open costs one grace,
// not one per pipe.
func TestExecOutputFinishCutsBothHeldPipesInOneGrace(t *testing.T) {
	o := newExecOutput(nil, nil)
	var copies []*pipeCopy
	for _, sw := range []*streamWriter{o.out, o.err} {
		r, w, err := os.Pipe()
		if err != nil {
			t.Fatal(err)
		}
		defer w.Close()
		copies = append(copies, startCopy(r, sw))
	}
	start := time.Now()
	if !o.finish(copies[0], copies[1], time.Now().Add(time.Minute)) {
		t.Fatal("held pipes not reported cut")
	}
	if d := time.Since(start); d >= 500*time.Millisecond {
		t.Fatalf("cut after %v, want one 250 ms grace", d)
	}
	if !strings.Contains(o.stderr.String(), "kept the output open") {
		t.Fatalf("cut not noted: %q", o.stderr.String())
	}
}

// Captured output past the cap is flagged cut with no text appended to it
// (a rune split at the cap is dropped); streamed output has no capture cap
// and is never flagged for its size.
func TestExecOutputCapFlagsCapturedOutputOnly(t *testing.T) {
	finish := func(o *execOutput) bool {
		var copies []*pipeCopy
		for _, sw := range []*streamWriter{o.out, o.err} {
			r, w, err := os.Pipe()
			if err != nil {
				t.Fatal(err)
			}
			w.Close()
			copies = append(copies, startCopy(r, sw))
		}
		return o.finish(copies[0], copies[1], time.Now().Add(time.Minute))
	}
	data := []byte(strings.Repeat("x", outCap-1) + "€")
	o := newExecOutput(nil, nil)
	_, _ = o.out.Write(data)
	if !finish(o) || o.stdout.String() != string(data[:outCap-1]) || o.stderr.Len() != 0 {
		t.Fatalf("captured: %d bytes out, %q err", o.stdout.Len(), o.stderr.String())
	}
	streamed := 0
	o = newExecOutput(func(p []byte) { streamed += len(p) }, nil)
	_, _ = o.out.Write(data)
	if finish(o) || o.stdout.Len() != 0 || o.stderr.Len() != 0 || streamed != len(data) {
		t.Fatalf("streamed: out %q, err %q, %d bytes sent", o.stdout.String(), o.stderr.String(), streamed)
	}
}

type fakeShell struct {
	dead      bool
	discarded atomic.Bool
}

func (f *fakeShell) alive() bool { return !f.dead }
func (f *fakeShell) discard()    { f.discarded.Store(true) }

// A take while the refill is still starting waits for it instead of
// spawning cold; cancel and timeout end that wait without losing the shell,
// and a refill that failed or died leaves the caller to spawn its own.
func TestWarmShellTakeWaitsForRefillInFlight(t *testing.T) {
	spawns := make(chan chan *fakeShell, 4) // each spawn returns what is sent on its channel; nil fails
	w := &warmShell[*fakeShell]{spawn: func() (*fakeShell, error) {
		res := make(chan *fakeShell)
		spawns <- res
		if s := <-res; s != nil {
			return s, nil
		}
		return nil, errors.New("spawn failed")
	}}
	nextSpawn := func() chan *fakeShell {
		select {
		case res := <-spawns:
			return res
		case <-time.After(5 * time.Second):
			t.Fatal("no refill started")
			return nil
		}
	}
	type took struct {
		p  *fakeShell
		ok bool
	}
	takes := make(chan took, 1)
	takeAsync := func() {
		go func() {
			p, ok := w.take(nil, time.Minute)
			takes <- took{p, ok}
		}()
	}

	if p, ok := w.take(nil, time.Minute); p != nil || !ok {
		t.Fatalf("nothing warm or starting: got %v %v, want a cold spawn", p, ok)
	}
	refill := nextSpawn()
	takeAsync()
	select {
	case got := <-takes:
		t.Fatalf("take did not wait for the refill in flight: %v", got)
	case <-time.After(100 * time.Millisecond):
	}
	s1 := &fakeShell{}
	refill <- s1
	if got := <-takes; got.p != s1 || !got.ok {
		t.Fatalf("got %v, want the refill's shell", got)
	}

	refill = nextSpawn()
	cancel := make(chan struct{})
	close(cancel)
	if p, ok := w.take(cancel, time.Minute); p != nil || ok {
		t.Fatalf("cancelled wait: got %v %v", p, ok)
	}
	if p, ok := w.take(nil, 10*time.Millisecond); p != nil || ok {
		t.Fatalf("timed out wait: got %v %v", p, ok)
	}
	s2 := &fakeShell{}
	refill <- s2
	if p, ok := w.take(nil, time.Minute); p != s2 || !ok {
		t.Fatalf("shell of an abandoned wait lost: got %v %v", p, ok)
	}

	refill = nextSpawn()
	takeAsync()
	refill <- nil
	if got := <-takes; got.p != nil || !got.ok {
		t.Fatalf("failed refill: got %v, want a cold spawn", got)
	}
	refill = nextSpawn()
	takeAsync()
	dead := &fakeShell{dead: true}
	refill <- dead
	if got := <-takes; got.p != nil || !got.ok || !dead.discarded.Load() {
		t.Fatalf("dead refill: got %v, discarded %v", got, dead.discarded.Load())
	}
	nextSpawn() <- nil
}

func TestCommandRequiresDirectory(t *testing.T) {
	dir := t.TempDir()
	if err := checkDir(dir); err != nil {
		t.Fatal(err)
	}
	f, err := os.CreateTemp(dir, "file")
	if err != nil {
		t.Fatal(err)
	}
	f.Close()
	if err := checkDir(f.Name()); err == nil || err.Error() != "not a directory" {
		t.Fatalf("regular file accepted as cwd: %v", err)
	}
	if err := checkDir(f.Name() + ".missing"); !os.IsNotExist(err) {
		t.Fatalf("missing cwd: %v", err)
	}
}

func TestPSBootstrapIsOneLineAndCarriesCwdAndScript(t *testing.T) {
	cwd := `C:\Users\Jo’s 'dir'`
	cmd := "if ($true) {\n  cargo build\n}\n"
	line := psBootstrap(cwd, cmd)
	if !regexp.MustCompile(`try \{ Set-Location -LiteralPath [^;]+ -ErrorAction Stop; [^}]+\} catch \{ [^}]*exit 127 \}; \. \(\[ScriptBlock\]::Create`).MatchString(line) {
		t.Fatalf("a failed chdir must stop before the script runs: %q", line)
	}
	if strings.Count(line, "\n") != 1 || !strings.HasSuffix(line, "\n") {
		t.Fatalf("bootstrap must be a single stdin line: %q", line)
	}
	enc := regexp.MustCompile(`FromBase64String\('([^']*)'\)`).FindAllStringSubmatch(line, -1)
	if len(enc) != 2 {
		t.Fatalf("want cwd and script payloads: %q", line)
	}
	dec := func(s string) string {
		b, err := base64.StdEncoding.DecodeString(s)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	if dec(enc[0][1]) != cwd {
		t.Fatalf("cwd round trip: %q", dec(enc[0][1]))
	}
	if script := dec(enc[1][1]); script != cmd+psGuard {
		t.Fatalf("script round trip: %q", script)
	}
	if !strings.Contains(line, "$PSDefaultParameterValues['Out-File:Encoding'] = 'utf8'") {
		t.Fatalf("redirection must write UTF-8: %q", line)
	}
}

// Results are delivered by one writer goroutine, in order, after being
// queued offline; producers never write to the socket themselves.
func TestWriterDeliversQueuedResultsInOrder(t *testing.T) {
	got := make(chan string, 8)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()
		for {
			var res jobRes
			if err := c.ReadJSON(&res); err != nil {
				return
			}
			got <- res.ID
		}
	}))
	defer srv.Close()
	conn, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(srv.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	s := &session{}
	s.sendRes("a", true, 0, "", "", "")
	s.sendRes("b", true, 0, "", "", "")
	s.mu.Lock()
	s.conn, s.ready = conn, true
	s.mu.Unlock()
	go s.writer(conn)
	s.sendRes("c", true, 0, "", "", "")
	for _, want := range []string{"a", "b", "c"} {
		select {
		case id := <-got:
			if id != want {
				t.Fatalf("got %s, want %s", id, want)
			}
		case <-time.After(2 * time.Second):
			t.Fatalf("result %s not delivered", want)
		}
	}
	s.closeConn()
}

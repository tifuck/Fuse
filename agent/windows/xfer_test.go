package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"testing"
	"time"
)

const xferID = "0123456789abcdef0123"

func xferCall(t *testing.T, action, tid string, fields map[string]any) (map[string]any, error) {
	t.Helper()
	msg := map[string]any{"op": "write_binary", "action": action, "transfer": tid}
	for k, v := range fields {
		msg[k] = v
	}
	// Through JSON, as the session parses a frame: numbers arrive as float64.
	b, _ := json.Marshal(msg)
	parsed := map[string]any{}
	if err := json.Unmarshal(b, &parsed); err != nil {
		t.Fatal(err)
	}
	return writeBinary(nil, xferEpoch(nil), parsed)
}

func xferOK(t *testing.T, action, tid string, fields map[string]any) map[string]any {
	t.Helper()
	res, err := xferCall(t, action, tid, fields)
	if err != nil || res["ok"] != true {
		t.Fatalf("%s %v: %v %v", action, fields, res, err)
	}
	return res
}

func xferFails(t *testing.T, action, tid string, fields map[string]any, want string) {
	t.Helper()
	if res, err := xferCall(t, action, tid, fields); err == nil || err.Error() != want {
		t.Fatalf("%s %v: got %v %v, want %q", action, fields, res, err, want)
	}
}

func xferChunkArgs(offset int, data []byte) map[string]any {
	return map[string]any{"offset": offset, "data": base64.StdEncoding.EncodeToString(data)}
}

func partExists(dir, tid string) bool {
	_, err := os.Lstat(filepath.Join(dir, ".fuse-copy-"+tid[:16]+".part"))
	return err == nil
}

func TestWriteBinary(t *testing.T) {
	defer xferAbortAll(nil)
	// A chunk ahead of a gap that is never filled fails after this, not 30 s.
	defer func(saved time.Duration) { xferWait = saved }(xferWait)
	xferWait = 100 * time.Millisecond
	dir := t.TempDir()
	data := make([]byte, 70000)
	for i := range data {
		data[i] = byte(i * 7)
	}
	digest := sha256.Sum256(data)
	sum := hex.EncodeToString(digest[:])

	// New file: chunks in order, sha256, 0644, no part file left.
	target := filepath.Join(dir, "new")
	res := xferOK(t, "open", xferID, map[string]any{"path": target, "size": len(data)})
	if res["existed"] != false || res["old_size"] != nil {
		t.Fatal(res)
	}
	if !partExists(dir, xferID) {
		t.Fatal("no part file")
	}
	xferFails(t, "open", xferID, map[string]any{"path": target, "size": 1}, "transfer already open")
	if res := xferOK(t, "chunk", xferID, xferChunkArgs(0, data[:40000])); res["written"] != int64(40000) {
		t.Fatal(res)
	}
	if res := xferOK(t, "chunk", xferID, xferChunkArgs(40000, data[40000:])); res["written"] != int64(70000) {
		t.Fatal(res)
	}
	res = xferOK(t, "commit", xferID, map[string]any{"sha256": sum})
	if res["size"] != int64(len(data)) || res["sha256"] != sum || partExists(dir, xferID) {
		t.Fatal(res)
	}
	if got, err := os.ReadFile(target); err != nil || !bytes.Equal(got, data) {
		t.Fatal("content", err)
	}
	if st, _ := os.Stat(target); runtime.GOOS != "windows" && st.Mode().Perm() != 0644 {
		t.Fatal(st.Mode())
	}
	xferFails(t, "chunk", xferID, xferChunkArgs(0, []byte{0}), "transfer not found")

	// Replace an existing file: a new file renamed over it, its mode kept.
	old := filepath.Join(dir, "old")
	if err := os.WriteFile(old, []byte("old"), 0640); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(old, 0640); err != nil {
		t.Fatal(err)
	}
	before, _ := os.Stat(old)
	res = xferOK(t, "open", xferID, map[string]any{"path": old, "size": 5})
	if res["existed"] != true || res["old_size"] != int64(3) {
		t.Fatal(res)
	}
	xferOK(t, "chunk", xferID, xferChunkArgs(0, []byte("hello")))
	xferOK(t, "commit", xferID, nil)
	after, _ := os.Stat(old)
	if got, _ := os.ReadFile(old); string(got) != "hello" || os.SameFile(before, after) ||
		(runtime.GOOS != "windows" && after.Mode().Perm() != 0640) {
		t.Fatal(string(got), after.Mode())
	}

	// A sha256 mismatch: the temp goes, the target is untouched.
	xferOK(t, "open", xferID, map[string]any{"path": old, "size": 3})
	xferOK(t, "chunk", xferID, xferChunkArgs(0, []byte("abc")))
	xferFails(t, "commit", xferID, map[string]any{"sha256": sum}, "sha256 mismatch: the written file does not match the source")
	if got, _ := os.ReadFile(old); string(got) != "hello" || partExists(dir, xferID) {
		t.Fatal("target changed or part file left", string(got))
	}

	// Out of order (ahead of a gap never filled, behind, past the window),
	// oversized, size mismatch at commit (which drops it).
	short := filepath.Join(dir, "short")
	xferOK(t, "open", xferID, map[string]any{"path": short, "size": 10})
	xferFails(t, "chunk", xferID, xferChunkArgs(5, []byte{0}), "out of order chunk: expected offset 0")
	xferOK(t, "chunk", xferID, xferChunkArgs(0, data[:4]))
	xferFails(t, "chunk", xferID, xferChunkArgs(0, []byte{0}), "out of order chunk: expected offset 4")
	xferWait = time.Minute
	start := time.Now()
	xferFails(t, "chunk", xferID, xferChunkArgs(xferWindow+4, []byte{0}), "out of order chunk: expected offset 4")
	if time.Since(start) > 10*time.Second {
		t.Fatal("a chunk past the window waited")
	}
	xferWait = 100 * time.Millisecond
	xferFails(t, "chunk", xferID, xferChunkArgs(4, data[:7]), "chunk exceeds declared size")
	xferFails(t, "chunk", xferID, map[string]any{"offset": 4, "data": "A=AA"}, "invalid chunk data")
	xferFails(t, "chunk", xferID, map[string]any{"offset": 4, "data": "AA\n=="}, "invalid chunk data")
	xferFails(t, "chunk", xferID, map[string]any{"offset": 4, "data": ""}, "invalid chunk data")
	xferFails(t, "chunk", xferID, map[string]any{"offset": 4.5, "data": "AA=="}, "invalid chunk offset")
	if !partExists(dir, xferID) {
		t.Fatal("a refused chunk dropped the transfer")
	}
	xferFails(t, "commit", xferID, nil, "size mismatch: wrote 4 of 10")
	if _, err := os.Lstat(short); partExists(dir, xferID) || err == nil {
		t.Fatal("size mismatch left files")
	}

	// A chunk over 512 KiB decoded is refused; exactly 512 KiB is not.
	huge := make([]byte, xferChunkMax+3)
	xferOK(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "huge"), "size": len(huge)})
	xferFails(t, "chunk", xferID, xferChunkArgs(0, huge), "invalid chunk data")
	xferOK(t, "chunk", xferID, xferChunkArgs(0, huge[:xferChunkMax]))

	// Abort removes the part file; again (or unknown) is still ok.
	xferOK(t, "abort", xferID, nil)
	xferOK(t, "abort", xferID, nil)
	if _, err := os.Lstat(filepath.Join(dir, "huge")); partExists(dir, xferID) || err == nil {
		t.Fatal("abort left files")
	}

	// Targets and parents refused at open; size, id and action validated.
	if err := os.Mkdir(filepath.Join(dir, "sub"), 0700); err != nil {
		t.Fatal(err)
	}
	xferFails(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "sub"), "size": 1}, "is a directory")
	if runtime.GOOS != "windows" {
		if err := os.Symlink("new", filepath.Join(dir, "link")); err != nil {
			t.Fatal(err)
		}
		xferFails(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "link"), "size": 1}, "write target must be a regular file")
	}
	xferFails(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "missing", "f"), "size": 1}, "parent directory does not exist")
	xferFails(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "new", "f"), "size": 1}, "parent directory does not exist")
	for _, size := range []any{2147483649, 1.5, -1, "1", nil} {
		xferFails(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "x"), "size": size}, "invalid size")
	}
	xferFails(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "x")}, "invalid size")
	xferFails(t, "open", "0123456789ABCDEF", nil, "invalid transfer id")
	xferFails(t, "open", "0123456789abcde", nil, "invalid transfer id")
	xferFails(t, "frob", xferID, nil, "unknown write_binary action")
	if partExists(dir, xferID) {
		t.Fatal("a refused open left a part file")
	}
	xferOK(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "x"), "size": binaryFileMax})
	xferOK(t, "abort", xferID, nil)

	// At most 16 open transfers; a session end drops them all.
	var ids []string
	for i := 0; i <= xferMax; i++ {
		ids = append(ids, fmt.Sprintf("%016x", i+0x100))
	}
	for _, id := range ids[:xferMax] {
		xferOK(t, "open", id, map[string]any{"path": filepath.Join(dir, id), "size": 1})
	}
	xferFails(t, "open", ids[xferMax], map[string]any{"path": filepath.Join(dir, "over"), "size": 1}, "too many open transfers")
	xferAbortAll(nil)
	for _, id := range ids[:xferMax] {
		if partExists(dir, id) {
			t.Fatal("abort all left", id)
		}
	}

	// The idle reaper.
	xferOK(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "idle"), "size": 1})
	xferReap(time.Now())
	if !partExists(dir, xferID) {
		t.Fatal("reaped a fresh transfer")
	}
	saved := xferIdle
	xferIdle = 0
	xferReap(time.Now().Add(time.Millisecond))
	xferIdle = saved
	// The drop runs off the reaper's goroutine; the chunk waits for it.
	xferFails(t, "chunk", xferID, xferChunkArgs(0, []byte{0}), "transfer not found")
	if partExists(dir, xferID) {
		t.Fatal("idle transfer not reaped")
	}
}

func TestWriteBinaryChunksAhead(t *testing.T) {
	defer xferAbortAll(nil)
	defer func(saved time.Duration) { xferWait = saved }(xferWait)
	xferWait = time.Minute
	dir := t.TempDir()
	data := make([]byte, 70000)
	for i := range data {
		data[i] = byte(i * 7)
	}
	const n = 17500
	chunk := func(i int) error {
		_, err := writeBinary(nil, xferEpoch(nil), map[string]any{"action": "chunk", "transfer": xferID, "offset": float64(i * n),
			"data": base64.StdEncoding.EncodeToString(data[i*n : (i+1)*n])})
		return err
	}

	// Chunks a little ahead wait for the ones before them: sent last to
	// first, each on its own goroutine as the job hub runs them, they land in
	// order and the sha256 holds.
	target := filepath.Join(dir, "ahead")
	xferOK(t, "open", xferID, map[string]any{"path": target, "size": len(data)})
	errs := make(chan error, 3)
	for i := 3; i >= 1; i-- {
		go func() { errs <- chunk(i) }()
	}
	time.Sleep(50 * time.Millisecond) // time to reach the wait
	if err := chunk(0); err != nil {
		t.Fatal(err)
	}
	for range 3 {
		if err := <-errs; err != nil {
			t.Fatal(err)
		}
	}
	digest := sha256.Sum256(data)
	xferOK(t, "commit", xferID, map[string]any{"sha256": hex.EncodeToString(digest[:])})
	if got, err := os.ReadFile(target); err != nil || !bytes.Equal(got, data) {
		t.Fatal("content", err)
	}

	// An abort, a session end or the reaper wakes a chunk waiting on a gap at once.
	for _, end := range []func(){
		func() { xferOK(t, "abort", xferID, nil) },
		func() { xferAbortAll(nil) },
		func() {
			saved := xferIdle
			xferIdle = 0
			xferReap(time.Now().Add(time.Millisecond))
			xferIdle = saved
		},
	} {
		xferOK(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "wake"), "size": 10})
		waiter := make(chan error, 1)
		go func() {
			_, err := writeBinary(nil, xferEpoch(nil), map[string]any{"action": "chunk", "transfer": xferID, "offset": float64(5), "data": "AA=="})
			waiter <- err
		}()
		time.Sleep(50 * time.Millisecond)
		end()
		select {
		case err := <-waiter:
			if err == nil || err.Error() != "transfer not found" || partExists(dir, xferID) {
				t.Fatal(err)
			}
		case <-time.After(10 * time.Second):
			t.Fatal("the waiting chunk was not woken")
		}
	}
}

func TestWriteBinaryVerifiesThePart(t *testing.T) {
	defer xferAbortAll(nil)
	dir := t.TempDir()
	target := filepath.Join(dir, "target")
	if err := os.WriteFile(target, []byte("old"), 0600); err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256([]byte("abc"))
	for _, truncate := range []bool{false, true} {
		xferOK(t, "open", xferID, map[string]any{"path": target, "size": 3})
		xferOK(t, "chunk", xferID, xferChunkArgs(0, []byte("abc")))
		x := xferLock(nil, xferID, xferEpoch(nil))
		var err error
		want := "sha256 mismatch: the written file does not match the source"
		if truncate {
			err = x.f.Truncate(1)
			want = "size mismatch: staged file changed"
		} else {
			_, err = x.f.WriteAt([]byte("x"), 1)
		}
		x.mu.Unlock()
		if err != nil {
			t.Fatal(err)
		}
		xferFails(t, "commit", xferID, map[string]any{"sha256": hex.EncodeToString(digest[:])}, want)
		if got, err := os.ReadFile(target); err != nil || string(got) != "old" || partExists(dir, xferID) {
			t.Fatal("target changed or part file left", string(got), err)
		}
	}
}

func TestWriteBinaryEdges(t *testing.T) {
	defer xferAbortAll(nil)
	dir := t.TempDir()
	const xferID2 = "fedcba9876543210fedc"

	// Zero bytes: no chunk, the sha256 of empty input, an empty file.
	empty := sha256.Sum256(nil)
	zero := filepath.Join(dir, "zero")
	xferOK(t, "open", xferID, map[string]any{"path": zero, "size": 0})
	xferOK(t, "commit", xferID, map[string]any{"sha256": hex.EncodeToString(empty[:])})
	if st, err := os.Lstat(zero); err != nil || !st.Mode().IsRegular() || st.Size() != 0 || partExists(dir, xferID) {
		t.Fatal(st, err)
	}

	// The target swapped for a symlink or a directory after open: commit
	// refuses, leaves it as it is and removes the temp.
	swap := filepath.Join(dir, "swap")
	if runtime.GOOS != "windows" {
		xferOK(t, "open", xferID, map[string]any{"path": swap, "size": 1})
		xferOK(t, "chunk", xferID, xferChunkArgs(0, []byte("x")))
		if err := os.Symlink("zero", swap); err != nil {
			t.Fatal(err)
		}
		xferFails(t, "commit", xferID, nil, "write target must be a regular file")
		if dest, err := os.Readlink(swap); err != nil || dest != "zero" || partExists(dir, xferID) {
			t.Fatal("symlink target touched or part file left", dest, err)
		}
		if err := os.Remove(swap); err != nil {
			t.Fatal(err)
		}
	}
	xferOK(t, "open", xferID, map[string]any{"path": swap, "size": 1})
	xferOK(t, "chunk", xferID, xferChunkArgs(0, []byte("x")))
	if err := os.Mkdir(swap, 0700); err != nil {
		t.Fatal(err)
	}
	xferFails(t, "commit", xferID, nil, "is a directory")
	if st, err := os.Lstat(swap); err != nil || !st.IsDir() || partExists(dir, xferID) {
		t.Fatal("directory target touched or part file left", err)
	}

	// Two transfers to one target: separate temps, the last commit wins.
	same := filepath.Join(dir, "same")
	xferOK(t, "open", xferID, map[string]any{"path": same, "size": 3})
	xferOK(t, "open", xferID2, map[string]any{"path": same, "size": 3})
	if !partExists(dir, xferID) || !partExists(dir, xferID2) {
		t.Fatal("temps not separate")
	}
	xferOK(t, "chunk", xferID2, xferChunkArgs(0, []byte("two")))
	xferOK(t, "chunk", xferID, xferChunkArgs(0, []byte("one")))
	xferOK(t, "commit", xferID2, nil)
	if got, _ := os.ReadFile(same); string(got) != "two" || !partExists(dir, xferID) {
		t.Fatal("first commit", string(got))
	}
	xferOK(t, "commit", xferID, nil)
	if got, _ := os.ReadFile(same); string(got) != "one" || partExists(dir, xferID) || partExists(dir, xferID2) {
		t.Fatal("last commit", string(got))
	}

	// The same in parallel: both commit, and the file is one of them whole.
	put := func(tid string, data []byte) error {
		sum := sha256.Sum256(data)
		for _, m := range []map[string]any{
			{"action": "open", "path": same, "size": float64(len(data))},
			{"action": "chunk", "offset": float64(0), "data": base64.StdEncoding.EncodeToString(data)},
			{"action": "commit", "sha256": hex.EncodeToString(sum[:])},
		} {
			m["transfer"] = tid
			if _, err := writeBinary(nil, xferEpoch(nil), m); err != nil {
				return err
			}
		}
		return nil
	}
	contents := [][]byte{bytes.Repeat([]byte("a"), 100000), bytes.Repeat([]byte("b"), 100000)}
	errs := make([]error, 2)
	var wg sync.WaitGroup
	for i, tid := range []string{xferID, xferID2} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			errs[i] = put(tid, contents[i])
		}()
	}
	wg.Wait()
	got, _ := os.ReadFile(same)
	if errs[0] != nil || errs[1] != nil || !(bytes.Equal(got, contents[0]) || bytes.Equal(got, contents[1])) ||
		partExists(dir, xferID) || partExists(dir, xferID2) {
		t.Fatal("parallel transfers", errs, len(got))
	}

	// A session end between open's start and its insert: refused, no temp.
	xferOpenHook = func() { xferAbortAll(nil) }
	xferFails(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "late"), "size": 1}, "session ended")
	xferOpenHook = nil
	if partExists(dir, xferID) {
		t.Fatal("session ended left a part file")
	}
	xferOK(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "late"), "size": 1})
	xferOK(t, "abort", xferID, nil)
}

// An open that waited in the queue while its session ended is refused when
// it runs: nothing would abort its part file.
func TestWriteBinaryRefusesQueuedOpenAfterSessionEnd(t *testing.T) {
	defer xferAbortAll(nil)
	dir := t.TempDir()
	gen := xferEpoch(nil)
	xferAbortAll(nil)
	_, err := writeBinary(nil, gen, map[string]any{"action": "open", "transfer": xferID, "path": filepath.Join(dir, "queued"), "size": float64(1)})
	if err == nil || err.Error() != "session ended" || partExists(dir, xferID) {
		t.Fatalf("queued open: %v", err)
	}
	xferOK(t, "open", xferID, map[string]any{"path": filepath.Join(dir, "queued"), "size": 1})
	xferOK(t, "abort", xferID, nil)
}

func TestDisconnectRetiresBusyTransferOnce(t *testing.T) {
	s := &session{jobs: newJobHub()}
	dir := t.TempDir()
	target := filepath.Join(dir, "file")
	gen := xferEpoch(s)
	if _, err := writeBinary(s, gen, map[string]any{"action": "open", "transfer": xferID, "path": target, "size": 0}); err != nil {
		t.Fatal(err)
	}
	x := xferLock(s, xferID, gen) // WriteAt or Sync still owns the slot
	if x == nil {
		t.Fatal("not open")
	}
	done := make(chan struct{})
	go func() {
		xferDisconnect(s)
		first := x.cleanup
		for range 10 {
			xferDisconnect(s)
		}
		if first == nil || first != x.cleanup {
			t.Error("reconnects did not share one cleanup")
		}
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		x.mu.Unlock()
		t.Fatal("reconnect waited for transfer I/O")
	}
	if xferEpoch(s) == gen || s.idleForUpdate() {
		t.Error("transfer not invalidated or slot released too soon")
	}
	if _, err := writeBinary(s, xferEpoch(s), map[string]any{"action": "commit", "transfer": xferID}); err == nil {
		t.Error("new session committed the old part")
	}
	x.mu.Unlock()
	s.shutdown()
	if partExists(dir, xferID) || xferActive(s) {
		t.Fatal("shutdown did not drain deferred cleanup")
	}
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatal("old commit landed")
	}
}

func TestWriteBinaryDispatch(t *testing.T) {
	s := &session{}
	defer xferAbortAll(s)
	defer func(saved time.Duration) { xferWait = saved }(xferWait)
	xferWait = 100 * time.Millisecond
	dir := t.TempDir()
	run := func(fields map[string]any) jobRes {
		t.Helper()
		msg := map[string]any{"id": "wb", "op": "write_binary", "transfer": xferID}
		for k, v := range fields {
			msg[k] = v
		}
		h := newJobHub()
		h.live["wb"] = &liveJob{id: "wb", cancel: make(chan struct{})}
		s.results = nil
		h.run(s, msg)
		if len(h.live) != 0 || len(s.results) != 1 {
			t.Fatal("job not finalized")
		}
		return s.results[0]
	}
	res := run(map[string]any{"action": "open", "path": filepath.Join(dir, "f"), "size": float64(1)})
	var out map[string]any
	if !res.OK || json.Unmarshal([]byte(res.Out), &out) != nil || out["ok"] != true || out["existed"] != false {
		t.Fatal(res)
	}
	res = run(map[string]any{"action": "chunk", "offset": float64(1), "data": "AA=="})
	if res.OK || res.Error != "out of order chunk: expected offset 0" || res.Err != res.Error {
		t.Fatal(res)
	}
	res = run(map[string]any{"action": "abort"})
	if !res.OK || res.Out != `{"ok":true}` {
		t.Fatal(res)
	}
}

// write_binary: a file streamed in chunks, which the server's copy_file
// relays from another host. Each transfer writes .fuse-copy-<id>.part in its
// pinned parent folder and renames it over the target on commit; abort, the
// idle reaper and a session end remove it, so no part file outlives its
// transfer. Mirrors agent/src/xfer.c.
package main

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"io"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	xferMax      = 16        // open transfers per connector
	xferChunkMax = 512 << 10 // decoded bytes per chunk
	xferB64Max   = 699052    // base64 length of xferChunkMax
)

// A chunk up to this far ahead of what was written waits for the rest.
const xferWindow = 4 * xferChunkMax

// A transfer idle this long is aborted. Tests lower it.
var xferIdle = 300 * time.Second

// How long a chunk ahead waits before it fails as out of order. Tests lower it.
var xferWait = 30 * time.Second

// xferOpenHook, for tests only, runs in open just before the transfer is added.
var xferOpenHook func()

type xfer struct {
	mu            sync.Mutex // held for one operation on this transfer
	id            string
	owner         *session      // only its session may use or end it
	gen           uint64        // immutable: a reconnect reuses owner
	cleanup       chan struct{} // under xferMu, one deferred drop per slot
	gone          bool          // dropped: a caller that waited on mu finds nothing
	pin           *pinnedDir
	f             *os.File
	tmp, base     string
	size, written int64
	sum           hash.Hash
	last          time.Time
	old           os.FileInfo   // the file being replaced, or nil
	moved         chan struct{} // closed when written advances or the transfer is dropped
}

var (
	xferMu sync.Mutex
	xfers  = map[string]*xfer{}
	// Bumped under xferMu by each end of the owning session: an operation
	// taken in before one must not act after it.
	xferGen = map[*session]uint64{}
)

func validTransfer(t string) bool {
	if len(t) < 16 || len(t) > 64 {
		return false
	}
	for _, c := range t {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}

// bareErr drops the op and path os adds: the reply carries the cause only,
// as the C connector's strerror text.
func bareErr(err error) error {
	var pe *os.PathError
	if errors.As(err, &pe) {
		return pe.Err
	}
	var le *os.LinkError
	if errors.As(err, &le) {
		return le.Err
	}
	return err
}

// An open transfer stays busy between jobs, even after the last result sent.
func xferActive(owner *session) bool {
	xferMu.Lock()
	defer xferMu.Unlock()
	for _, x := range xfers {
		if x.owner == owner {
			return true
		}
	}
	return false
}

// xferEpoch is owner's session generation; intake records it with each job.
func xferEpoch(owner *session) uint64 {
	xferMu.Lock()
	defer xferMu.Unlock()
	return xferGen[owner]
}

// writeBinary runs one write_binary action taken in at generation gen: one
// that waited in the queue while its session ended is refused, or an open
// would leave a part file nobody aborts.
func writeBinary(owner *session, gen uint64, msg map[string]any) (map[string]any, error) {
	if gen != xferEpoch(owner) {
		return nil, errors.New("session ended")
	}
	tid, _ := msg["transfer"].(string)
	if !validTransfer(tid) {
		return nil, errors.New("invalid transfer id")
	}
	switch action, _ := msg["action"].(string); action {
	case "open":
		return xferOpen(owner, tid, msg, gen)
	case "chunk":
		return xferChunk(owner, tid, gen, msg)
	case "commit":
		return xferCommit(owner, tid, gen, msg)
	case "abort":
		// Idempotent: an unknown transfer is already gone.
		if x := xferLock(owner, tid, gen); x != nil {
			x.drop(true)
			x.mu.Unlock()
		}
		return map[string]any{"ok": true}, nil
	}
	return nil, errors.New("unknown write_binary action")
}

// xferLock is owner's open transfer named id with its mu held, or nil.
func xferLock(owner *session, id string, gen uint64) *xfer {
	xferMu.Lock()
	x := xfers[id]
	xferMu.Unlock()
	if x == nil || x.owner != owner || x.gen != gen {
		return nil
	}
	x.mu.Lock()
	if x.gone || gen != xferEpoch(owner) {
		x.mu.Unlock()
		return nil
	}
	return x
}

// drop closes the transfer, removing its temp file if asked; the caller
// holds x.mu. Closed first: Windows cannot delete an open file.
func (x *xfer) drop(remove bool) {
	if x.f != nil {
		// A delayed cleanup must not unlink a replacement at the part name.
		// Windows holds that name without FILE_SHARE_DELETE until Close.
		if remove && runtime.GOOS != "windows" {
			part, err := x.f.Stat()
			current, statErr := x.pin.lstat(x.tmp)
			remove = err == nil && statErr == nil && os.SameFile(part, current)
		}
		x.f.Close()
		x.f = nil
	}
	if remove {
		x.pin.remove(x.tmp)
	}
	x.pin.release()
	x.gone = true
	x.wake()
	xferMu.Lock()
	if xfers[x.id] == x {
		delete(xfers, x.id)
	}
	xferMu.Unlock()
}

// wake lets the chunks waiting on this transfer look again; the caller holds x.mu.
func (x *xfer) wake() {
	close(x.moved)
	x.moved = make(chan struct{})
}

func xferOpen(owner *session, tid string, msg map[string]any, gen uint64) (map[string]any, error) {
	size, ok := binaryInt(msg, "size", -1, 0, binaryFileMax)
	if !ok || size < 0 {
		return nil, errors.New("invalid size")
	}
	path := expandHome(jsonStr(msg, "path", ""))
	if strings.HasSuffix(path, "/") || strings.HasSuffix(path, string(filepath.Separator)) {
		return nil, errors.New("is a directory")
	}
	dir, base := filepath.Dir(path), filepath.Base(path)
	xferMu.Lock()
	_, dup := xfers[tid]
	n := len(xfers)
	xferMu.Unlock()
	if dup {
		return nil, errors.New("transfer already open")
	}
	if n >= xferMax {
		return nil, errors.New("too many open transfers")
	}
	if st, err := os.Stat(dir); err != nil || !st.IsDir() {
		if err == nil || os.IsNotExist(err) || errors.Is(err, syscall.ENOTDIR) {
			return nil, errors.New("parent directory does not exist")
		}
		return nil, bareErr(err)
	}
	// The check, the temp file and the rename all act on this one folder,
	// as writeFileAtomic does.
	pin, err := pinDir(dir)
	if err != nil {
		return nil, bareErr(err)
	}
	if err := pin.hold(); err != nil {
		pin.release()
		return nil, bareErr(err)
	}
	old, err := pin.lstat(base)
	switch {
	case err == nil && old.IsDir():
		err = errors.New("is a directory")
	case err == nil && !old.Mode().IsRegular():
		err = errors.New("write target must be a regular file")
	case os.IsNotExist(err):
		old, err = nil, nil
	}
	if err != nil {
		pin.release()
		return nil, bareErr(err)
	}
	tmp := ".fuse-copy-" + tid[:16] + ".part"
	f, err := pin.create(tmp)
	if err != nil {
		pin.release()
		return nil, bareErr(err)
	}
	x := &xfer{id: tid, owner: owner, gen: gen, pin: pin, f: f, tmp: tmp, base: base, size: size, sum: sha256.New(), last: time.Now(), old: old, moved: make(chan struct{})}
	if old != nil {
		// Before any content lands: the temp file starts with the folder's
		// inherited ACL, not the original file's.
		if err := preserveFileSecurity(filepath.Join(dir, base), f, old); err != nil {
			x.drop(true)
			return nil, fmt.Errorf("cannot carry the target's access control over: %v", bareErr(err))
		}
	}
	if xferOpenHook != nil {
		xferOpenHook()
	}
	xferMu.Lock()
	ended := xferGen[owner] != gen
	_, dup = xfers[tid]
	n = len(xfers)
	if !ended && !dup && n < xferMax {
		xfers[tid] = x
	}
	xferMu.Unlock()
	if ended || dup || n >= xferMax {
		x.drop(true)
		if ended {
			return nil, errors.New("session ended")
		}
		if dup {
			return nil, errors.New("transfer already open")
		}
		return nil, errors.New("too many open transfers")
	}
	res := map[string]any{"ok": true, "existed": old != nil, "old_size": nil}
	if old != nil {
		res["old_size"] = old.Size()
	}
	return res, nil
}

func xferChunk(owner *session, tid string, gen uint64, msg map[string]any) (map[string]any, error) {
	offset, ok := binaryInt(msg, "offset", -1, 0, binaryFileMax)
	if !ok || offset < 0 {
		return nil, errors.New("invalid chunk offset")
	}
	data, _ := msg["data"].(string)
	// Strict still skips CR and LF: refuse them, as the C connector does.
	if len(data) == 0 || len(data) > xferB64Max || len(data)%4 != 0 || strings.ContainsAny(data, "\r\n") {
		return nil, errors.New("invalid chunk data")
	}
	buf, err := base64.StdEncoding.Strict().DecodeString(data)
	if err != nil || len(buf) < 1 || len(buf) > xferChunkMax {
		return nil, errors.New("invalid chunk data")
	}
	x := xferLock(owner, tid, gen)
	if x == nil {
		return nil, errors.New("transfer not found")
	}
	defer x.mu.Unlock()
	// Each chunk runs on its own goroutine and the server keeps several in
	// flight: one a little ahead waits (mu released) for those before it.
	if offset > x.written && offset-x.written < xferWindow {
		timeout := time.NewTimer(xferWait)
		defer timeout.Stop()
		for waiting := true; waiting && offset > x.written; {
			moved := x.moved
			x.mu.Unlock()
			select {
			case <-moved:
			case <-timeout.C:
				waiting = false
			}
			x.mu.Lock()
			if x.gone || gen != xferEpoch(owner) { // aborted, reaped or the session ended
				return nil, errors.New("transfer not found")
			}
		}
	}
	if offset != x.written {
		return nil, fmt.Errorf("out of order chunk: expected offset %d", x.written)
	}
	if int64(len(buf)) > x.size-x.written {
		return nil, errors.New("chunk exceeds declared size")
	}
	// At the offset: a retried chunk after a failed write lands on the same
	// bytes. The transfer stays open for an abort.
	if _, err := x.f.WriteAt(buf, offset); err != nil {
		return nil, bareErr(err)
	}
	if gen != xferEpoch(owner) {
		return nil, errors.New("session ended")
	}
	x.sum.Write(buf)
	x.written += int64(len(buf))
	x.last = time.Now()
	x.wake()
	return map[string]any{"ok": true, "written": x.written}, nil
}

// Hash what is on disk after Sync. A part file may have changed since a
// chunk landed; matching the stream digest alone cannot detect that.
func (x *xfer) verifyPart(gen uint64, sum string) error {
	part, err := x.f.Stat()
	if err != nil {
		return err
	}
	if part.Size() != x.size {
		return errors.New("size mismatch: staged file changed")
	}
	h := sha256.New()
	r := io.NewSectionReader(x.f, 0, x.size)
	buf := make([]byte, 64<<10)
	for left := x.size; left > 0; {
		if gen != xferEpoch(x.owner) {
			return errors.New("session ended")
		}
		n, err := io.ReadFull(r, buf[:min(int64(len(buf)), left)])
		if err != nil {
			return err
		}
		h.Write(buf[:n])
		left -= int64(n)
	}
	if hex.EncodeToString(h.Sum(nil)) != sum {
		return errors.New("sha256 mismatch: the written file does not match the source")
	}
	// Windows pins the name without FILE_SHARE_DELETE and renames the
	// handle itself. POSIX renames by name, so check the directory entry.
	var current os.FileInfo
	if runtime.GOOS == "windows" {
		current, err = x.f.Stat()
	} else {
		current, err = x.pin.lstat(x.tmp)
	}
	if err != nil || !sameVersion(part, current) {
		return errors.New("staged file changed during verification")
	}
	return nil
}

func xferCommit(owner *session, tid string, gen uint64, msg map[string]any) (map[string]any, error) {
	want, hasWant := msg["sha256"].(string)
	x := xferLock(owner, tid, gen)
	if x == nil {
		return nil, errors.New("transfer not found")
	}
	defer x.mu.Unlock()
	fail := func(err error) (map[string]any, error) {
		x.drop(true)
		return nil, bareErr(err)
	}
	if x.written != x.size {
		return fail(fmt.Errorf("size mismatch: wrote %d of %d", x.written, x.size))
	}
	sum := hex.EncodeToString(x.sum.Sum(nil))
	if hasWant && want != sum {
		return fail(errors.New("sha256 mismatch: the written file does not match the source"))
	}
	// writeFileAtomic's modes: the replaced file's, else 0644 (not the umask: Go can only read it racily).
	mode := os.FileMode(0644)
	if x.old != nil {
		mode = x.old.Mode().Perm()
	}
	if err := x.f.Chmod(mode); err != nil && runtime.GOOS != "windows" {
		return fail(err)
	}
	if err := x.f.Sync(); err != nil {
		return fail(err)
	}
	if err := x.verifyPart(gen, sum); err != nil {
		return fail(err)
	}
	// The target may have changed since open.
	if st, err := x.pin.lstat(x.base); err == nil && st.IsDir() {
		return fail(errors.New("is a directory"))
	} else if err == nil && !st.Mode().IsRegular() {
		return fail(errors.New("write target must be a regular file"))
	} else if err != nil && !os.IsNotExist(err) {
		return fail(err)
	}
	if gen != xferEpoch(owner) {
		return fail(errors.New("session ended"))
	}
	// Renamed through the still open handle: on Windows that handle is what
	// carries the rename, relative to the pinned folder.
	if err := x.pin.rename(x.f, x.base); err != nil {
		// Off Windows the rename goes through the os.Root pin: a path rename
		// would bypass it, so the commit fails instead.
		if runtime.GOOS != "windows" {
			return fail(err)
		}
		// writeFileAtomic's fallback: rename by path after re-checking the
		// temp file still sits in the pinned folder.
		log.Printf("fuse-agent: rename by folder handle failed (%v); renaming by path", err)
		if err := x.pin.inDir(x.f); err != nil {
			return fail(err)
		}
		x.f.Close()
		x.f = nil
		if gen != xferEpoch(owner) {
			return fail(errors.New("session ended"))
		}
		if err := os.Rename(filepath.Join(x.pin.dir, x.tmp), filepath.Join(x.pin.dir, x.base)); err != nil {
			return fail(err)
		}
	}
	x.drop(false)
	return map[string]any{"ok": true, "size": x.size, "sha256": sum}, nil
}

// Invalidate before returning, but never wait for an in-flight write, Sync
// or cleanup on the pump. Keep the ID and slot reserved until drop finishes:
// at most xferMax cleanup goroutines, even across repeated reconnects.
func xferSweep(now time.Time, all bool, owner *session) []chan struct{} {
	xferMu.Lock()
	defer xferMu.Unlock()
	if all {
		xferGen[owner]++
	}
	var pending []chan struct{}
	for _, x := range xfers {
		if all && x.owner != owner {
			continue
		}
		if x.cleanup == nil {
			if !all {
				if !x.mu.TryLock() {
					continue
				}
				if now.Sub(x.last) <= xferIdle {
					x.mu.Unlock()
					continue
				}
			}
			x.cleanup = make(chan struct{})
			go func() {
				if all {
					x.mu.Lock() // the idle sweep already took it
				}
				if !x.gone {
					x.drop(true)
				}
				x.mu.Unlock()
				close(x.cleanup)
			}()
		}
		if all {
			pending = append(pending, x.cleanup)
		}
	}
	return pending
}

// xferReap aborts idle transfers; it never waits on a busy one, nor on
// closing and removing part files.
func xferReap(now time.Time) { xferSweep(now, false, nil) }

func xferDisconnect(owner *session) { xferSweep(time.Time{}, true, owner) }

// Permanent shutdown also waits for cleanup from earlier connections.
func xferAbortAll(owner *session) {
	for _, done := range xferSweep(time.Time{}, true, owner) {
		<-done
	}
}

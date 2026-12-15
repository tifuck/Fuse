package main

import (
	"bytes"
	"encoding/base64"
	"io"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"
)

// streamWriter forwards output as it arrives (onOut/onErr) and/or keeps up
// to cap bytes. A UTF-8 sequence split across two pipe reads is held back
// until the next read: sent alone, each half became U+FFFD on the wire.
type streamWriter struct {
	on    func([]byte)
	buf   *bytes.Buffer
	n     int
	cap   int
	carry []byte
}

func (w *streamWriter) Write(p []byte) (int, error) {
	if w.on != nil && len(p) > 0 {
		data := append(w.carry, p...)
		tail := utf8Tail(data)
		w.carry = append([]byte(nil), data[len(data)-tail:]...)
		if len(data) > tail {
			w.on(data[:len(data)-tail])
		}
	}
	if w.buf != nil && w.n < w.cap {
		left := w.cap - w.n
		if len(p) > left {
			w.buf.Write(p[:left])
		} else {
			w.buf.Write(p)
		}
	}
	w.n += len(p)
	return len(p), nil
}

// trimOverflow removes a rune split at the buffer cap. Streaming has no
// capture cap; loss during delivery is tracked by the session.
func (w *streamWriter) trimOverflow() bool {
	if w.buf == nil || w.n <= w.cap {
		return false
	}
	w.buf.Truncate(w.buf.Len() - utf8Tail(w.buf.Bytes()))
	return true
}

// flush sends a held-back partial sequence once the stream has ended.
func (w *streamWriter) flush() {
	if w.on != nil && len(w.carry) > 0 {
		w.on(w.carry)
		w.carry = nil
	}
}

// execOutput collects one command's stdout and stderr (or streams them to
// onOut/onErr), for every system's runExec.
type execOutput struct {
	stdout, stderr bytes.Buffer
	out, err       *streamWriter
}

func newExecOutput(onOut, onErr func([]byte)) *execOutput {
	o := &execOutput{out: &streamWriter{on: onOut, cap: outCap}, err: &streamWriter{on: onErr, cap: outCap}}
	if onOut == nil {
		o.out.buf = &o.stdout
	}
	if onErr == nil {
		o.err.buf = &o.stderr
	}
	return o
}

// finish joins both copies once the shell has exited, then notes output a
// background process held open or the cap cut. True when output was cut.
// The copies are joined together: a background process holding both pipes
// costs one grace, not two.
func (o *execOutput) finish(outCopy, errCopy *pipeCopy, limit time.Time) bool {
	errCut := make(chan bool, 1)
	go func() { errCut <- errCopy.finish(250*time.Millisecond, limit) }()
	cut := outCopy.finish(250*time.Millisecond, limit)
	if <-errCut {
		cut = true
	}
	o.out.flush()
	o.err.flush()
	outCut, errCutAtCap := o.out.trimOverflow(), o.err.trimOverflow()
	if cut {
		o.stderr.WriteString("\n[fuse-agent: a background process kept the output open; output may be incomplete]\n")
	}
	return cut || outCut || errCutAtCap
}

// pipeCopy copies a child's output pipe to w on its own goroutine (not
// exec's: its WaitDelay cut a copy that was only waiting for room in our
// result queue, and the output's tail was lost).
type pipeCopy struct {
	r       io.Closer
	done    chan struct{}
	blocked atomic.Int64 // ns spent inside w.Write, finished calls
	writing atomic.Int64 // UnixNano the current w.Write began, 0 if none
}

func startCopy(r io.ReadCloser, w io.Writer) *pipeCopy {
	c := &pipeCopy{r: r, done: make(chan struct{})}
	go func() {
		defer close(c.done)
		buf := make([]byte, 32<<10)
		for {
			n, err := r.Read(buf)
			if n > 0 {
				began := time.Now().UnixNano()
				c.writing.Store(began)
				_, _ = w.Write(buf[:n])
				// Added before writing clears: a reader in between counts
				// this write twice (cuts later), never zero times.
				c.blocked.Add(time.Now().UnixNano() - began)
				c.writing.Store(0)
			}
			if err != nil {
				return
			}
		}
	}()
	return c
}

// blockedNS reads writing before blocked (the copy updates them in the
// other order), so a finished write is never missed.
func (c *pipeCopy) blockedNS(now int64) int64 {
	began := c.writing.Load()
	b := c.blocked.Load()
	if began != 0 {
		b += now - began
	}
	return b
}

// finish joins the copy once the process has exited. A background process
// (Start-Process, start /b) may hold the pipe open: it is cut after grace,
// not counting time the copy spends waiting in w.Write for queue room, or
// at limit. Returns true when it was cut, so output may be missing.
func (c *pipeCopy) finish(grace time.Duration, limit time.Time) bool {
	start := time.Now()
	startBlocked := c.blockedNS(start.UnixNano())
	tick := time.NewTicker(10 * time.Millisecond)
	defer tick.Stop()
	for {
		select {
		case <-c.done:
			return false
		case <-tick.C:
		}
		now := time.Now()
		own := now.Sub(start) - time.Duration(c.blockedNS(now.UnixNano())-startBlocked)
		if own >= grace || now.After(limit) {
			_ = c.r.Close()
			<-c.done
			return true
		}
	}
}

// utf8Tail is the length of an incomplete UTF-8 sequence ending b.
func utf8Tail(b []byte) int {
	for i := len(b) - 1; i >= 0 && i >= len(b)-3; i-- {
		if utf8.RuneStart(b[i]) {
			if utf8.FullRune(b[i:]) {
				return 0
			}
			return len(b) - i
		}
	}
	return 0
}

// warmShell keeps one shell started ahead of the next command: a cold start
// (PowerShell loading .NET) dominated every command's latency. Taking it
// starts the next in the background with spawn.
type warmShell[P interface {
	comparable
	alive() bool
	discard()
}] struct {
	spawn   func() (P, error)
	mu      sync.Mutex
	p       P
	filling bool
	waiter  chan P // a take waiting for the refill in flight, which hands it its shell (zero if it failed)
}

// take returns the warm shell. With none ready but one already starting, it
// waits for that one (always sooner than a new spawn) unless another take
// already does, until cancel or timeout; false when those ended the wait. A
// zero shell means the caller starts its own: none was ready or starting,
// or it failed or died.
func (w *warmShell[P]) take(cancel <-chan struct{}, timeout time.Duration) (P, bool) {
	var zero P
	w.mu.Lock()
	p := w.p
	w.p = zero
	var wait chan P
	if p == zero && w.filling && w.waiter == nil {
		wait = make(chan P, 1)
		w.waiter = wait
	}
	w.mu.Unlock()
	if wait != nil {
		t := time.NewTimer(timeout)
		defer t.Stop()
		select {
		case p = <-wait:
		case <-cancel:
			w.leave(wait)
			return zero, false
		case <-t.C:
			w.leave(wait)
			return zero, false
		}
	}
	w.fill()
	if p != zero && !p.alive() {
		p.discard()
		return zero, true
	}
	return p, true
}

// leave withdraws a wait that cancel or timeout ended. A shell the refill
// handed over meanwhile is kept warm.
func (w *warmShell[P]) leave(wait chan P) {
	var zero P
	q := zero
	w.mu.Lock()
	if w.waiter == wait {
		w.waiter = nil
	} else if q = <-wait; q != zero && w.p == zero {
		w.p, q = q, zero
	}
	w.mu.Unlock()
	if q != zero {
		q.discard()
	}
}

// fill starts the next warm shell unless one is already starting.
func (w *warmShell[P]) fill() {
	w.mu.Lock()
	start := !w.filling
	w.filling = true
	w.mu.Unlock()
	if !start {
		return
	}
	go func() {
		var zero P
		q, err := w.spawn()
		if err != nil {
			q = zero
		}
		w.mu.Lock()
		w.filling = false
		if w.waiter != nil {
			w.waiter <- q
			w.waiter, q = nil, zero
		} else if q != zero && w.p == zero {
			w.p, q = q, zero
		}
		w.mu.Unlock()
		if q != zero {
			q.discard()
		}
	}()
}

// psGuard ends every script: powershell -Command exits 0 or 1 by the last
// statement's $?, so a failing native command (exit 2, 101, ...) read as 1.
// A failed last statement now exits with its native code when it has one.
const psGuard = "\nif (-not $?) { if ($LASTEXITCODE -is [int] -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; exit 1 }\n"

// psBootstrap is the single stdin line a (possibly pre-started) PowerShell
// runs. One line, because -Command - reads stdin as interactive input and a
// multi-line statement there needs an extra blank line to run; the script
// itself is parsed whole by ScriptBlock::Create. cwd and script travel as
// base64: PowerShell treats the curly quotes as quote characters too, so
// escaping only ' would not be enough. Windows PowerShell's > and Out-File
// write UTF-16 by default, which read_file and grep cannot read back.
func psBootstrap(cwd, cmd string) string {
	b64 := func(s string) string {
		return "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + base64.StdEncoding.EncodeToString([]byte(s)) + "')))"
	}
	return "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; $OutputEncoding = [Console]::OutputEncoding; " +
		"$PSDefaultParameterValues['Out-File:Encoding'] = 'utf8'; " +
		"$ErrorActionPreference = 'Continue'; try { Set-Location -LiteralPath " + b64(cwd) + " -ErrorAction Stop; " +
		"[Environment]::CurrentDirectory = (Get-Location -PSProvider FileSystem -ErrorAction Stop).ProviderPath " +
		"} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 127 }; " +
		". ([ScriptBlock]::Create(" + b64(cmd+psGuard) + "))\n"
}

package main

import (
	"encoding/json"
	"fmt"
	"hash/fnv"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const (
	outCap  = 65536
	maxJobs = 128
)

type jobRes struct {
	V                    int    `json:"v"`
	T                    string `json:"t"`
	ID                   string `json:"id"`
	OK                   bool   `json:"ok"`
	Exit                 int    `json:"exit"`
	Out                  string `json:"out,omitempty"`
	Err                  string `json:"err,omitempty"`
	Error                string `json:"error,omitempty"`
	Timeout              bool   `json:"timeout,omitempty"`
	Truncated            bool   `json:"truncated"` // explicit false = complete output (no omitempty)
	TerminationConfirmed bool   `json:"termination_confirmed,omitempty"`
	Stream               string `json:"stream,omitempty"`
	Data                 string `json:"data,omitempty"`
	seq                  uint64 // queue identity, never sent
	nullExit             bool   // a terminal whose shell was never reaped: "exit":null
}

// wire is the frame to send for r.
func (r jobRes) wire() any {
	if r.nullExit {
		return map[string]any{"v": r.V, "t": r.T, "id": r.ID, "ok": r.OK, "exit": nil}
	}
	return r
}

type liveJob struct {
	id      string
	cancel  chan struct{}
	xferGen uint64
}

type jobHub struct {
	mu      sync.Mutex
	live    map[string]*liveJob
	workers sync.WaitGroup
	paused  bool // update admission: refuse intake while an exit-commit is held
}

func newJobHub() *jobHub {
	return &jobHub{live: make(map[string]*liveJob)}
}

// handle admits a job and runs it on its own goroutine (maxJobs live jobs):
// a fixed pool of 16 workers queued even a quick read behind long commands.
func (h *jobHub) handle(s *session, msg map[string]any) {
	id := fmt.Sprint(msg["id"])
	h.mu.Lock()
	if isStopped(s.stop) {
		h.mu.Unlock()
		return
	}
	if id == "" || id == "<nil>" || h.paused || len(h.live) >= maxJobs || h.live[id] != nil {
		// While update admission is held (paused) intake must be refused,
		// never queued: the holder is about to swap and exit, and a queued
		// job would be killed silently.
		h.mu.Unlock()
		// Intake runs on the socket reader: it cannot wait for reconnect or
		// queue space. No operation was accepted, so a failed reply is safe.
		s.sendRefusal(id, "agent is busy or job id is invalid")
		return
	}
	h.live[id] = &liveJob{id: id, cancel: make(chan struct{}), xferGen: xferEpoch(s)}
	h.workers.Go(func() { h.run(s, msg) })
	h.mu.Unlock()
}

// cancelAll cancels every live job on stop or account removal.
func (h *jobHub) cancelAll() {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, j := range h.live {
		select {
		case <-j.cancel:
		default:
			close(j.cancel)
		}
	}
}

func (h *jobHub) cancel(id string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	j := h.live[id]
	if j == nil {
		return
	}
	select {
	case <-j.cancel:
	default:
		close(j.cancel)
	}
}

// jobCancel is the job's cancel channel, or nil for an untracked job.
func jobCancel(job *liveJob) <-chan struct{} {
	if job == nil {
		return nil
	}
	return job.cancel
}

func (h *jobHub) liveOf(id string) *liveJob {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.live[id]
}

func (h *jobHub) clear(id string) {
	h.mu.Lock()
	delete(h.live, id)
	h.mu.Unlock()
}

func jsonStr(m map[string]any, k, fallback string) string {
	v, ok := m[k]
	if !ok || v == nil {
		return fallback
	}
	switch t := v.(type) {
	case string:
		if t == "" {
			return fallback
		}
		return t
	default:
		s := fmt.Sprint(t)
		if s == "" || s == "<nil>" {
			return fallback
		}
		return s
	}
}

func jsonInt(m map[string]any, k string, fallback int) int {
	v, ok := m[k]
	if !ok || v == nil {
		return fallback
	}
	switch t := v.(type) {
	case float64:
		return int(t)
	case int:
		return t
	case string:
		n, err := strconv.Atoi(t)
		if err != nil {
			return fallback
		}
		return n
	default:
		return fallback
	}
}

func binaryInt(m map[string]any, key string, fallback, low, high int64) (int64, bool) {
	v, exists := m[key]
	if !exists {
		return fallback, true
	}
	switch n := v.(type) {
	case int:
		return int64(n), int64(n) >= low && int64(n) <= high
	case float64:
		if n >= float64(low) && n <= float64(high) && n == float64(int64(n)) {
			return int64(n), true
		}
	}
	return 0, false
}

func jsonFlag(m map[string]any, k string) bool {
	b, _ := m[k].(bool)
	return b
}

func jsonBool(m map[string]any) bool {
	v, ok := m["replace_all"]
	if !ok {
		return false
	}
	b, _ := v.(bool)
	return b
}

func clipOut(s string) string {
	if len(s) > outCap {
		end := outCap
		for end > 0 && !utf8.RuneStart(s[end]) {
			end--
		}
		return s[:end]
	}
	return s
}

func (s *session) sendRes(id string, ok bool, exit int, out, err, errorText string) {
	// Non-exec ops (and exec failures that never started a process) leave no
	// remote process tree behind.
	s.sendResFull(id, ok, exit, out, err, errorText, false, true)
}

func (s *session) sendResFull(id string, ok bool, exit int, out, err, errorText string, timedOut bool, confirmed bool) {
	res := jobRes{V: 1, T: "res", ID: id, OK: ok, Exit: exit, Out: clipOut(out), Err: clipOut(err), Timeout: timedOut}
	// confirmed says the remote process tree is known dead. A kill without a
	// job object only reaches the shell, so its descendants may survive.
	res.TerminationConfirmed = confirmed
	res.Truncated = len(out) > outCap || len(err) > outCap
	if errorText != "" {
		res.Error = errorText
	}
	s.sendResult(res)
}

// mutationMu holds write and replace per target file: edits to one file run
// one at a time (a replace must never compute from a stale read), edits to
// different files in parallel. Stripes keep memory fixed; two files sharing
// one only wait for each other.
var mutationMu [64]sync.Mutex

// mutationLock is the stripe of path's target as writeFileAtomicLimit sees
// it: its parent folder with links resolved, plus the name, case-folded
// where the filesystem usually ignores case. A parent that does not exist
// yet (a write that creates it) stays as spelled.
func mutationLock(path string) *sync.Mutex {
	key := expandHome(path)
	if abs, err := filepath.Abs(key); err == nil {
		key = abs
	}
	if dir, err := filepath.EvalSymlinks(filepath.Dir(key)); err == nil {
		key = filepath.Join(dir, filepath.Base(key))
	}
	if runtime.GOOS == "windows" || runtime.GOOS == "darwin" {
		key = strings.ToLower(key)
	}
	h := fnv.New32a()
	h.Write([]byte(key))
	return &mutationMu[h.Sum32()%uint32(len(mutationMu))]
}

func (h *jobHub) run(s *session, msg map[string]any) {
	id := jsonStr(msg, "id", "")
	op := jsonStr(msg, "op", "")
	if op == "write" || op == "replace" {
		mu := mutationLock(jsonStr(msg, "path", ""))
		mu.Lock()
		defer mu.Unlock()
	}
	job := h.liveOf(id)
	defer h.clear(id)
	if job != nil {
		select {
		case <-job.cancel:
			s.sendRes(id, false, 1, "", "", "cancelled")
			return
		default:
		}
	}
	if op == "cancel" {
		return
	}
	guard, _ := msg["expected_sha256"].(string)
	if _, guarded := msg["expected_sha256"]; guarded && len(guard) != 64 {
		s.sendRes(id, false, 1, "", "", "invalid edit digest")
		return
	}
	switch op {
	case "exec", "exec_stream":
		stream := op == "exec_stream"
		cwd := jsonStr(msg, "cwd", "~")
		cmd := jsonStr(msg, "cmd", "")
		timeout := jsonInt(msg, "timeout_ms", 30000)
		if job != nil {
			select {
			case <-job.cancel:
				s.sendRes(id, false, 1, "", "", "cancelled")
				return
			default:
			}
		}
		var cancel <-chan struct{}
		if job != nil {
			cancel = job.cancel
		}
		var onOut, onErr func([]byte)
		if stream {
			// Held output gives up 10 s past the job deadline (as the C
			// connector's post-reap drain) or on cancel.
			until := time.Now().Add(time.Duration(timeout)*time.Millisecond + 10*time.Second)
			onOut = func(p []byte) { s.sendChunk(id, "out", string(p), cancel, until) }
			onErr = func(p []byte) { s.sendChunk(id, "err", string(p), cancel, until) }
		}
		// "env": {"NAME": "value"} is set for this one command only.
		var env []string
		if raw, ok := msg["env"].(map[string]any); ok {
			for k, v := range raw {
				val, isStr := v.(string)
				if !isStr || k == "" || strings.ContainsAny(k, "=\x00") || strings.Contains(val, "\x00") || len(raw) > 16 {
					s.sendRes(id, false, 1, "", "", "invalid env")
					return
				}
				env = append(env, k+"="+val)
			}
		}
		out, errb, code, runErr, timedOut, confirmed, cut := runExec(expandHome(cwd), cmd, timeout, cancel, nil, onOut, onErr, env)
		if runErr != nil {
			s.sendRes(id, false, 1, "", "", "exec failed")
			return
		}
		if cut {
			s.markOutputLost(id)
		}
		errText := ""
		if timedOut {
			errText = "timed out"
		} else if code != 0 {
			src := strings.TrimSpace(errb)
			if src == "" {
				src = strings.TrimSpace(out)
			}
			if i := strings.IndexByte(src, '\n'); i >= 0 {
				src = src[:i]
			}
			if len(src) > 240 {
				src = src[:240]
			}
			if src != "" {
				errText = src
			} else {
				errText = fmt.Sprintf("exit %d", code)
			}
		}
		s.sendResFull(id, code == 0, code, out, errb, errText, timedOut, confirmed)
	case "pty_open":
		// Holds this job until the shell exits, so self-update waits.
		s.ptyOpen(id, msg, jobCancel(job))
	case "http":
		s.httpOp(id, msg, jobCancel(job))
	case "read_binary":
		offset, offsetOK := binaryInt(msg, "offset", 0, 0, binaryFileMax)
		limit, limitOK := binaryInt(msg, "limit", binaryChunkMax, 1, binaryChunkMax)
		if !offsetOK || !limitOK {
			s.sendRes(id, false, 1, "", "", "invalid binary offset or limit")
			return
		}
		result, err := readBinary(jsonStr(msg, "path", ""), offset, int(limit))
		if err != nil {
			s.sendRes(id, false, 1, "", err.Error(), "read_binary failed")
			return
		}
		out, err := json.Marshal(result)
		if err != nil {
			s.sendRes(id, false, 1, "", err.Error(), "read_binary failed")
			return
		}
		// Not clipOut: a chunk's JSON may exceed outCap, and clipped JSON is useless.
		s.sendResult(jobRes{V: 1, T: "res", ID: id, OK: true, Out: string(out), TerminationConfirmed: true})
	case "write_binary":
		// Not under mutationMu: each transfer has its own lock.
		gen := xferEpoch(s)
		if job != nil {
			gen = job.xferGen
		}
		result, err := writeBinary(s, gen, msg)
		if err != nil {
			s.sendRes(id, false, 1, "", err.Error(), err.Error())
			return
		}
		out, err := json.Marshal(result)
		if err != nil {
			s.sendRes(id, false, 1, "", err.Error(), err.Error())
			return
		}
		s.sendResult(jobRes{V: 1, T: "res", ID: id, OK: true, Out: string(out), TerminationConfirmed: true})
	case "read":
		path := jsonStr(msg, "path", "")
		offset, limit := jsonInt(msg, "offset", 1), jsonInt(msg, "limit", 200)
		var out string
		var err error
		if jsonFlag(msg, "page") {
			cursor, valid := binaryInt(msg, "cursor", 0, 1, textScanMax)
			identity, _ := msg["identity"].(string)
			_, hasID := msg["identity"]
			if !valid || (cursor == 0 && hasID) || (cursor != 0 && identity == "") {
				s.sendRes(id, false, 1, "", "", "invalid read cursor or identity")
				return
			}
			out, err = readFilePage(path, offset, limit, cursor, identity)
		} else {
			out, err = readFileSlice(path, offset, limit)
		}
		if err != nil {
			s.sendRes(id, false, 1, "", "", err.Error())
			return
		}
		// As with read_binary, never clip encoded JSON at outCap.
		s.sendResult(jobRes{V: 1, T: "res", ID: id, OK: true, Out: out, TerminationConfirmed: true})
	case "write":
		path := jsonStr(msg, "path", "")
		var before os.FileInfo
		if guard != "" {
			var err error
			_, before, err = readEditBase(expandHome(path), guard)
			if err != nil {
				s.sendRes(id, false, 1, "", "", "file changed during edit; read it again")
				return
			}
		}
		var receipt writeReceipt
		if err := writeFileAtomicInfo(path, jsonStr(msg, "content", ""), writeFileMax, before, &receipt); err != nil {
			if guard != "" {
				s.sendRes(id, false, 1, "", "", err.Error())
				return
			}
			s.sendRes(id, false, 1, "", err.Error(), "write failed")
			return
		}
		out := "wrote"
		if jsonFlag(msg, "receipt") {
			js, _ := json.Marshal(receipt)
			out = string(js)
		}
		s.sendRes(id, true, 0, out, "", "")
	case "list":
		out, err := listTree(jsonStr(msg, "path", "."), jsonInt(msg, "depth", 1))
		if err != nil {
			s.sendRes(id, false, 1, "", err.Error(), "list failed")
			return
		}
		s.sendRes(id, true, 0, out, "", "")
	case "browse":
		js, err := browseDir(jsonStr(msg, "path", "~"))
		if err != nil {
			s.sendRes(id, false, 1, "", err.Error(), "browse failed")
			return
		}
		s.sendResult(jobRes{V: 1, T: "res", ID: id, OK: true, Out: js, TerminationConfirmed: true})
	case "grep":
		limit := searchBudget(jsonInt(msg, "timeout_s", 0), jobCancel(job))
		limit.noIgnore = jsonFlag(msg, "no_ignore")
		path := jsonStr(msg, "path", ".")
		pattern := jsonStr(msg, "pattern", "")
		out, partial, err := grepDirSearch(path, pattern, jsonStr(msg, "include", ""), jsonInt(msg, "max_matches", 200), grepOpts{
			ignoreCase: jsonFlag(msg, "ignore_case"),
			context:    jsonInt(msg, "context", 0),
			mode:       jsonStr(msg, "mode", "content"),
			limit:      limit,
		})
		if err != nil {
			msg := err.Error()
			if msg == "" {
				msg = "grep failed"
			}
			s.sendRes(id, false, 1, "", "", msg)
			return
		}
		// timeout: partial results, the walk stopped at its budget.
		s.sendResFull(id, true, 0, out, "", "", partial, true)
	case "glob":
		limit := searchBudget(jsonInt(msg, "timeout_s", 12), jobCancel(job))
		limit.noIgnore = jsonFlag(msg, "no_ignore")
		out, partial, err := globDirSearch(jsonStr(msg, "path", "."), jsonStr(msg, "pattern", ""), jsonStr(msg, "sort", "path"), limit)
		if err != nil {
			msg := err.Error()
			if msg == "" {
				msg = "glob failed"
			}
			s.sendRes(id, false, 1, "", msg, "glob failed")
			return
		}
		s.sendResFull(id, true, 0, out, "", "", partial, true)
	case "replace":
		var edits []fileEdit
		if raw, ok := msg["edits"].([]any); ok {
			edits = make([]fileEdit, 0, len(raw))
			for _, item := range raw {
				m, _ := item.(map[string]any)
				if m == nil {
					m = map[string]any{}
				}
				edits = append(edits, fileEdit{jsonStr(m, "old_string", ""), jsonStr(m, "new_string", ""), jsonBool(m)})
			}
		} else {
			edits = []fileEdit{{jsonStr(msg, "old", ""), jsonStr(msg, "new", ""), jsonBool(msg)}}
		}
		msgOut, err := replaceEditsResult(jsonStr(msg, "path", ""), edits, jsonFlag(msg, "receipt"), guard)
		if err != nil {
			s.sendRes(id, false, 1, "", "", err.Error())
			return
		}
		s.sendResult(jobRes{V: 1, T: "res", ID: id, OK: true, Out: msgOut, TerminationConfirmed: true})
	default:
		// op=kill is intentionally gone: it read its target from "id", which is
		// the job's own id - it could only ever cancel itself. Cancellation
		// arrives as the "cancel" frame in session.go (jobs.c mirrors this).
		s.sendRes(id, false, 1, "", "", "unknown op")
	}
}

// Filesystem tools, write side: atomic writes and exact in-place edits.
package main

import (
	"crypto/sha256"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"unicode/utf8"
)

// Whole-file edit ceiling for replace. Only old/new travel over the socket
// (never the file), so this is a RAM guard, not a transport limit. Keep in
// sync with _REPLACE_FILE_MAX in app/workspace.py and EDIT_FILE_MAX in
// agent/src/agent.h.
const editFileMax = 64 << 20

// write op content ceiling (the server pre-checks 400000; transport-bounded).
const writeFileMax = 400000

func sameVersion(expected, current os.FileInfo) bool {
	return current != nil && current.Mode().IsRegular() && expected.Size() == current.Size() &&
		expected.ModTime().Equal(current.ModTime()) && os.SameFile(expected, current)
}

func checkEditVersion(path string, expected os.FileInfo) error {
	if expected != nil {
		if current, err := os.Lstat(path); err != nil || !sameVersion(expected, current) {
			return fmt.Errorf("file changed during edit; read it again")
		}
	}
	return nil
}

type writeReceipt struct {
	Existed bool  `json:"existed"`
	OldSize int64 `json:"old_size"`
}

func writeFileAtomicLimit(path, content string, max int, expected os.FileInfo) error {
	return writeFileAtomicInfo(path, content, max, expected, nil)
}

func writeFileAtomicInfo(path, content string, max int, expected os.FileInfo, receipt *writeReceipt) error {
	if len(content) > max || !utf8.ValidString(content) || strings.ContainsRune(content, 0) {
		return fmt.Errorf("content must be UTF-8 text without NUL, maximum %d bytes", max)
	}
	path = expandHome(path)
	// os.CreateTemp creates 0600: keep an existing file's mode, and give a
	// new file the conventional 0644 instead.
	mode := os.FileMode(0644)
	var original os.FileInfo
	if st, err := os.Lstat(path); err == nil {
		if !st.Mode().IsRegular() {
			return fmt.Errorf("write target must be a regular file")
		}
		mode = st.Mode().Perm()
		original = st
		if receipt != nil {
			*receipt = writeReceipt{Existed: true, OldSize: st.Size()}
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	dir := filepath.Dir(path)
	if expected != nil && !sameVersion(expected, original) {
		return fmt.Errorf("file changed during edit; read it again")
	}
	if expected == nil {
		if err := os.MkdirAll(dir, 0755); err != nil {
			return err
		}
	}
	pin, err := pinDir(dir)
	if err != nil {
		return err
	}
	defer pin.release()
	tmp, err := pin.createTemp()
	if err != nil && !os.IsPermission(err) {
		// shortcut: the by-handle create has not run on every Windows
		// build; fall back to a path create, still checked by inDir below.
		log.Printf("fuse-agent: create by folder handle failed (%v); creating by path", err)
		tmp, err = os.CreateTemp(dir, ".fuse-*.tmp")
	}
	if err != nil {
		// Directory not writable but the file is: rewrite the file itself.
		if original != nil && os.IsPermission(err) {
			return writeInPlace(path, content, max, expected)
		}
		return err
	}
	tmpName := tmp.Name()
	if err := pin.inDir(tmp); err != nil {
		tmp.Close()
		os.Remove(tmpName)
		return err
	}
	if err := tmp.Chmod(mode); err != nil && runtime.GOOS != "windows" {
		tmp.Close()
		os.Remove(tmpName)
		return err
	}
	if original != nil {
		// Before any content lands: the temp file starts with the
		// directory's inherited ACL, not the original file's.
		if err := preserveFileSecurity(path, tmp, original); err != nil {
			tmp.Close()
			os.Remove(tmpName)
			// Cannot carry the original's access over: rewrite the file
			// itself, which keeps its security descriptor.
			return writeInPlace(path, content, max, expected)
		}
	}
	if _, err := tmp.WriteString(content); err != nil {
		tmp.Close()
		os.Remove(tmpName)
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		os.Remove(tmpName)
		return err
	}
	if err := checkEditVersion(path, expected); err != nil {
		tmp.Close()
		os.Remove(tmpName)
		return err
	}
	// Renamed through the still open handle: on Windows that handle is
	// what carries the rename, relative to the pinned folder.
	if err := pin.rename(tmp, filepath.Base(path)); err != nil {
		// Same fallback as the create: rename by path after re-checking
		// the temp file still sits in the pinned folder.
		log.Printf("fuse-agent: rename by folder handle failed (%v); renaming by path", err)
		if err := pin.inDir(tmp); err != nil {
			tmp.Close()
			os.Remove(tmpName)
			return err
		}
		tmp.Close()
		if err := checkEditVersion(path, expected); err != nil {
			os.Remove(tmpName)
			return err
		}
		if err := os.Rename(tmpName, path); err != nil {
			os.Remove(tmpName)
			return err
		}
		return nil
	}
	return tmp.Close()
}

// inPlaceFile is the write handle writeInPlace needs; the var is a seam so
// tests can force a mid-write failure and pin the restore path.
type inPlaceFile interface {
	io.WriterAt
	WriteString(string) (int, error)
	Truncate(int64) error
	Sync() error
	Close() error
}

var openInPlaceFile = func(path string) (inPlaceFile, error) {
	return os.OpenFile(path, os.O_WRONLY, 0)
}

// writeInPlace rewrites an existing regular file without replacing it (same
// file identity, attributes and ACLs). Not atomic; only a fallback. The file
// is never truncated before the new bytes land, and a failed write puts the
// old body back (when it fit the caller's ceiling), so a partial write cannot
// destroy the original.
func writeInPlace(path, content string, max int, expected os.FileInfo) error {
	var orig []byte
	restorable := false
	if rf, err := os.Open(path); err == nil {
		var rerr error
		orig, rerr = io.ReadAll(io.LimitReader(rf, int64(max)+1))
		rf.Close()
		// A short read is not the original: "restoring" it on a failed
		// write would truncate the file to that length.
		restorable = rerr == nil && len(orig) <= max
	}
	f, err := openInPlaceFile(path)
	if err != nil {
		return err
	}
	// Any failure after the first write may leave new bytes in the file: put
	// the old body back, and say so when that is not possible.
	fail := func(err error) error {
		restored := restorable
		if restorable {
			if _, werr := f.WriteAt(orig, 0); werr != nil {
				restored = false
			} else if f.Truncate(int64(len(orig))) != nil || f.Sync() != nil {
				restored = false
			}
		}
		f.Close()
		if !restored {
			return fmt.Errorf("%w; the file may now be partially written, read it before retrying", err)
		}
		return err
	}
	if err := checkEditVersion(path, expected); err != nil {
		f.Close()
		return err
	}
	if _, err := f.WriteString(content); err != nil {
		return fail(err)
	}
	if err := f.Truncate(int64(len(content))); err != nil {
		return fail(err)
	}
	if err := f.Sync(); err != nil {
		return fail(err)
	}
	return f.Close()
}

func writeFileAtomic(path, content string) error {
	return writeFileAtomicLimit(path, content, writeFileMax, nil)
}

// fileEdit is one exact replacement; replaceEdits applies a list in order to
// the same text and publishes once — all or nothing.
type fileEdit struct {
	Old string
	New string
	All bool
}

func replaceFile(path, old, newv string, all bool) (string, error) {
	return replaceEdits(path, []fileEdit{{old, newv, all}})
}

// eolMatch is the length of old matched at text[i:], each '\n' in old
// taking LF or CRLF; 0 if none.
func eolMatch(text string, i int, old string) int {
	s := i
	for j := 0; j < len(old); j++ {
		if old[j] == '\n' && strings.HasPrefix(text[s:], "\r\n") {
			s += 2
		} else if s < len(text) && text[s] == old[j] {
			s++
		} else {
			return 0
		}
	}
	return s - i
}

// matchCRLF: whether a match ends its lines with CRLF — its own ending when
// it spans lines, else that of the line it sits on (CRLF on a final line).
func matchCRLF(text string, at, n int) bool {
	if hit := text[at : at+n]; strings.ContainsRune(hit, '\n') {
		return strings.Contains(hit, "\r\n")
	}
	nl := strings.IndexByte(text[at+n:], '\n')
	return nl < 0 || text[at+n+nl-1] == '\r'
}

// applyEditEOL is applyEdit for LF-only strings against a text with CRLF (or
// mixed) endings: each newline in old matches either ending, and new takes
// the matched region's.
func applyEditEOL(text string, e fileEdit) (string, int, error) {
	k := strings.IndexByte(e.Old, '\n')
	if k < 0 {
		k = len(e.Old)
	}
	// next is the first match at or after i (position, length), or -1.
	next := func(i int) (int, int) {
		for i < len(text) {
			var j int
			if k > 0 {
				j = strings.Index(text[i:], e.Old[:k])
			} else {
				j = strings.IndexAny(text[i:], "\r\n")
			}
			if j < 0 {
				break
			}
			at := i + j
			// A CRLF's LF belongs to the match starting at its CR.
			if k == 0 && at > 0 && text[at] == '\n' && text[at-1] == '\r' {
				i = at + 1
				continue
			}
			if n := eolMatch(text, at, e.Old); n > 0 {
				return at, n
			}
			i += j + 1
		}
		return -1, 0
	}
	type hit struct{ at, n int }
	var hits []hit
	for at, n := next(0); at >= 0; at, n = next(at + n) {
		hits = append(hits, hit{at, n})
	}
	count := len(hits)
	// Overlapping occurrences (`aa` in `aaa`) are ambiguous too.
	if count == 1 && !e.All {
		if at, _ := next(hits[0].at + 1); at >= 0 {
			count = 2
		}
	}
	if count == 0 {
		return "", 0, fmt.Errorf("old_string not found")
	}
	if count > 1 && !e.All {
		return "", 0, fmt.Errorf("old_string is not unique (%d occurrences)", count)
	}
	if !e.All {
		hits = hits[:1]
	}
	crlfNew := strings.ReplaceAll(e.New, "\n", "\r\n")
	size := len(text)
	for _, h := range hits {
		if matchCRLF(text, h.at, h.n) {
			size += len(crlfNew) - h.n
		} else {
			size += len(e.New) - h.n
		}
	}
	if size > editFileMax {
		return "", 0, fmt.Errorf("replacement too large (maximum %d bytes); apply the change with run_terminal_command", editFileMax)
	}
	var b strings.Builder
	b.Grow(size)
	prev := 0
	for _, h := range hits {
		b.WriteString(text[prev:h.at])
		if matchCRLF(text, h.at, h.n) {
			b.WriteString(crlfNew)
		} else {
			b.WriteString(e.New)
		}
		prev = h.at + h.n
	}
	b.WriteString(text[prev:])
	return b.String(), len(hits), nil
}

// applyEdit replaces old with newv in text. LF-only strings against a text
// with CRLF line endings go through applyEditEOL (read_file hides carriage
// returns) — deterministic line-ending repair, never a fuzzy match.
func applyEdit(text string, e fileEdit) (string, int, error) {
	if e.Old == "" {
		return "", 0, fmt.Errorf("old_string required")
	}
	if e.Old == e.New {
		return "", 0, fmt.Errorf("old_string and new_string are identical")
	}
	if strings.Contains(text, "\r\n") && !strings.ContainsRune(e.Old, '\r') && !strings.ContainsRune(e.New, '\r') {
		return applyEditEOL(text, e)
	}
	oldUse, newUse := e.Old, e.New
	count := strings.Count(text, oldUse)
	if count == 1 && !e.All && strings.Contains(text[strings.Index(text, oldUse)+1:], oldUse) {
		count = 2 // overlapping occurrences (`aa` in `aaa`) are ambiguous too
	}
	if count == 0 {
		return "", 0, fmt.Errorf("old_string not found")
	}
	if count > 1 && !e.All {
		return "", 0, fmt.Errorf("old_string is not unique (%d occurrences)", count)
	}
	// Size the result before building it: ReplaceAll allocates the whole
	// output first, so a short old/long new pair could ask for gigabytes.
	replaced := 1
	if e.All {
		replaced = count
	}
	if growth := len(newUse) - len(oldUse); growth > 0 && replaced > (editFileMax-len(text))/growth {
		return "", 0, fmt.Errorf("replacement too large (maximum %d bytes); apply the change with run_terminal_command", editFileMax)
	}
	if e.All {
		return strings.ReplaceAll(text, oldUse, newUse), count, nil
	}
	return strings.Replace(text, oldUse, newUse, 1), 1, nil
}

func readEditBase(path, guard string) (string, os.FileInfo, error) {
	before, err := os.Lstat(path)
	if err != nil {
		return "", nil, err
	}
	if !before.Mode().IsRegular() {
		return "", nil, fmt.Errorf("edit target must be a regular file")
	}
	f, err := os.Open(path)
	if err != nil {
		return "", nil, err
	}
	// File.Stat captures the file ID from this handle, not a later lookup
	// of a Windows path that may already name a replacement.
	opened, err := f.Stat()
	if err != nil || !sameVersion(before, opened) {
		f.Close()
		return "", nil, fmt.Errorf("file changed during edit; read it again")
	}
	data, err := io.ReadAll(io.LimitReader(f, editFileMax+1))
	// Close before publishing: Go opens files on Windows without
	// FILE_SHARE_DELETE, so renaming the new content over a file this
	// process still holds open fails with "Access denied".
	f.Close()
	if err != nil {
		return "", nil, err
	}
	if len(data) > editFileMax {
		return "", nil, fmt.Errorf("file too large to edit (maximum %d bytes); apply the change with run_terminal_command", editFileMax)
	}
	if guard != "" && fmt.Sprintf("%x", sha256.Sum256(data)) != guard {
		return "", nil, fmt.Errorf("file changed during edit; read it again")
	}
	text := string(data)
	if !utf8.ValidString(text) || strings.ContainsRune(text, 0) {
		return "", nil, fmt.Errorf("file is not UTF-8 text")
	}
	return text, opened, nil
}

func replaceEdits(path string, edits []fileEdit) (string, error) {
	return replaceEditsResult(path, edits, false, "")
}

func replaceEditsResult(path string, edits []fileEdit, receipt bool, guard string) (string, error) {
	if len(edits) < 1 || len(edits) > 100 {
		return "", fmt.Errorf("edits must contain 1 to 100 items")
	}
	path = expandHome(path)
	text, opened, err := readEditBase(path, guard)
	if err != nil {
		return "", err
	}
	total := 0
	for i, e := range edits {
		next, count, err := applyEdit(text, e)
		if err != nil {
			if len(edits) > 1 {
				return "", fmt.Errorf("edit %d of %d: %v; no edits were applied", i+1, len(edits), err)
			}
			return "", err
		}
		if len(next) > editFileMax {
			return "", fmt.Errorf("replacement too large (maximum %d bytes); apply the change with run_terminal_command", editFileMax)
		}
		text = next
		total += count
	}
	if err := writeFileAtomicLimit(path, text, editFileMax, opened); err != nil {
		return "", err
	}
	if receipt {
		js, err := wireJSON(map[string]any{"count": total, "sample": textPrefix(text, 2000, true)})
		return string(js), err
	}
	return fmt.Sprintf("%d replacement(s)", total), nil
}

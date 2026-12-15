package main

import (
	"bufio"
	"encoding/base64"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"unicode/utf8"
)

var searchSkipDirs = map[string]struct{}{
	"node_modules": {}, ".git": {}, ".hg": {}, ".svn": {},
	"venv": {}, ".venv": {}, "env": {}, ".tox": {},
	"dist": {}, "build": {}, "out": {}, "target": {},
	"__pycache__": {}, ".mypy_cache": {}, ".pytest_cache": {}, ".ruff_cache": {},
	"vendor": {}, ".next": {}, "coverage": {},
	".gradle": {}, ".idea": {}, ".cache": {},
}

func skipSearchDir(root, p string, d os.DirEntry) bool {
	if !d.IsDir() {
		return false
	}
	if _, ok := searchSkipDirs[d.Name()]; !ok {
		return false
	}
	return filepath.Clean(p) != filepath.Clean(root)
}

func userHome() string {
	if h := os.Getenv("USERPROFILE"); h != "" {
		return h
	}
	if h, err := os.UserHomeDir(); err == nil && h != "" {
		return h
	}
	if h := os.Getenv("HOME"); h != "" {
		return h
	}
	return "."
}

func expandHome(p string) string {
	if p == "" || p == "~" || p == "$HOME" {
		return userHome()
	}
	home := userHome()
	switch {
	case strings.HasPrefix(p, `~\`) || strings.HasPrefix(p, "~/"):
		return filepath.Join(home, p[2:])
	case strings.HasPrefix(p, "$HOME/") || strings.HasPrefix(p, `$HOME\`):
		return filepath.Join(home, p[6:])
	case strings.EqualFold(p, "%USERPROFILE%"):
		return home
	case len(p) > 13 && strings.EqualFold(p[:13], "%USERPROFILE%"):
		rest := p[13:]
		rest = strings.TrimPrefix(rest, `\`)
		rest = strings.TrimPrefix(rest, `/`)
		if rest == "" {
			return home
		}
		return filepath.Join(home, rest)
	default:
		return p
	}
}

func parentOf(p string) string {
	clean := filepath.Clean(p)
	vol := filepath.VolumeName(clean)
	rest := strings.TrimPrefix(clean, vol)
	rest = strings.Trim(rest, `\/`)
	if rest == "" {
		return ""
	}
	dir := filepath.Dir(clean)
	if dir == clean {
		return ""
	}
	return dir
}

// 2 GiB: copy_file reads whole files; image reads keep the server's own
// 20 MiB limit. Keep in sync with BINARY_FILE_MAX in agent/src/files.h.
const binaryFileMax = 2 << 30

// 180 KiB: base64 plus the envelope stays under the hub's RESULT_CHARS clip.
// Keep in sync with BINARY_CHUNK_MAX in agent/src/files.h.
const binaryChunkMax = 184320

// readBinary returns an internal, byte-oriented result; text reads stay separate.
func readBinary(path string, offset int64, limit int) (map[string]any, error) {
	if offset < 0 || offset > binaryFileMax || limit < 1 || limit > binaryChunkMax {
		return nil, fmt.Errorf("invalid binary offset or limit")
	}
	path = expandHome(path)
	before, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if before.IsDir() {
		return nil, fmt.Errorf("binary source is a directory")
	}
	if !before.Mode().IsRegular() {
		return nil, fmt.Errorf("binary source must be a regular file")
	}
	if before.Size() > binaryFileMax {
		return nil, fmt.Errorf("binary source is too large (maximum 2 GiB)")
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	opened, err := f.Stat()
	if err != nil || !os.SameFile(before, opened) || !opened.Mode().IsRegular() ||
		before.Size() != opened.Size() || !before.ModTime().Equal(opened.ModTime()) {
		return nil, fmt.Errorf("binary source changed before read")
	}
	// Only the requested range: hashing the whole file per chunk made an
	// image read quadratic. The server only compares identity between chunks.
	// Include the open file's stable ID and change time: a replacement or
	// rewrite can preserve both the size and the modification time.
	id, err := binaryFileID(f)
	if err != nil {
		return nil, err
	}
	size := opened.Size()
	data := make([]byte, limit)
	n, readErr := f.ReadAt(data, offset)
	if readErr != nil && readErr != io.EOF {
		return nil, readErr
	}
	data = data[:n]
	endID, idErr := binaryFileID(f)
	after, err := f.Stat()
	current, pathErr := os.Stat(path)
	if idErr != nil || id != endID || err != nil || pathErr != nil || !os.SameFile(opened, current) || after.Size() != size ||
		!opened.ModTime().Equal(after.ModTime()) || (offset+int64(n) < size && n < limit) {
		return nil, fmt.Errorf("binary source changed during read")
	}
	return map[string]any{"ok": true, "data": base64.StdEncoding.EncodeToString(data), "size": size,
		"identity": fmt.Sprintf("stat:%s:%d:%d", id, size, opened.ModTime().UnixNano()), "eof": offset+int64(n) >= size}, nil
}

func readFileSlice(path string, offset, limit int) (string, error) {
	path = expandHome(path)
	if offset < 1 {
		offset = 1
	}
	if limit < 1 {
		limit = 2000
	}
	if limit > 2000 {
		limit = 2000
	}
	// Devices (CON) and pipes would block a job on read.
	if st, err := os.Stat(path); err != nil {
		return "", err
	} else if !st.Mode().IsRegular() {
		return "", fmt.Errorf("read target must be a regular file")
	}
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	r := bufio.NewReaderSize(f, 8192)
	var out strings.Builder
	line, scanned := 1, 0
	for line < offset+limit {
		part, readErr := r.ReadSlice('\n')
		scanned += len(part)
		if scanned > 64<<20 {
			return "", fmt.Errorf("read scan exceeds 64 MiB; use grep")
		}
		if line >= offset {
			if out.Len()+len(part) > 65536 {
				return "", fmt.Errorf("read output exceeds 65536 bytes; use a smaller limit or grep")
			}
			out.Write(part)
		}
		if len(part) > 0 && part[len(part)-1] == '\n' {
			line++
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil && readErr != bufio.ErrBufferFull {
			return "", readErr
		}
	}
	text := out.String()
	if !utf8.ValidString(text) || strings.ContainsRune(text, 0) {
		return "", fmt.Errorf("file is not UTF-8 text")
	}
	return text, nil
}

const listScanMax = 1500

func listDir(path string) (string, error) {
	return listTree(path, 1)
}

// listTree lists path to depth levels (1 = the directory itself). Paths are
// relative with '/' separators and a trailing '/' on directories; vendor and
// build directories are listed but never entered. Everything is collected
// (up to listScanMax) and sorted before the server trims to its page, so the
// page is the alphabetical start rather than an arbitrary readdir subset.
func listTree(path string, depth int) (string, error) {
	if depth < 1 {
		depth = 1
	}
	if depth > 5 {
		depth = 5
	}
	path = expandHome(path)
	var names []string
	type item struct {
		rel, full string
		level     int
	}
	queue := []item{{"", path, 1}}
	for len(queue) > 0 && len(names) <= listScanMax {
		cur := queue[0]
		queue = queue[1:]
		ents, err := os.ReadDir(cur.full)
		if err != nil {
			if cur.level == 1 {
				return "", err
			}
			continue
		}
		for _, e := range ents {
			name := e.Name()
			if name == "." || name == ".." {
				continue
			}
			isDir := e.IsDir()
			if !isDir && e.Type()&os.ModeSymlink != 0 {
				if info, err := os.Stat(filepath.Join(cur.full, name)); err == nil && info.IsDir() {
					isDir = true
				}
			}
			rel := cur.rel + name
			if isDir {
				names = append(names, rel+"/")
				_, skip := searchSkipDirs[name]
				if cur.level < depth && !skip && e.IsDir() {
					queue = append(queue, item{rel + "/", filepath.Join(cur.full, name), cur.level + 1})
				}
			} else {
				names = append(names, rel)
			}
			if len(names) > listScanMax {
				break
			}
		}
	}
	sort.Strings(names)
	return strings.Join(names, "\n") + newlineIf(len(names) > 0), nil
}

func newlineIf(ok bool) string {
	if ok {
		return "\n"
	}
	return ""
}

type browseEntry struct {
	Name string `json:"name"`
	Kind string `json:"kind"`
}

type browseResult struct {
	Path    string        `json:"path"`
	Parent  string        `json:"parent"`
	Home    string        `json:"home"`
	Entries []browseEntry `json:"entries"`
}

func checkDir(path string) error {
	st, err := os.Stat(path)
	if err == nil && !st.IsDir() {
		return fmt.Errorf("not a directory")
	}
	return err
}

func browseDir(path string) (string, error) {
	resolved := expandHome(path)
	if err := checkDir(resolved); err != nil {
		return "", err
	}
	abs, err := filepath.Abs(resolved)
	if err == nil {
		resolved = abs
	}
	ents, err := os.ReadDir(resolved)
	if err != nil {
		return "", err
	}
	out := browseResult{
		Path:    resolved,
		Parent:  parentOf(resolved),
		Home:    userHome(),
		Entries: make([]browseEntry, 0, 64),
	}
	n := 0
	for _, e := range ents {
		if e.Name() == "." || e.Name() == ".." {
			continue
		}
		if strings.ContainsAny(e.Name(), `/\`) {
			continue
		}
		kind := "file"
		if e.IsDir() {
			kind = "dir"
		} else if e.Type()&os.ModeSymlink != 0 {
			if info, err := os.Stat(filepath.Join(resolved, e.Name())); err == nil && info.IsDir() {
				kind = "dir"
			}
		}
		out.Entries = append(out.Entries, browseEntry{Name: e.Name(), Kind: kind})
		n++
		if n >= 400 {
			break
		}
	}
	// Even 400 names can exceed the hub's RESULT_CHARS after JSON escaping.
	// Shrink the page at entry boundaries, never clip the encoded document.
	for {
		js, err := wireJSON(out)
		if err != nil || utf8.RuneCount(js) <= 262144 {
			return string(js), err
		}
		if len(out.Entries) == 0 {
			return "", fmt.Errorf("directory path too long")
		}
		out.Entries = out.Entries[:len(out.Entries)/2]
	}
}

// Filesystem tools, search: glob (with brace expansion and **) and grep.
package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	slashpath "path"
	"path/filepath"
	"regexp"
	"regexp/syntax"
	"runtime"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf16"
	"unicode/utf8"
)

// decodeUTF16 returns UTF-16 text with a BOM (Windows PowerShell's > and
// Out-File default) as UTF-8; anything else comes back unchanged.
func decodeUTF16(data []byte, stopped func() bool) []byte {
	var order binary.ByteOrder
	switch {
	case len(data) >= 2 && data[0] == 0xff && data[1] == 0xfe:
		order = binary.LittleEndian
	case len(data) >= 2 && data[0] == 0xfe && data[1] == 0xff:
		order = binary.BigEndian
	default:
		return data
	}
	data = data[2:]
	out := make([]byte, 0, 3*(len(data)/2))
	units := make([]uint16, min(len(data), grepBlock)/2)
	for len(data) >= 2 {
		if stopped != nil && stopped() {
			return nil
		}
		n := min(len(units), len(data)/2)
		for i := range units[:n] {
			units[i] = order.Uint16(data[2*i:])
		}
		// Keep a surrogate pair together across blocks.
		if len(data) >= 2*n+2 && 0xd800 <= units[n-1] && units[n-1] <= 0xdbff {
			n--
		}
		out = append(out, string(utf16.Decode(units[:n]))...)
		data = data[2*n:]
	}
	return out
}

// searchLimit bounds a native directory walk by Fuse's time budget for the
// search and by the job's cancel channel. A walk that reaches either stops
// and returns what it found, flagged partial. Without it a walk over a big
// tree (a media server's wwwroot) outlived Fuse's wait: the model got
// "agent timed out" and nothing, while the walk kept running here.
type searchLimit struct {
	deadline time.Time
	cancel   <-chan struct{}
	noIgnore bool
}

var errSearchStopped = errors.New("search stopped")

func (l searchLimit) reached() bool {
	if l.cancel != nil {
		select {
		case <-l.cancel:
			return true
		default:
		}
	}
	return !l.deadline.IsZero() && !time.Now().Before(l.deadline)
}

// searchBudget: Fuse sends timeout_s (seconds); older servers do not, and
// still get a walk that ends before their own 22 s wait.
func searchBudget(timeoutS int, cancel <-chan struct{}) searchLimit {
	if timeoutS <= 0 || timeoutS > 300 {
		timeoutS = 20
	}
	return searchLimit{deadline: time.Now().Add(time.Duration(timeoutS) * time.Second), cancel: cancel}
}

func globOK(s string) bool {
	n := len(s)
	if n == 0 || n > 200 {
		return false
	}
	if s[0] == '/' || s[0] == '~' || s[0] == '\\' || (n >= 2 && s[0] == '.' && s[1] == '.') {
		return false
	}
	if strings.Contains(s, "/..") || strings.Contains(s, `\..`) {
		return false
	}
	// Patterns are matched in-process, never passed to a shell: refuse only
	// control characters and pipeline/quoting characters that signal a
	// shell command rather than a glob. +page.svelte, @scope, spaces are fine.
	for i := 0; i < n; i++ {
		c := s[i]
		if c < 32 || strings.ContainsRune("|;<>`$\"", rune(c)) {
			return false
		}
	}
	return true
}

// expandBraces turns one {a,b} group at a time into alternatives:
// "*.{ts,tsx}" -> ["*.ts", "*.tsx"]. Nested groups expand recursively.
func expandBraces(pattern string) []string {
	// One budget across the whole recursion: capping each level's result
	// after the fact still walked every branch (30 {a,b} groups = 2^30).
	budget := braceMax
	return expandBracesN(pattern, &budget)
}

const braceMax = 64

func expandBracesN(pattern string, budget *int) []string {
	if *budget <= 0 {
		return nil
	}
	open := strings.IndexByte(pattern, '{')
	if open < 0 {
		*budget--
		return []string{pattern}
	}
	depth := 0
	closeAt := -1
	var parts []string
	start := open + 1
	for i := open; i < len(pattern); i++ {
		switch pattern[i] {
		case '{':
			depth++
		case '}':
			depth--
			if depth == 0 {
				closeAt = i
			}
		case ',':
			if depth == 1 {
				parts = append(parts, pattern[start:i])
				start = i + 1
			}
		}
		if closeAt >= 0 {
			break
		}
	}
	if closeAt < 0 {
		*budget--
		return []string{pattern}
	}
	parts = append(parts, pattern[start:closeAt])
	var out []string
	for _, part := range parts {
		if *budget <= 0 {
			break
		}
		out = append(out, expandBracesN(pattern[:open]+part+pattern[closeAt+1:], budget)...)
	}
	return out
}

// includeOK rejects include spellings that would let the literal-file
// narrowing below read outside the searched root: `..` segments, absolute,
// drive/UNC and home-relative paths, and ".". Mirrors the server-side guard
// in app/workspace_ops/search_cmds.py (_grep_include_arg).
func includeOK(s string) bool {
	if s == "" || s == "." {
		return false
	}
	if s[0] == '/' || s[0] == '\\' || s[0] == '~' {
		return false
	}
	if len(s) >= 2 && s[1] == ':' {
		return false
	}
	for _, part := range strings.FieldsFunc(s, func(r rune) bool { return r == '/' || r == '\\' }) {
		if part == ".." {
			return false
		}
	}
	return true
}

// matchAny matches rel against every brace alternative of pattern.
func matchAny(pattern, rel string) (bool, error) {
	alts, err := braceAlternatives(pattern)
	if err != nil {
		return false, err
	}
	return matchAlternatives(alts, rel)
}

// braceAlternatives expands pattern once for a walk that matches many paths.
func braceAlternatives(pattern string) ([]string, error) {
	alts := expandBraces(pattern)
	if len(alts) == 1 && alts[0] == pattern && strings.ContainsAny(pattern, "{}") {
		// Nothing expanded (an unmatched brace): pathMatch would hand the
		// same pattern straight back here and recurse until the stack dies.
		return nil, fmt.Errorf("unmatched brace in pattern %q", pattern)
	}
	return alts, nil
}

func matchAlternatives(alts []string, rel string) (bool, error) {
	for _, alt := range alts {
		ok, err := pathMatch(alt, rel)
		if err != nil || ok {
			return ok, err
		}
	}
	return false, nil
}

const globScanMax = 20000

func globDir(root, pattern string) (string, error) {
	return globDirSorted(root, pattern, "path")
}

// walkError: an unreadable entry below the root is skipped (WalkDir then
// moves on to its siblings); only an unreadable search root fails the search.
// Returning the error emptied the whole glob/grep for one locked folder.
func walkError(root, p string, err error) error {
	if filepath.Clean(p) == filepath.Clean(root) {
		return err
	}
	return nil
}

// globDirSorted collects up to globScanMax matches, sorts them ("path", or
// "modified" = newest first), and returns the first 400.
func globDirSorted(root, pattern, order string) (string, error) {
	out, _, err := globDirSearch(root, pattern, order, searchLimit{})
	return out, err
}

// globDirSearch is globDirSorted under a limit; partial reports a walk that
// stopped at it.
func globDirSearch(root, pattern, order string, limit searchLimit) (out string, partial bool, err error) {
	root = expandHome(root)
	if !globOK(pattern) {
		return "", false, fmt.Errorf("invalid pattern")
	}
	type hit struct {
		path string
		mod  int64
	}
	var matches []hit
	alts, err := braceAlternatives(filepath.ToSlash(pattern))
	if err != nil {
		return "", false, err
	}
	if limit.reached() {
		return "", true, nil
	}
	ignores := newIgnoreWalk(root, limit.noIgnore)
	walk := func(p string, d os.DirEntry, err error) error {
		if limit.reached() {
			return errSearchStopped
		}
		if err != nil {
			return walkError(root, p, err)
		}
		if d.Name() == "." || d.Name() == ".." {
			return nil
		}
		if skipSearchDir(root, p, d) || (p != root && ignores.ignored(p, d.IsDir())) {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return nil
		}
		relSlash := filepath.ToSlash(rel)
		if d.IsDir() {
			return nil
		}
		ok, matchErr := matchAlternatives(alts, relSlash)
		if matchErr != nil {
			return matchErr
		}
		if ok {
			var mod int64
			if order == "modified" {
				if info, err := d.Info(); err == nil {
					mod = info.ModTime().UnixNano()
				}
			}
			matches = append(matches, hit{p, mod})
			if len(matches) >= globScanMax {
				return io.EOF
			}
		}
		return nil
	}
	for _, start := range globStarts(root, alts, limit.walkEnters) {
		if limit.reached() {
			err = errSearchStopped
			break
		}
		if err = filepath.WalkDir(start, walk); err != nil {
			break
		}
	}
	partial = err == errSearchStopped
	if err != nil && err != io.EOF && !partial {
		return "", false, err
	}
	sort.SliceStable(matches, func(i, j int) bool {
		if order == "modified" && matches[i].mod != matches[j].mod {
			return matches[i].mod > matches[j].mod
		}
		return matches[i].path < matches[j].path
	})
	if len(matches) > 400 {
		matches = matches[:400]
	}
	names := make([]string, len(matches))
	for i, m := range matches {
		names[i] = m.path
	}
	return strings.Join(names, "\n") + newlineIf(len(names) > 0), partial, nil
}

// globStarts returns where a glob walk starts: for each alternative, the
// deepest directory its literal leading segments name, so src/** walks src
// alone. Every step must be one the walk from root takes under exactly that
// name (see walkEnters); starts inside another start are dropped and the rest
// keep the walk's order, so the globScanMax cut keeps the same matches.
func globStarts(root string, alts []string, enters func(string, map[string][]string) bool) []string {
	// A link as root is not followed by the walk, so nothing below it is.
	if info, err := os.Lstat(root); err != nil || !info.IsDir() {
		return []string{root}
	}
	patterns := make([]string, len(alts))
	for i, alt := range alts {
		if strings.ContainsAny(alt, "{}") {
			// An unmatched brace fails at the first file of the whole walk.
			return []string{root}
		}
		patterns[i] = strings.ReplaceAll(alt, `\`, "/")
	}
	// Group all requests for a prefix before reading it. Only the requested
	// names (at most braceMax) are kept, even for very wide directories.
	var starts []string
	var visit func(string, []string)
	visit = func(dir string, patterns []string) {
		children := make(map[string][]string)
		for _, pattern := range patterns {
			name, rest, ok := strings.Cut(pattern, "/")
			_, skip := searchSkipDirs[name]
			if !ok || skip || name == "" || name == "." || name == ".." || strings.ContainsAny(name, "*?[]") {
				starts = append(starts, dir)
				return
			}
			children[name] = append(children[name], rest)
		}
		if !enters(dir, children) {
			starts = append(starts, dir)
			return
		}
		for _, name := range slices.Sorted(maps.Keys(children)) {
			visit(filepath.Join(dir, name), children[name])
		}
	}
	visit(root, patterns)
	return starts
}

// walkEnters checks that every requested child is a real directory (not a
// link) listed under its exact name, never a case-insensitive or short alias.
func (l searchLimit) walkEnters(dir string, children map[string][]string) bool {
	if l.reached() {
		return false
	}
	f, err := os.Open(dir)
	if err != nil {
		return false
	}
	defer f.Close()
	found := make(map[string]bool, len(children))
	for !l.reached() {
		entries, err := f.ReadDir(128)
		for _, e := range entries {
			if _, wanted := children[e.Name()]; wanted && e.IsDir() {
				found[e.Name()] = true
				if len(found) == len(children) {
					return true
				}
			}
		}
		if err != nil {
			break
		}
	}
	return false
}

func pathMatch(pattern, rel string) (bool, error) {
	pattern = strings.ReplaceAll(pattern, `\`, "/")
	rel = strings.ReplaceAll(rel, `\`, "/")
	if strings.ContainsAny(pattern, "{}") {
		return matchAny(pattern, rel)
	}
	if !strings.Contains(pattern, "/") {
		return slashpath.Match(pattern, slashpath.Base(rel))
	}
	return matchSegments(pattern, rel, false)
}

func matchSegments(pattern, rel string, gitIgnore bool) (bool, error) {
	parts, names := strings.Split(pattern, "/"), strings.Split(rel, "/")
	type state struct{ i, j int }
	var seen map[state]bool
	var match func(int, int) (bool, error)
	match = func(i, j int) (bool, error) {
		if i == len(parts) {
			return j == len(names), nil
		}
		if parts[i] == "**" {
			if gitIgnore && i+1 == len(parts) {
				return j < len(names), nil // dir/** ignores the contents, not dir itself
			}
			// Only ** branches; remembering where they failed keeps the
			// match polynomial, and a pattern without ** allocates nothing.
			key := state{i, j}
			if seen[key] {
				return false, nil
			}
			if seen == nil {
				seen = map[state]bool{}
			}
			seen[key] = true
			if ok, err := match(i+1, j); ok || err != nil {
				return ok, err
			}
			if j < len(names) {
				return match(i, j+1)
			}
			return false, nil
		}
		if j == len(names) {
			return false, nil
		}
		ok, err := slashpath.Match(parts[i], names[j])
		if err != nil || !ok {
			return false, err
		}
		return match(i+1, j+1)
	}
	return match(0, 0)
}

func grepDir(root, pattern string) (string, error) {
	return grepDirOptions(root, pattern, "", 200)
}

func grepDirOptions(root, pattern, include string, maxMatches int) (string, error) {
	return grepDirMode(root, pattern, include, maxMatches, grepOpts{})
}

// grepOpts mirrors the rg flags the Linux path uses: -i, -C, -l, -c.
type grepOpts struct {
	ignoreCase bool
	context    int
	mode       string // "content" (default), "files", "count"
	limit      searchLimit
}

func grepDirMode(root, pattern, include string, maxMatches int, opt grepOpts) (string, error) {
	out, _, err := grepDirSearch(root, pattern, include, maxMatches, opt)
	return out, err
}

// grepDirSearch is grepDirMode reporting whether the walk stopped at
// opt.limit (partial results).
func grepDirSearch(root, pattern, include string, maxMatches int, opt grepOpts) (out string, partial bool, err error) {
	out, err = grepDirWalk(root, pattern, include, maxMatches, opt)
	if err == errSearchStopped {
		return out, true, nil
	}
	return out, false, err
}

// searchMaxColumns caps each printed line, as rg --max-columns does on Linux:
// the output cap is checked per line, so one huge line grew it unbounded.
const searchMaxColumns = 1000
const grepContextMax = 10

func clipSearchLine(s string) string {
	if len(s) <= searchMaxColumns {
		return s
	}
	cut := searchMaxColumns
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut] + " [line truncated]"
}

func grepDirWalk(root, pattern, include string, maxMatches int, opt grepOpts) (string, error) {
	if pattern == "" || len(pattern) > 2000 {
		return "", fmt.Errorf("invalid pattern or path")
	}
	if opt.ignoreCase {
		pattern = "(?i)" + pattern
	}
	re, err := regexp.Compile(pattern)
	if err != nil {
		return "", fmt.Errorf("invalid pattern: %v", err)
	}
	if opt.context < 0 {
		opt.context = 0
	}
	if opt.context > grepContextMax {
		opt.context = grepContextMax
	}
	root = expandHome(root)
	if maxMatches < 1 || maxMatches > 200 {
		maxMatches = 200
	}
	if include != "" && !includeOK(include) {
		return "", fmt.Errorf("include must stay inside the searched path; use a glob like *.py")
	}
	ignores := newIgnoreWalk(root, opt.limit.noIgnore)
	// A plain file name (no wildcards) that sits directly in root means
	// "search that file", the same rule the Linux path applies.
	if include != "" && !strings.ContainsAny(include, "*?[]{}") {
		candidate := filepath.Join(root, filepath.FromSlash(strings.ReplaceAll(include, `\`, "/")))
		if rel, err := filepath.Rel(root, candidate); err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
			return "", fmt.Errorf("include must stay inside the searched path; use a glob like *.py")
		}
		if info, err := os.Stat(candidate); err == nil && info.Mode().IsRegular() {
			if ignores.ignored(candidate, false) {
				return "", nil
			}
			root, include = candidate, ""
		}
	}
	var includeAlts []string
	if include != "" {
		if _, err := pathMatch(include, ""); err != nil {
			return "", err
		}
		if includeAlts, err = braceAlternatives(include); err != nil {
			return "", err
		}
	}
	scan := grepScan{re: re, literal: []byte(requiredLiteral(pattern)), opt: opt, maxMatches: maxMatches,
		big: make(chan struct{}, 1), stop: make(chan struct{})}
	queue := make(chan *grepFile, 64)
	files := make(chan *grepFile)
	var workers sync.WaitGroup
	for range min(runtime.GOMAXPROCS(0), 8) {
		workers.Add(1)
		go func() {
			defer workers.Done()
			for f := range files {
				f.hits = scan.hits(f)
				close(f.done)
			}
		}()
	}
	rootClean := filepath.Clean(root)
	go func() {
		defer close(queue)
		defer close(files)
		walkErr := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
			select {
			case <-scan.stop:
				return io.EOF
			default:
			}
			if opt.limit.reached() {
				return errSearchStopped
			}
			if err != nil {
				return walkError(root, p, err)
			}
			if d.IsDir() {
				if skipSearchDir(root, p, d) || (p != root && ignores.ignored(p, true)) {
					return filepath.SkipDir
				}
				return nil
			}
			// Links are not followed during a walk (rg does the same), but a
			// symlink named as the search root itself is searched.
			isRoot := filepath.Clean(p) == rootClean
			if !isRoot && (d.Type()&os.ModeSymlink != 0 || ignores.ignored(p, false)) {
				return nil
			}
			if include != "" {
				rel, err := filepath.Rel(root, p)
				if err != nil {
					return err
				}
				if rel == "." {
					rel = d.Name()
				}
				ok, err := matchAlternatives(includeAlts, filepath.ToSlash(rel))
				if err != nil {
					return err
				}
				if !ok {
					return nil
				}
			}
			if isRoot {
				if info, err := os.Stat(p); err != nil || !info.Mode().IsRegular() {
					return nil
				}
			} else if !d.Type().IsRegular() {
				return nil
			}
			// Only an unfiltered directory walk skips large files. A file named
			// as root or selected by include is searched up to the edit ceiling
			// (a RAM guard), matching the Linux rg path.
			limit := int64(grepWalkFileMax)
			if include != "" || isRoot {
				limit = editFileMax
			}
			f := &grepFile{path: p, max: limit, done: make(chan struct{})}
			select {
			case queue <- f:
			case <-scan.stop:
				return io.EOF
			}
			select {
			case files <- f:
			case <-scan.stop:
				return io.EOF
			}
			return nil
		})
		if walkErr != nil && walkErr != io.EOF {
			f := &grepFile{err: walkErr, done: make(chan struct{})}
			close(f.done)
			select {
			case queue <- f:
			case <-scan.stop:
			}
		}
	}()
	defer func() {
		close(scan.stop)
		for range queue {
		}
		workers.Wait()
	}()
	var b strings.Builder
	n := 0
	for f := range queue {
		<-f.done
		if f.err == errSearchStopped {
			return b.String(), errSearchStopped
		}
		if f.err != nil {
			return "", f.err
		}
		for _, hit := range f.hits {
			b.WriteString(hit)
			n++
			if n >= maxMatches || b.Len() >= 65536 {
				return b.String(), nil
			}
		}
	}
	return b.String(), nil
}

// grepWalkFileMax: an unfiltered directory walk skips larger files.
const grepWalkFileMax = 1 << 20

// grepFile is one file of a grep walk. Workers search files in parallel; the
// walk prints their hits in walk order, so the output and its caps stay those
// of a serial walk.
type grepFile struct {
	path string
	max  int64 // size ceiling
	hits []string
	err  error // the walk ends here: errSearchStopped or a walk error
	done chan struct{}
}

// grepScan is what every file of one grep walk is searched with.
type grepScan struct {
	re         *regexp.Regexp
	literal    []byte // a file without it has no matching line
	opt        grepOpts
	maxMatches int
	big        chan struct{} // one file over grepWalkFileMax in memory at a time
	stop       chan struct{}
}

// Check the walk's stop signal between disk reads and during long regex
// matches. MatchReader preserves anchors and matches spanning blocks.
const grepBlock = 64 << 10

type grepReader struct {
	r       io.Reader
	stopped func() bool
}

func (r grepReader) Read(p []byte) (int, error) {
	if r.stopped() {
		return 0, errSearchStopped
	}
	return r.r.Read(p[:min(len(p), grepBlock)])
}

func (s *grepScan) acquireBig(file *grepFile) bool {
	var deadline <-chan time.Time
	if d := s.opt.limit.deadline; !d.IsZero() {
		timer := time.NewTimer(time.Until(d))
		defer timer.Stop()
		deadline = timer.C
	}
	select {
	case s.big <- struct{}{}:
		return true
	case <-s.stop:
		return false
	case <-s.opt.limit.cancel:
	case <-deadline:
	}
	file.err = errSearchStopped
	return false
}

// hits searches one file and returns what the walk prints for it: one entry
// per match, or one for the file in files and count modes. It stops at
// maxMatches entries or 64 KiB, past which the walk prints nothing more.
func (s *grepScan) hits(file *grepFile) []string {
	stopped := func() bool {
		select {
		case <-s.stop:
			return true // the ordered result is complete, not a timeout
		default:
		}
		if s.opt.limit.reached() {
			file.err = errSearchStopped
			return true
		}
		return false
	}
	if stopped() {
		return nil
	}
	p := file.path
	tooLarge := func(size int64) bool {
		if size <= file.max {
			return false
		}
		if file.max == editFileMax {
			file.err = fmt.Errorf("%s: file too large to search (maximum %d bytes); use run_terminal_command", p, file.max)
		}
		return true
	}
	f, err := os.Open(p)
	if err != nil {
		return nil
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || tooLarge(info.Size()) {
		f.Close()
		return nil
	}
	if info.Size() > grepWalkFileMax {
		if !s.acquireBig(file) {
			f.Close()
			return nil
		}
		defer func() { <-s.big }()
	}
	if stopped() {
		f.Close()
		return nil
	}
	buf := bytes.NewBuffer(make([]byte, 0, info.Size()+bytes.MinRead))
	_, err = buf.ReadFrom(io.LimitReader(grepReader{f, stopped}, file.max+1))
	f.Close()
	if err != nil || tooLarge(int64(buf.Len())) {
		return nil
	}
	data := decodeUTF16(buf.Bytes(), stopped)
	// Validate the entire file before emitting any hits. Don't split a rune
	// at the block boundary; overlap the literal check across it.
	found := len(s.literal) == 0
	for i := 0; i < len(data); {
		if stopped() {
			return nil
		}
		end := min(i+grepBlock, len(data))
		if end < len(data) {
			for end > i+grepBlock-utf8.UTFMax && !utf8.RuneStart(data[end]) {
				end--
			}
		}
		if !utf8.Valid(data[i:end]) {
			return nil
		}
		if !found {
			found = bytes.Contains(data[max(0, i-len(s.literal)+1):end], s.literal)
		}
		i = end
	}
	if !found {
		return nil
	}
	return s.matchLines(p, data, stopped)
}

// Scan one line at a time, retaining only the requested context. Splitting
// the whole file up front can allocate millions of lines after a stop.
func (s *grepScan) matchLines(p string, data []byte, stopped func() bool) []string {
	var b strings.Builder
	var hits []string
	size, count := 0, 0
	lastPrinted := -1
	var before [grepContextMax][]byte
	printLine := func(i int, sep string, line []byte) {
		text := string(line[:min(len(line), searchMaxColumns+1)])
		fmt.Fprintf(&b, "%s%s%d%s%s\n", p, sep, i+1, sep, clipSearchLine(text))
		lastPrinted = i
	}
	flush := func() bool {
		if b.Len() == 0 {
			return false
		}
		hits = append(hits, b.String())
		size += b.Len()
		b.Reset()
		return len(hits) >= s.maxMatches || size >= 65536
	}
	after := 0
	for i := 0; len(data) > 0; i++ {
		if stopped() {
			return nil
		}
		line := data
		for off := 0; ; off += grepBlock {
			end := min(len(data), off+grepBlock)
			if n := bytes.IndexByte(data[off:end], '\n'); n >= 0 {
				line, data = data[:off+n], data[off+n+1:]
				break
			}
			if end == len(data) {
				data = nil
				break
			}
			if stopped() {
				return nil
			}
		}
		line = bytes.TrimSuffix(line, []byte("\r"))
		var match bool
		if len(line) > grepBlock {
			match = s.re.MatchReader(bufio.NewReader(grepReader{bytes.NewReader(line), stopped}))
			if stopped() { // a stopped reader looks like EOF to regexp
				return nil
			}
		} else {
			match = s.re.Match(line)
		}
		if match {
			switch s.opt.mode {
			case "files":
				return []string{p + "\n"}
			case "count":
				count++
				continue
			}
			// A later match ends the previous hit's trailing context.
			if flush() {
				return hits
			}
			lo := max(i-s.opt.context, lastPrinted+1)
			if lastPrinted >= 0 && lo > lastPrinted+1 && s.opt.context > 0 {
				b.WriteString("--\n")
			}
			for k := lo; k < i; k++ {
				printLine(k, "-", before[k%len(before)])
			}
			printLine(i, ":", line)
			after = s.opt.context
		} else if after > 0 {
			printLine(i, "-", line)
			after--
		} else {
			before[i%len(before)] = line
			continue
		}
		if after == 0 && flush() {
			return hits
		}
	}
	if count > 0 {
		return []string{fmt.Sprintf("%s:%d\n", p, count)}
	}
	flush()
	return hits
}

// requiredLiteral returns text that every match of pattern contains (the
// longest case-sensitive literal its top-level sequence demands), or "". A
// match lies inside one line, so a file without that text has no matching
// line whatever the anchors, line endings or flags, and is skipped unsplit.
func requiredLiteral(pattern string) string {
	re, err := syntax.Parse(pattern, syntax.Perl)
	if err != nil {
		return ""
	}
	return literalIn(re)
}

func literalIn(re *syntax.Regexp) string {
	switch re.Op {
	case syntax.OpLiteral:
		if re.Flags&syntax.FoldCase == 0 {
			return string(re.Rune)
		}
	case syntax.OpCapture, syntax.OpPlus:
		return literalIn(re.Sub[0])
	case syntax.OpRepeat:
		if re.Min > 0 {
			return literalIn(re.Sub[0])
		}
	case syntax.OpConcat:
		best := ""
		for _, sub := range re.Sub {
			if s := literalIn(sub); len(s) > len(best) {
				best = s
			}
		}
		return best
	}
	return ""
}

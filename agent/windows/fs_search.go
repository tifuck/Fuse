// Filesystem tools, search: glob (with brace expansion and **) and grep.
package main

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	slashpath "path"
	"path/filepath"
	"regexp"
	"regexp/syntax"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf16"
	"unicode/utf8"
)

// decodeUTF16 returns UTF-16 text with a BOM (Windows PowerShell's > and
// Out-File default) as UTF-8; anything else comes back unchanged.
func decodeUTF16(data []byte) []byte {
	var order binary.ByteOrder
	switch {
	case len(data) >= 2 && data[0] == 0xff && data[1] == 0xfe:
		order = binary.LittleEndian
	case len(data) >= 2 && data[0] == 0xfe && data[1] == 0xff:
		order = binary.BigEndian
	default:
		return data
	}
	units := make([]uint16, (len(data)-2)/2)
	for i := range units {
		units[i] = order.Uint16(data[2+2*i:])
	}
	return []byte(string(utf16.Decode(units)))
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
	for _, start := range globStarts(root, alts) {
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
func globStarts(root string, alts []string) []string {
	// A link as root is not followed by the walk, so nothing below it is.
	if info, err := os.Lstat(root); err != nil || !info.IsDir() {
		return []string{root}
	}
	var starts []string
	for _, alt := range alts {
		if strings.ContainsAny(alt, "{}") {
			// An unmatched brace fails at the first file of the whole walk.
			return []string{root}
		}
		parts := strings.Split(strings.ReplaceAll(alt, `\`, "/"), "/")
		start := root
		for _, name := range parts[:len(parts)-1] {
			if !walkEnters(start, name) {
				break
			}
			start = filepath.Join(start, name)
		}
		if start == root {
			return []string{root}
		}
		starts = append(starts, start)
	}
	walkOrder := func(p string) string { return strings.ReplaceAll(p, string(filepath.Separator), "\x00") }
	sort.Slice(starts, func(i, j int) bool { return walkOrder(starts[i]) < walkOrder(starts[j]) })
	kept := starts[:1]
	for _, s := range starts[1:] {
		if last := kept[len(kept)-1]; s != last && !strings.HasPrefix(s, last+string(filepath.Separator)) {
			kept = append(kept, s)
		}
	}
	return kept
}

// walkEnters reports whether a walk of dir descends into the literal pattern
// segment name: dir lists a real directory (not a link) spelled exactly name,
// so a case-insensitive or short-name lookup never stands in for the
// case-sensitive match, and skipSearchDir does not skip it.
func walkEnters(dir, name string) bool {
	if name == "" || name == "." || name == ".." || strings.ContainsAny(name, "*?[]") {
		return false
	}
	if _, skip := searchSkipDirs[name]; skip {
		return false
	}
	f, err := os.Open(dir)
	if err != nil {
		return false
	}
	defer f.Close()
	entries, _ := f.ReadDir(-1)
	for _, e := range entries {
		if e.Name() == name {
			return e.IsDir()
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
	if opt.context > 10 {
		opt.context = 10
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
				select {
				case <-scan.stop:
				default:
					if opt.limit.reached() {
						f.err = errSearchStopped
					} else {
						f.hits = scan.hits(f)
					}
				}
				close(f.done)
			}
		}()
	}
	rootClean := filepath.Clean(root)
	go func() {
		defer close(queue)
		defer close(files)
		walkErr := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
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

// hits searches one file and returns what the walk prints for it: one entry
// per match, or one for the file in files and count modes. It stops at
// maxMatches entries or 64 KiB, past which the walk prints nothing more.
func (s *grepScan) hits(file *grepFile) []string {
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
		select {
		case s.big <- struct{}{}:
			defer func() { <-s.big }()
		case <-s.stop:
			f.Close()
			return nil
		}
	}
	buf := bytes.NewBuffer(make([]byte, 0, info.Size()+bytes.MinRead))
	_, err = buf.ReadFrom(io.LimitReader(f, file.max+1))
	f.Close()
	if err != nil || tooLarge(int64(buf.Len())) {
		return nil
	}
	data := decodeUTF16(buf.Bytes())
	if len(data) == 0 || !utf8.Valid(data) || !bytes.Contains(data, s.literal) {
		return nil
	}
	lines := strings.Split(strings.TrimSuffix(string(data), "\n"), "\n")
	var b strings.Builder
	var hits []string
	switch s.opt.mode {
	case "files", "count":
		c := 0
		for _, line := range lines {
			if s.re.MatchString(strings.TrimSuffix(line, "\r")) {
				c++
				if s.opt.mode == "files" {
					break
				}
			}
		}
		if c > 0 {
			if s.opt.mode == "files" {
				fmt.Fprintf(&b, "%s\n", p)
			} else {
				fmt.Fprintf(&b, "%s:%d\n", p, c)
			}
			hits = append(hits, b.String())
		}
		return hits
	}
	size := 0
	lastPrinted := -1
	for i, line := range lines {
		if !s.re.MatchString(strings.TrimSuffix(line, "\r")) {
			continue
		}
		lo, hi := i-s.opt.context, i+s.opt.context
		if lo < 0 {
			lo = 0
		}
		if hi >= len(lines) {
			hi = len(lines) - 1
		}
		if lastPrinted >= 0 && lo > lastPrinted+1 && s.opt.context > 0 {
			b.WriteString("--\n")
		}
		if lo <= lastPrinted {
			lo = lastPrinted + 1
		}
		for k := lo; k <= hi; k++ {
			sep := "-"
			if k == i || (k > i && s.re.MatchString(strings.TrimSuffix(lines[k], "\r"))) {
				sep = ":"
			}
			if k > i && sep == ":" {
				// a later match inside this window is printed by its own turn
				hi = k - 1
				break
			}
			fmt.Fprintf(&b, "%s%s%d%s%s\n", p, sep, k+1, sep, clipSearchLine(strings.TrimSuffix(lines[k], "\r")))
			lastPrinted = k
		}
		hits = append(hits, b.String())
		size += b.Len()
		b.Reset()
		if len(hits) >= s.maxMatches || size >= 65536 {
			break
		}
	}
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

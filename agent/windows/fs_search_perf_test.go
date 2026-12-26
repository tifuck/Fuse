package main

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"testing"
	"unicode/utf8"
)

func writeTree(t *testing.T, files map[string]string) string {
	t.Helper()
	dir := t.TempDir()
	for name, body := range files {
		p := filepath.Join(dir, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// grepTree holds what the parallel grep must reproduce exactly: LF and CRLF
// lines, a match only on a late line, UTF-16, invalid UTF-8, a file over
// 1 MiB, output past the 64 KiB cap, a skipped folder, a link, many files.
func grepTree(t *testing.T) string {
	t.Helper()
	wide := []byte{0xff, 0xfe}
	for _, r := range "hay\r\nneedle\r\n" {
		wide = append(wide, byte(r), 0)
	}
	files := map[string]string{
		"lf.txt":             "needle\nfoo needle\nneedle bar\nNEEDLE\n\nend\n",
		"crlf.txt":           "needle\r\nfoo needle\r\nneedle bar\r\nNEEDLE\r\n\r\nend",
		"late.log":           strings.Repeat("hay\n", 3000) + "needle at the end\n",
		"mixed.txt":          "Needle\r\nneedle\r\r\nzz needle zz\nneedle\r",
		"wide.log":           string(wide),
		"binary.txt":         "needle\xff\xfe\n",
		"big.dat":            strings.Repeat(strings.Repeat("x", 999)+"\n", 1100) + "needle\n",
		"long.txt":           strings.Repeat(strings.Repeat("needle ", 200)+"\n", 120),
		"node_modules/x.txt": "needle\n",
	}
	for i := 0; i < 150; i++ {
		body := []string{"needle\n", "hay\nneedle\nhay\nhay\nneedle\n", "needle\r\nhay\r\n", "hay\n", "Needle\n"}[i%5]
		files[fmt.Sprintf("sub/d%d/f%03d.txt", i%7, i)] = body
	}
	dir := writeTree(t, files)
	os.Symlink(filepath.Join(dir, "lf.txt"), filepath.Join(dir, "link.txt"))
	return dir
}

func TestGrepMatchesTheSerialWalk(t *testing.T) {
	dir := grepTree(t)
	patterns := []string{"needle", "^needle", "needle$", "^needle$", "^$", `\Aneedle`, `needle\z`, `(?-m)needle$`, `^(?-m:^)needle`,
		"nee+dle", "(nee)dle", "[Nn]eedle", "needle|hay", `\bneedle\b`, `needle\r`, `(?s)needle.bar`, ".*", "zz.*zz", "x{3}"}
	for _, pattern := range patterns {
		for _, include := range []string{"", "*.{txt,log}", "sub/**", "big.dat", "*.log"} {
			for _, run := range []struct {
				opt grepOpts
				max int
			}{{grepOpts{}, 200}, {grepOpts{}, 3}, {grepOpts{context: 2}, 200}, {grepOpts{mode: "files"}, 3},
				{grepOpts{mode: "count"}, 200}, {grepOpts{ignoreCase: true, context: 1}, 200}} {
				want, wantErr := serialGrepDirWalk(dir, pattern, include, run.max, run.opt)
				got, err := grepDirWalk(dir, pattern, include, run.max, run.opt)
				if got != want || fmt.Sprint(err) != fmt.Sprint(wantErr) {
					t.Fatalf("pattern %q include %q opt %+v max %d:\ngot  %q %v\nwant %q %v", pattern, include, run.opt, run.max, got, err, want, wantErr)
				}
			}
		}
	}
}

func TestGrepAnchorsMatchLFAndCRLFLines(t *testing.T) {
	dir := writeTree(t, map[string]string{"lf.txt": "foo\nbar foo\nfoo bar\n", "crlf.txt": "foo\r\nbar foo\r\nfoo bar\r\n"})
	for pattern, want := range map[string]string{"^foo$": "1", "foo$": "1,2", "^foo": "1,3", "^bar": "2"} {
		for _, name := range []string{"lf.txt", "crlf.txt"} {
			out, err := grepDirOptions(dir, pattern, name, 50)
			var got []string
			for _, line := range strings.Split(strings.TrimSpace(out), "\n") {
				if f := strings.Split(line, ":"); len(f) > 2 {
					got = append(got, f[len(f)-2])
				}
			}
			if err != nil || strings.Join(got, ",") != want {
				t.Fatalf("%s %q: lines %v, want %s (%q %v)", name, pattern, got, want, out, err)
			}
		}
	}
}

func TestGrepIgnoreCaseFindsTheOtherCase(t *testing.T) {
	dir := writeTree(t, map[string]string{"a.txt": "NEEDLE\n"})
	if out, _ := grepDirMode(dir, "needle", "", 50, grepOpts{}); out != "" {
		t.Fatalf("case-sensitive search matched: %q", out)
	}
	out, err := grepDirMode(dir, "needle", "", 50, grepOpts{ignoreCase: true})
	if err != nil || !strings.HasSuffix(out, "a.txt:1:NEEDLE\n") {
		t.Fatalf("ignore_case missed: %q %v", out, err)
	}
}

func TestGrepFindsAMatchOnlyOnALaterLine(t *testing.T) {
	dir := writeTree(t, map[string]string{"a.txt": strings.Repeat("hay\r\n", 5000) + "the needle\r\n"})
	out, err := grepDirMode(dir, "needle$", "", 50, grepOpts{context: 1})
	p := filepath.Join(dir, "a.txt")
	if err != nil || out != p+"-5000-hay\n"+p+":5001:the needle\n" {
		t.Fatalf("%q %v", out, err)
	}
}

func TestGrepKeepsWalkOrderAndLimitsAcrossWorkers(t *testing.T) {
	files := map[string]string{}
	var want []string
	for i := 0; i < 400; i++ {
		name := fmt.Sprintf("d%d/f%03d.txt", i%9, i)
		files[name] = strings.Repeat("hay\n", i%13) + "needle\n"
		want = append(want, name)
	}
	dir := writeTree(t, files)
	sort.Strings(want)
	for run := 0; run < 5; run++ {
		out, err := grepDirOptions(dir, "needle", "", 200)
		lines := strings.Split(strings.TrimSuffix(out, "\n"), "\n")
		if err != nil || len(lines) != 200 {
			t.Fatalf("want the 200-match cap, got %d lines %v", len(lines), err)
		}
		for i, line := range lines {
			if !strings.HasPrefix(line, filepath.Join(dir, filepath.FromSlash(want[i]))+":") {
				t.Fatalf("run %d line %d out of walk order: %q, want %s", run, i, line, want[i])
			}
		}
	}
	out, _ := grepDirMode(dir, "needle", "", 7, grepOpts{mode: "files"})
	if strings.Count(out, "\n") != 7 {
		t.Fatalf("files mode ignored max_matches: %q", out)
	}
	big := writeTree(t, map[string]string{"a.txt": strings.Repeat(strings.Repeat("needle ", 200)+"\n", 120), "b.txt": "needle\n"})
	out, _ = grepDirOptions(big, "needle", "", 200)
	if len(out) < 65536 || len(out) > 65536+1100 || strings.Contains(out, "b.txt") {
		t.Fatalf("output cap not kept: %d bytes", len(out))
	}
}

func TestGrepIncludeBraceAlternatives(t *testing.T) {
	dir := writeTree(t, map[string]string{"a.go": "hit\n", "b.md": "hit\n", "c.txt": "hit\n", "sub/d.go": "hit\n"})
	out, err := grepDirMode(dir, "hit", "*.{go,md}", 50, grepOpts{mode: "files"})
	got := strings.Fields(strings.ReplaceAll(out, dir+string(os.PathSeparator), ""))
	if err != nil || strings.Join(got, ",") != strings.Join([]string{"a.go", "b.md", filepath.Join("sub", "d.go")}, ",") {
		t.Fatalf("%q %v", out, err)
	}
	if _, err := grepDirMode(dir, "hit", "*.{go", 50, grepOpts{}); err == nil {
		t.Fatal("unmatched brace in include accepted")
	}
}

func TestRequiredLiteralIsInEveryMatch(t *testing.T) {
	for pattern, want := range map[string]string{
		"needle": "needle", `^\s*func\s+zz\w+`: "func", "(foo)+ba": "foo", "x{2}abc": "abc",
		"(?i)needle": "", "foo|bar": "", "(?:abc)?d": "d", "[Aa]bc": "bc", "a*": "",
	} {
		if got := requiredLiteral(pattern); got != want {
			t.Errorf("%q: got %q, want %q", pattern, got, want)
		}
	}
}

func globTree(t *testing.T) string {
	t.Helper()
	files := map[string]string{}
	for _, name := range []string{"src/a/x.go", "src/a/y.md", "src/b/z.go", "src/node_modules/m.go", "src/node_modules/pkg/p.go", "src/.git/g.go",
		"docs/r.md", "docs/sub/s.md", "Src2/q.go", "a-b/x.go", "a/x.go", "a/sub/k.go", "lib", "top.go"} {
		files[name] = "x"
	}
	dir := writeTree(t, files)
	os.Symlink(filepath.Join(dir, "src"), filepath.Join(dir, "link"))
	os.Symlink(filepath.Join(dir, "top.go"), filepath.Join(dir, "src", "toplink.go"))
	return dir
}

func TestGlobLiteralPrefixFindsWhatTheFullWalkFound(t *testing.T) {
	dir := globTree(t)
	for _, pattern := range []string{"src/**", "src/*.go", "src/a/*.go", "src/a/**/*.go", "{src,docs}/**/*.md", "{docs,src}/**",
		"{src,src/a}/**", "SRC/**", "link/**", "link/*.go", "link/a/*.go", "lib/**", "src/node_modules/**",
		"src/node_modules/pkg/*.go", "src/.git/*", "missing/**",
		"*.go", "**/*.go", "./src/*.go", "src//a/*.go", "a/**", "{a-b,a/sub}/*.go", "src/a/x.go", "src/[ab]/*.go",
		"src/{a,b}/*.go", "src/a{", "src/**/[", "Src2/*"} {
		for _, order := range []string{"path", "modified"} {
			want, _, wantErr := serialGlobDirSearch(dir, pattern, order, searchLimit{})
			got, _, err := globDirSearch(dir, pattern, order, searchLimit{})
			if got != want || fmt.Sprint(err) != fmt.Sprint(wantErr) {
				t.Fatalf("%q %s:\ngot  %q %v\nwant %q %v", pattern, order, got, err, want, wantErr)
			}
		}
	}
	if out, _, _ := globDirSearch(dir, "src/**", "path", searchLimit{}); strings.Count(out, "\n") != 4 {
		t.Fatalf("src/** should list x.go, y.md, z.go and toplink.go: %q", out)
	}
}

func TestGlobStartsAtTheLiteralPrefix(t *testing.T) {
	dir := globTree(t)
	join := func(names ...string) string {
		var out []string
		for _, n := range names {
			out = append(out, filepath.Join(dir, filepath.FromSlash(n)))
		}
		return strings.Join(out, ",")
	}
	for pattern, want := range map[string]string{
		"src/**":              join("src"),
		"src/a/**/*.go":       join("src/a"),
		"{src,docs}/**/*.md":  join("docs", "src"),
		"{src/a/*.go,src/**}": join("src"),
		"{a-b/*,a/sub/*}":     join("a/sub", "a-b"),
		"link/**":             dir,
		"src/node_modules/*":  join("src"),
		"SRC/**":              dir,
		"*.go":                dir,
		"{src/**,*.go}":       dir,
	} {
		alts, err := braceAlternatives(pattern)
		if err != nil {
			t.Fatal(err)
		}
		if got := strings.Join(globStarts(dir, alts, searchLimit{}.walkEnters), ","); got != want {
			t.Errorf("%q: starts %s, want %s", pattern, got, want)
		}
	}
}

func TestGlobReadsSharedPrefixesOnce(t *testing.T) {
	dir := globTree(t)
	alts := expandBraces("src/{a,b}/{x,y,z}.{go,md}")
	var checked []string
	starts := globStarts(dir, alts, func(p string, children map[string][]string) bool {
		checked = append(checked, p)
		return searchLimit{}.walkEnters(p, children)
	})
	src := filepath.Join(dir, "src")
	if len(checked) != 2 || checked[0] != dir || checked[1] != src {
		t.Fatalf("expected one prefix check each for root and src, got %v", checked)
	}
	if len(starts) != 2 || starts[0] != filepath.Join(src, "a") || starts[1] != filepath.Join(src, "b") {
		t.Fatalf("wrong walk starts: %v", starts)
	}
}

// The serial walks fs_search.go ran before the parallel grep and the
// prefix-started glob, kept as the reference for their output.

func serialGlobDirSearch(root, pattern, order string, limit searchLimit) (out string, partial bool, err error) {
	root = expandHome(root)
	if !globOK(pattern) {
		return "", false, fmt.Errorf("invalid pattern")
	}
	type hit struct {
		path string
		mod  int64
	}
	var matches []hit
	pat := filepath.ToSlash(pattern)
	err = filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if limit.reached() {
			return errSearchStopped
		}
		if err != nil {
			return walkError(root, p, err)
		}
		if d.Name() == "." || d.Name() == ".." {
			return nil
		}
		if skipSearchDir(root, p, d) {
			return filepath.SkipDir
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return nil
		}
		relSlash := filepath.ToSlash(rel)
		if d.IsDir() {
			return nil
		}
		ok, matchErr := matchAny(pat, relSlash)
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
	})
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

func serialGrepDirWalk(root, pattern, include string, maxMatches int, opt grepOpts) (string, error) {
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
	// A plain file name (no wildcards) that sits directly in root means
	// "search that file", the same rule the Linux path applies.
	if include != "" && !strings.ContainsAny(include, "*?[]{}") {
		candidate := filepath.Join(root, filepath.FromSlash(strings.ReplaceAll(include, `\`, "/")))
		if rel, err := filepath.Rel(root, candidate); err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
			return "", fmt.Errorf("include must stay inside the searched path; use a glob like *.py")
		}
		if info, err := os.Stat(candidate); err == nil && info.Mode().IsRegular() {
			root, include = candidate, ""
		}
	}
	if include != "" {
		if _, err := pathMatch(include, ""); err != nil {
			return "", err
		}
	}
	rootClean := filepath.Clean(root)
	var b strings.Builder
	n := 0
	walkErr := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if opt.limit.reached() {
			return errSearchStopped
		}
		if err != nil {
			return walkError(root, p, err)
		}
		if d.IsDir() {
			if skipSearchDir(root, p, d) {
				return filepath.SkipDir
			}
			return nil
		}
		// Links are not followed during a walk (rg does the same), but a
		// symlink named as the search root itself is searched.
		isRoot := filepath.Clean(p) == rootClean
		if d.Type()&os.ModeSymlink != 0 && !isRoot {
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
			ok, err := matchAny(include, filepath.ToSlash(rel))
			if err != nil {
				return err
			}
			if !ok {
				return nil
			}
		}
		info, err := d.Info()
		if isRoot {
			info, err = os.Stat(p)
		}
		if err != nil || !info.Mode().IsRegular() {
			return nil
		}
		// Only an unfiltered directory walk skips large files. A file named
		// as root or selected by include is searched up to the edit ceiling
		// (a RAM guard), matching the Linux rg path.
		limit := int64(1 << 20)
		if include != "" || isRoot {
			limit = editFileMax
		}
		if info.Size() > limit {
			return nil
		}
		data, err := os.ReadFile(p)
		if err != nil {
			return nil
		}
		if data = decodeUTF16(data, nil); !utf8.Valid(data) {
			return nil
		}
		lines := strings.Split(string(data), "\n")
		if lines[len(lines)-1] == "" {
			lines = lines[:len(lines)-1]
		}
		switch opt.mode {
		case "files", "count":
			c := 0
			for _, line := range lines {
				if re.MatchString(strings.TrimSuffix(line, "\r")) {
					c++
					if opt.mode == "files" {
						break
					}
				}
			}
			if c > 0 {
				if opt.mode == "files" {
					fmt.Fprintf(&b, "%s\n", p)
				} else {
					fmt.Fprintf(&b, "%s:%d\n", p, c)
				}
				n++
			}
			if n >= maxMatches || b.Len() >= 65536 {
				return io.EOF
			}
			return nil
		}
		lastPrinted := -1
		for i, line := range lines {
			if !re.MatchString(strings.TrimSuffix(line, "\r")) {
				continue
			}
			lo, hi := i-opt.context, i+opt.context
			if lo < 0 {
				lo = 0
			}
			if hi >= len(lines) {
				hi = len(lines) - 1
			}
			if lastPrinted >= 0 && lo > lastPrinted+1 && opt.context > 0 {
				b.WriteString("--\n")
			}
			if lo <= lastPrinted {
				lo = lastPrinted + 1
			}
			for k := lo; k <= hi; k++ {
				sep := "-"
				if k == i || (k > i && re.MatchString(strings.TrimSuffix(lines[k], "\r"))) {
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
			n++
			if n >= maxMatches || b.Len() >= 65536 {
				return io.EOF
			}
		}
		return nil
	})
	if walkErr == errSearchStopped {
		return b.String(), errSearchStopped
	}
	if walkErr != nil && walkErr != io.EOF {
		return "", walkErr
	}
	return b.String(), nil
}

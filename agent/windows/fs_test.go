package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestExpandHome(t *testing.T) {
	home := userHome()
	if expandHome("") != home || expandHome("~") != home || expandHome("$HOME") != home {
		t.Fatalf("home %q vs %q", expandHome("~"), home)
	}
	slash := expandHome("~/src")
	if !strings.HasSuffix(slash, "src") {
		t.Fatalf("~/src -> %q", slash)
	}
	if expandHome("/abs") != "/abs" {
		t.Fatal("abs")
	}
}

func TestReplaceAndBrowse(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "a.txt")
	if err := os.WriteFile(path, []byte("one two one"), 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := replaceFile(path, "one", "x", false); err == nil {
		t.Fatal("expected not unique")
	}
	msg, err := replaceFile(path, "one", "x", true)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(msg, "2") {
		t.Fatalf("msg %q", msg)
	}
	body, _ := os.ReadFile(path)
	if string(body) != "x two x" {
		t.Fatalf("body %q", body)
	}
	js, err := browseDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var br browseResult
	if err := json.Unmarshal([]byte(js), &br); err != nil {
		t.Fatal(err)
	}
	if br.Path == "" || br.Home == "" {
		t.Fatalf("browse %+v", br)
	}
	found := false
	for _, e := range br.Entries {
		if e.Name == "a.txt" && e.Kind == "file" {
			found = true
		}
	}
	if !found {
		t.Fatalf("entries %+v", br.Entries)
	}
}

func TestGlobOK(t *testing.T) {
	if globOK("") || globOK("/etc") || globOK("..") || globOK("../x") {
		t.Fatal("rejected patterns accepted")
	}
	if !globOK("*.go") || !globOK(`src\*.c`) || !globOK("**/*.md") {
		t.Fatal("valid patterns rejected")
	}
}

func TestGrepAndRead(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "n.txt")
	os.WriteFile(p, []byte("alpha\nbeta\nalpha\n"), 0644)
	out, err := grepDir(dir, "alpha")
	if err != nil || strings.Count(out, "alpha") != 2 {
		t.Fatalf("grep %q %v", out, err)
	}
	s, err := readFileSlice(p, 2, 1)
	if err != nil || strings.TrimSpace(s) != "beta" {
		t.Fatalf("read %q %v", s, err)
	}
}

func TestGrepReadsUTF16Logs(t *testing.T) {
	dir := t.TempDir()
	le := []byte{0xff, 0xfe}
	for _, r := range "build ok\r\nerror: boom\r\n" {
		le = append(le, byte(r), 0)
	}
	os.WriteFile(filepath.Join(dir, "test.log"), le, 0644)
	out, err := grepDir(dir, "error: boom")
	if err != nil || !strings.Contains(out, "test.log") {
		t.Fatalf("grep %q %v", out, err)
	}
}

func TestGrepSkipsVendorDirs(t *testing.T) {
	dir := t.TempDir()
	os.Mkdir(filepath.Join(dir, "node_modules"), 0755)
	os.WriteFile(filepath.Join(dir, "node_modules", "x.js"), []byte("alpha\n"), 0644)
	os.WriteFile(filepath.Join(dir, "app.js"), []byte("alpha\n"), 0644)
	out, err := grepDir(dir, "alpha")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(out, "node_modules") {
		t.Fatalf("walked node_modules: %q", out)
	}
	if !strings.Contains(out, "app.js") {
		t.Fatalf("missed app.js: %q", out)
	}
}

func TestReplaceCRLFRepair(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "crlf.txt")
	if err := os.WriteFile(path, []byte("alpha\r\nbeta\r\n"), 0644); err != nil {
		t.Fatal(err)
	}
	// read_file hides carriage returns, so LF-only old_string must still work.
	if _, err := replaceFile(path, "alpha\nbeta\n", "one\ntwo\n", false); err != nil {
		t.Fatal(err)
	}
	body, _ := os.ReadFile(path)
	if string(body) != "one\r\ntwo\r\n" {
		t.Fatalf("body %q", body)
	}
	// An old_string that already carries CR is used verbatim.
	if _, err := replaceFile(path, "one\r\ntwo", "x\r\ny", false); err != nil {
		t.Fatal(err)
	}
	body, _ = os.ReadFile(path)
	if string(body) != "x\r\ny\r\n" {
		t.Fatalf("body %q", body)
	}
}

func TestReplaceMixedLineEndings(t *testing.T) {
	// An LF edit into a CRLF file leaves mixed endings; a later multi-line
	// old_string across both must still match (read_file shows neither).
	text := "a\r\nb\nc\r\nd\n"
	cases := []struct{ old, new, want string }{
		{"a\nb\nc", "x\ny", "x\r\ny\r\nd\n"},
		{"b", "p\nq", "a\r\np\nq\nc\r\nd\n"},
		{"c", "p\nq", "a\r\nb\np\r\nq\r\nd\n"},
	}
	for _, c := range cases {
		got, n, err := applyEdit(text, fileEdit{c.old, c.new, false})
		if err != nil || n != 1 || got != c.want {
			t.Fatalf("%q -> %q, %d, %v; want %q", c.old, got, n, err, c.want)
		}
	}
	if _, _, err := applyEdit("a\r\nb\na\nb\r\n", fileEdit{"a\nb", "x", false}); err == nil || !strings.Contains(err.Error(), "not unique (2") {
		t.Fatalf("err %v", err)
	}
	got, n, err := applyEdit("a\r\nb\na\nb\r\n", fileEdit{"a\nb", "x\ny", true})
	if err != nil || n != 2 || got != "x\r\ny\nx\ny\r\n" {
		t.Fatalf("all: %q %d %v", got, n, err)
	}
}

func TestReplaceOverlappingNotUnique(t *testing.T) {
	// Overlapping occurrences are ambiguous too (as on the server).
	cases := []struct{ text, old string }{
		{"}\n}\n}\n", "}\n}\n"},
		{"}\r\n}\r\n}\r\n", "}\n}\n"},
		{"aaa", "aa"},
	}
	for _, c := range cases {
		if _, _, err := applyEdit(c.text, fileEdit{c.old, "x", false}); err == nil || !strings.Contains(err.Error(), "not unique (2") {
			t.Fatalf("%q in %q: err %v", c.old, c.text, err)
		}
	}
	// replace_all keeps non-overlapping, left-to-right semantics.
	got, n, err := applyEdit("aaa", fileEdit{"aa", "x", true})
	if err != nil || n != 1 || got != "xa" {
		t.Fatalf("all: %q %d %v", got, n, err)
	}
}

// An old_string that starts with a line break matches a CRLF once, at its
// CR, not a second time at its LF.
func TestReplaceCRLFLeadingNewlineIsUnique(t *testing.T) {
	got, n, err := applyEdit("a\r\nb\r\n", fileEdit{"\nb", "\nc", false})
	if err != nil || n != 1 || got != "a\r\nc\r\n" {
		t.Fatalf("%q %d %v", got, n, err)
	}
}

func TestReplaceTooLargeNamesLimit(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "big.txt")
	if err := os.WriteFile(path, []byte(strings.Repeat("x", editFileMax+1)), 0644); err != nil {
		t.Fatal(err)
	}
	_, err := replaceFile(path, "x", "y", false)
	if err == nil || !strings.Contains(err.Error(), "file too large to edit") {
		t.Fatalf("err %v", err)
	}
	// A file inside the edit ceiling is editable.
	path2 := filepath.Join(dir, "mid.txt")
	if err := os.WriteFile(path2, []byte("y"+strings.Repeat("x", 400000)), 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := replaceFile(path2, "y"+strings.Repeat("x", 399999), "z", false); err != nil {
		t.Fatal(err)
	}
	body, _ := os.ReadFile(path2)
	if string(body) != "zx" {
		t.Fatalf("body %q", body)
	}
}

func TestListDirMarksDirectories(t *testing.T) {
	dir := t.TempDir()
	os.Mkdir(filepath.Join(dir, "src"), 0755)
	os.WriteFile(filepath.Join(dir, "main.py"), []byte("x\n"), 0644)
	out, err := listDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out, "src/") {
		t.Fatalf("missing dir marker: %q", out)
	}
	if !strings.Contains(out, "main.py") {
		t.Fatalf("missing file: %q", out)
	}
}

func TestWalkErrorSkipsUnreadableEntriesBelowTheRoot(t *testing.T) {
	root := t.TempDir()
	if err := walkError(root, filepath.Join(root, "locked"), os.ErrPermission); err != nil {
		t.Fatalf("an unreadable subdirectory must be skipped, got %v", err)
	}
	if err := walkError(root, root, os.ErrPermission); err == nil {
		t.Fatal("an unreadable search root must fail the search")
	}
}

package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestNativeSearchHonorsIgnoreRulesAndOverride(t *testing.T) {
	root := writeTree(t, map[string]string{
		".git/HEAD":             "synthetic",
		".gitignore":            "# rules\n*.tmp\n/out/\n/exported/\n**/generated/\n",
		"out/skip.go":           "match",
		"exported/skip.go":      "match",
		"src/.gitignore":        "!keep.tmp\n/local.go\n",
		"src/keep.tmp":          "match",
		"src/skip.tmp":          "match",
		"src/local.go":          "match",
		"src/sub/local.go":      "match",
		"src/generated/hide.go": "match",
		"node_modules/never.go": "match",
	})
	for _, op := range []string{"grep", "glob"} {
		for _, noIgnore := range []bool{false, true} {
			s := &session{}
			msg := map[string]any{"id": "search", "op": op, "path": root, "no_ignore": noIgnore, "pattern": "*.{go,tmp}"}
			if op == "grep" {
				msg["pattern"] = "match"
			}
			newJobHub().run(s, msg)
			if len(s.results) != 1 || !s.results[0].OK {
				t.Fatal(s.results)
			}
			out := filepath.ToSlash(s.results[0].Out)
			if !strings.Contains(out, "src/keep.tmp") || !strings.Contains(out, "src/sub/local.go") || strings.Contains(out, "never.go") || strings.Contains(out, "out/skip.go") {
				t.Fatalf("%s no_ignore=%v: %q", op, noIgnore, out)
			}
			for _, name := range []string{"src/skip.tmp", "src/local.go", "exported/skip.go", "generated/hide.go"} {
				if strings.Contains(out, name) != noIgnore {
					t.Fatalf("%s no_ignore=%v: %s in %q", op, noIgnore, name, out)
				}
			}
		}
	}
	if out, err := globDir(root, "src/generated/*.go"); err != nil || out != "" {
		t.Fatalf("literal start bypassed parent rules: %q %v", out, err)
	}
	if out, err := grepDir(filepath.Join(root, "src"), "match"); err != nil || strings.Contains(out, "skip.tmp") {
		t.Fatalf("subtree lost parent rules: %q %v", out, err)
	}
}

func TestNativeGrepReportsOversizedSelection(t *testing.T) {
	root := writeTree(t, map[string]string{"large.log": "needle"})
	file := filepath.Join(root, "large.log")
	if err := os.Truncate(file, editFileMax+1); err != nil {
		t.Fatal(err)
	}
	for _, tc := range [][2]string{{file, ""}, {root, "large.log"}, {root, "*.log"}} {
		if _, err := grepDirOptions(tc[0], "needle", tc[1], 10); err == nil || !strings.Contains(err.Error(), "file too large to search") {
			t.Fatalf("%v: %v", tc, err)
		}
	}
	if out, err := grepDir(root, "needle"); err != nil || out != "" {
		t.Fatalf("unfiltered walk must still skip large files: %q %v", out, err)
	}
}

func TestNativeGrepCountsOnlyRealLines(t *testing.T) {
	p := filepath.Join(t.TempDir(), "a")
	for _, tc := range []struct{ text, count, blank string }{
		{"", "", ""}, {"one", ":1\n", ""}, {"one\n", ":1\n", ""}, {"one\r\n", ":1\n", ""},
		{"\n", ":1\n", ":1:\n"}, {"one\n\n", ":2\n", ":2:\n"}, {"one\r\n\r\n", ":2\n", ":2:\n"},
	} {
		if err := os.WriteFile(p, []byte(tc.text), 0600); err != nil {
			t.Fatal(err)
		}
		count, err := grepDirMode(p, ".*", "", 10, grepOpts{mode: "count"})
		if err != nil || strings.TrimPrefix(count, p) != tc.count {
			t.Fatalf("%q: count %q %v", tc.text, count, err)
		}
		blank, err := grepDir(p, "^$")
		if err != nil || strings.TrimPrefix(blank, p) != tc.blank {
			t.Fatalf("%q: blank %q %v", tc.text, blank, err)
		}
	}
}

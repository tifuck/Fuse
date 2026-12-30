package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func fileJob(t *testing.T, path, op string, args map[string]any) jobRes {
	t.Helper()
	args["id"], args["op"], args["path"] = "file", op, path
	s := &session{}
	newJobHub().run(s, args)
	if len(s.results) != 1 || s.results[0].Truncated {
		t.Fatal("missing or truncated file result")
	}
	return s.results[0]
}

func filePayload(t *testing.T, res jobRes) map[string]any {
	t.Helper()
	var payload map[string]any
	if !res.OK || res.Exit != 0 || len(res.Out) > 262144 || json.Unmarshal([]byte(res.Out), &payload) != nil {
		t.Fatalf("bad file result: %s %s (%d bytes)", res.Err, res.Error, len(res.Out))
	}
	return payload
}

func TestReadFilePages(t *testing.T) {
	path := filepath.Join(t.TempDir(), "file")
	line := strings.Repeat(`"`, textPageMax-2) + "\r\n"
	if err := os.WriteFile(path, []byte("é\n"+line+"tail"), 0600); err != nil {
		t.Fatal(err)
	}
	first := filePayload(t, fileJob(t, path, "read", map[string]any{"page": true, "offset": 2}))
	cursor := float64(len(line) + 3)
	identity, _ := first["identity"].(string)
	if identity == "" || first["text"] != line || first["cursor"] != cursor || first["eof"] != false {
		t.Fatal("wrong first page")
	}
	next := map[string]any{"page": true, "offset": 3, "cursor": cursor, "identity": identity}
	last := filePayload(t, fileJob(t, path, "read", next))
	if last["identity"] != identity || last["text"] != "tail" || last["cursor"] != cursor+4 || last["eof"] != true {
		t.Fatal("wrong continuation")
	}
	for _, args := range []map[string]any{
		{"cursor": cursor}, {"identity": identity}, {"identity": identity, "cursor": nil},
		{"identity": identity, "cursor": 1}, {"identity": identity, "cursor": 3.5},
		{"identity": identity, "cursor": cursor + 5}, {"identity": identity, "cursor": textScanMax + 1},
	} {
		args["page"] = true
		if res := fileJob(t, path, "read", args); res.OK || res.Out != "" || !strings.Contains(res.Error, "cursor") {
			t.Fatal("accepted invalid cursor", args)
		}
	}
	if err := writeFileAtomic(path, "changed"); err != nil {
		t.Fatal(err)
	}
	if res := fileJob(t, path, "read", next); res.OK || res.Out != "" || !strings.Contains(res.Error, "changed") {
		t.Fatal("accepted stale cursor")
	}
}

func TestReadPageLimits(t *testing.T) {
	path := filepath.Join(t.TempDir(), "file")
	for content, want := range map[string]string{
		strings.Repeat("x", textPageMax+1): "read frame", "a\x00b": "not UTF-8", "a\xff": "not UTF-8",
	} {
		if err := os.WriteFile(path, []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
		if res := fileJob(t, path, "read", map[string]any{"page": true}); res.OK || !strings.Contains(res.Error, want) {
			t.Fatalf("expected %q, got %q", want, res.Error)
		}
	}
	if res := fileJob(t, filepath.Dir(path), "read", map[string]any{"page": true}); res.OK || !strings.Contains(res.Error, "regular file") {
		t.Fatal("directory accepted")
	}
	if err := writeFileAtomic(path, "one\ntwo\n"); err != nil {
		t.Fatal(err)
	}
	page := filePayload(t, fileJob(t, path, "read", map[string]any{"page": true, "limit": 1}))
	if page["text"] != "one\n" || page["cursor"] != float64(4) || page["eof"] != false {
		t.Fatal(page)
	}
	page = filePayload(t, fileJob(t, path, "read", map[string]any{"page": true, "limit": 1, "offset": 2}))
	if page["text"] != "two\n" || page["eof"] != true {
		t.Fatal(page)
	}
}

func TestGuardedMutations(t *testing.T) {
	path := filepath.Join(t.TempDir(), "file")
	write := map[string]any{"receipt": true, "content": "abc", "expected_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"}
	replace := map[string]any{"receipt": true, "old": "abc", "new": "d", "expected_sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}
	stale := func(op string, args map[string]any) {
		t.Helper()
		if r := fileJob(t, path, op, args); r.OK || !strings.Contains(r.Error, "changed during edit") {
			t.Fatalf("stale %s: %+v", op, r)
		}
	}
	stale("write", write)
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("guarded write created missing file")
	}
	if err := os.WriteFile(path, nil, 0600); err != nil {
		t.Fatal(err)
	}
	filePayload(t, fileJob(t, path, "write", write))
	stale("write", write)
	if r := filePayload(t, fileJob(t, path, "replace", replace)); r["sample"] != "d" {
		t.Fatal(r)
	}
	if err := os.WriteFile(path, []byte("extra\nabc"), 0600); err != nil {
		t.Fatal(err)
	}
	stale("replace", replace)
	if data, err := os.ReadFile(path); err != nil || string(data) != "extra\nabc" {
		t.Fatal("concurrent change lost")
	}
}

func TestMutationReceipts(t *testing.T) {
	path := filepath.Join(t.TempDir(), "new", "file")
	write := func(content string) map[string]any {
		return filePayload(t, fileJob(t, path, "write", map[string]any{"receipt": true, "content": content}))
	}
	if r := write("é"); r["existed"] != false || r["old_size"] != float64(0) {
		t.Fatal(r)
	}
	if r := write("a\r\na\r\n"); r["existed"] != true || r["old_size"] != float64(2) {
		t.Fatal(r)
	}
	edits := []any{
		map[string]any{"old_string": "a", "new_string": "x\ny", "replace_all": true},
		map[string]any{"old_string": "x\ny\nx", "new_string": "z"},
	}
	args := map[string]any{"receipt": true, "edits": edits}
	if r := filePayload(t, fileJob(t, path, "replace", args)); r["count"] != float64(3) || r["sample"] != "z\r\ny\r\n" {
		t.Fatal(r)
	}
	if res := fileJob(t, path, "replace", args); res.OK || res.Out != "" {
		t.Fatal("receipt on failed edit")
	}
	for text, sample := range map[string]string{
		strings.Repeat("a\n", 2001):              strings.Repeat("b\n", 2000),
		"a\n" + strings.Repeat("x", textPageMax): "",
		"a" + strings.Repeat(`"`, 40000):         "b" + strings.Repeat(`"`, 40000),
	} {
		write(text)
		r := filePayload(t, fileJob(t, path, "replace", map[string]any{"receipt": true, "old": "a", "new": "b", "replace_all": true}))
		if r["sample"] != sample {
			t.Fatal("wrong sample boundary")
		}
	}
	if res := fileJob(t, path, "write", map[string]any{"content": "old"}); res.Out != "wrote" {
		t.Fatal(res)
	}
	if res := fileJob(t, path, "replace", map[string]any{"old": "old", "new": "new"}); res.Out != "1 replacement(s)" {
		t.Fatal(res)
	}
	if res := fileJob(t, path, "read", map[string]any{}); res.Out != "new" {
		t.Fatal(res)
	}
}

//go:build !windows

package main

import (
	"os"
	"path/filepath"
	"syscall"
	"testing"
)

// A privileged connector's write and copy keep the replaced file's owner,
// group and mode.
func TestReplacementKeepsOwner(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Skip("giving a file another owner needs root")
	}
	defer xferAbortAll(nil)
	path := filepath.Join(t.TempDir(), "owned")
	check := func(how string) {
		t.Helper()
		st, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		sys := st.Sys().(*syscall.Stat_t)
		if sys.Uid != 4242 || sys.Gid != 4343 || st.Mode().Perm() != 0640 {
			t.Fatalf("%s: owner %d:%d mode %v", how, sys.Uid, sys.Gid, st.Mode().Perm())
		}
	}
	if err := os.WriteFile(path, []byte("old"), 0640); err != nil {
		t.Fatal(err)
	}
	if err := os.Chown(path, 4242, 4343); err != nil {
		t.Fatal(err)
	}
	if err := writeFileAtomic(path, "new"); err != nil {
		t.Fatal(err)
	}
	check("write")
	xferOK(t, "open", xferID, map[string]any{"path": path, "size": 1})
	xferOK(t, "chunk", xferID, xferChunkArgs(0, []byte("c")))
	xferOK(t, "commit", xferID, nil)
	check("copy")
}

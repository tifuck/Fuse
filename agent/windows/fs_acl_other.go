//go:build !windows

package main

import (
	"os"
	"path/filepath"
	"syscall"
)

// pinnedDir is a plain folder off Windows: the mode bits guard it. hold
// opens it as an os.Root for a caller whose later steps must all act on
// that one directory (write_binary), as the C connector's dirfd does.
type pinnedDir struct {
	dir  string
	root *os.Root
}

func pinDir(dir string) (*pinnedDir, error) { return &pinnedDir{dir: dir}, nil }

func (p *pinnedDir) hold() (err error) {
	p.root, err = os.OpenRoot(p.dir)
	return err
}

func (p *pinnedDir) release() {
	if p.root != nil {
		p.root.Close()
	}
}

func (p *pinnedDir) inDir(f *os.File) error { return nil }

func (p *pinnedDir) createTemp() (*os.File, error) { return os.CreateTemp(p.dir, ".fuse-*.tmp") }

func (p *pinnedDir) rename(f *os.File, name string) error {
	if p.root != nil {
		return p.root.Rename(filepath.Base(f.Name()), name)
	}
	return os.Rename(f.Name(), filepath.Join(p.dir, name))
}

// create, lstat and remove act on a name inside a held folder.
func (p *pinnedDir) create(name string) (*os.File, error) {
	return p.root.OpenFile(name, os.O_RDWR|os.O_CREATE|os.O_EXCL, 0600)
}

func (p *pinnedDir) lstat(name string) (os.FileInfo, error) { return p.root.Lstat(name) }

func (p *pinnedDir) remove(name string) error { return p.root.Remove(name) }

// copyFileSecurity is a no-op off Windows: the mode bits copied by the
// atomic write already carry the original file's access.
func copyFileSecurity(src string, dst *os.File) error { return nil }

// keepOwner gives f the owner of the file it replaces where permitted
// (root); an unprivileged connector cannot, and that is not an error.
func keepOwner(f *os.File, old os.FileInfo) {
	if st, ok := old.Sys().(*syscall.Stat_t); ok && (int(st.Uid) != os.Geteuid() || int(st.Gid) != os.Getegid()) {
		_ = f.Chown(int(st.Uid), int(st.Gid))
	}
}

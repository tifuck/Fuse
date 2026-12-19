package main

import (
	"bufio"
	"os"
	slashpath "path"
	"path/filepath"
	"runtime"
	"strings"
)

// Each native walk reads a directory's .gitignore at most once. Look up
// parents lazily: a glob may start several directories below the root.
type ignoreWalk struct {
	base string
	dirs map[string]*ignoreDir
}

type ignoreDir struct {
	parent  *ignoreDir
	dir     string
	exclude bool
	rules   []ignoreRule
}

type ignoreRule struct {
	pattern string
	negate  bool
	dirOnly bool
	rooted  bool
}

func newIgnoreWalk(root string, noIgnore bool) *ignoreWalk {
	if noIgnore {
		return nil
	}
	base, err := filepath.Abs(root)
	if err != nil {
		return nil
	}
	// A search scoped to a subtree still inherits its repository's rules.
	for p := base; ; p = filepath.Dir(p) {
		if _, err := os.Lstat(filepath.Join(p, ".git")); err == nil {
			base = p
			break
		}
		if filepath.Dir(p) == p {
			break
		}
	}
	return &ignoreWalk{base: base, dirs: make(map[string]*ignoreDir)}
}

func (w *ignoreWalk) ignored(path string, dir bool) bool {
	if w == nil {
		return false
	}
	abs, err := filepath.Abs(path)
	if err != nil || abs == w.base {
		return false
	}
	return w.rules(filepath.Dir(abs)).ignores(abs, dir)
}

func (w *ignoreWalk) rules(dir string) *ignoreDir {
	if cached := w.dirs[dir]; cached != nil {
		return cached
	}
	d := &ignoreDir{dir: dir}
	w.dirs[dir] = d
	if parent := filepath.Dir(dir); dir != w.base && parent != dir {
		d.parent = w.rules(parent)
		if d.parent.ignores(dir, true) {
			d.exclude = true
			return d
		}
	}
	name := filepath.Join(dir, ".gitignore")
	if st, err := os.Lstat(name); err != nil || !st.Mode().IsRegular() || st.Size() > 10<<20 {
		return d
	}
	f, err := os.Open(name)
	if err != nil {
		return d
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimPrefix(sc.Text(), "\ufeff")
		for strings.HasSuffix(line, " ") && !strings.HasSuffix(line, `\ `) {
			line = strings.TrimSuffix(line, " ")
		}
		if line == "" || line[0] == '#' {
			continue
		}
		pat, negate := strings.CutPrefix(line, "!")
		pat, dirOnly := strings.CutSuffix(pat, "/")
		rooted := strings.Contains(pat, "/")
		pat = strings.TrimPrefix(pat, "/")
		if runtime.GOOS == "windows" {
			pat = strings.ToLower(pat)
		}
		// Git uses [!a] for a negated class, path.Match uses [^a].
		pat = strings.ReplaceAll(pat, "[!", "[^")
		if pat != "" {
			d.rules = append(d.rules, ignoreRule{pat, negate, dirOnly, rooted})
		}
	}
	return d
}

// Last match wins, starting with the closest file. A child cannot be
// re-included once its parent directory was pruned.
func (d *ignoreDir) ignores(path string, dir bool) bool {
	for ; d != nil; d = d.parent {
		if d.exclude {
			return true
		}
		if len(d.rules) == 0 {
			continue
		}
		rel, err := filepath.Rel(d.dir, path)
		if err != nil {
			continue
		}
		rel = filepath.ToSlash(rel)
		if runtime.GOOS == "windows" {
			rel = strings.ToLower(rel)
		}
		for i := len(d.rules) - 1; i >= 0; i-- {
			r := d.rules[i]
			if r.dirOnly && !dir {
				continue
			}
			var ok bool
			if r.rooted {
				ok, _ = matchSegments(r.pattern, rel, true)
			} else {
				ok, _ = slashpath.Match(r.pattern, slashpath.Base(rel))
			}
			if ok {
				return !r.negate
			}
		}
	}
	return false
}

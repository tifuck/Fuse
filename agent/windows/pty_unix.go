//go:build !windows

package main

import (
	"errors"
	"log"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

const (
	ptyKillMS  = 2000 // cancel: SIGHUP to the shell's group, SIGKILL this long after
	ptyQuietMS = 100  // after the shell exits, output this quiet means done
)

// One login shell, as the Linux connector (pty.c): the server offers no
// choice off Windows.
func ptyHello(hello map[string]any) {
	hello["caps"] = []string{"pty"}
}

// loginShell is the user's shell; a service account's nologin or false would
// end the terminal at once.
func loginShell() string {
	sh := os.Getenv("SHELL")
	base := filepath.Base(sh)
	if !filepath.IsAbs(sh) || base == "nologin" || base == "false" || unix.Access(sh, unix.X_OK) != nil {
		return "/bin/sh"
	}
	return sh
}

// ptyEnv is the agent's environment plus the terminal's (pty.c's set).
func ptyEnv(shell, home string) []string {
	set := map[string]string{"TERM": "xterm-256color", "COLORTERM": "truecolor", "HOME": home, "SHELL": shell}
	if u, err := user.Current(); err == nil && u.Username != "" {
		set["USER"], set["LOGNAME"] = u.Username, u.Username
	}
	if os.Getenv("LANG") == "" {
		set["LANG"] = "C.UTF-8"
		if runtime.GOOS == "darwin" {
			set["LANG"] = "en_US.UTF-8" // macOS has no C.UTF-8
		}
	}
	if os.Getenv("PATH") == "" {
		set["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
	}
	var env []string
	for _, kv := range os.Environ() {
		if k, _, _ := strings.Cut(kv, "="); set[k] == "" {
			env = append(env, kv)
		}
	}
	for k, v := range set {
		env = append(env, k+"="+v)
	}
	return env
}

func setWinsize(master *os.File, cols, rows int) {
	// Through SyscallConn: Fd() would put the master back in blocking mode,
	// and Close could then no longer end a pending Read.
	if rc, err := master.SyscallConn(); err == nil {
		rc.Control(func(fd uintptr) {
			_ = unix.IoctlSetWinsize(int(fd), unix.TIOCSWINSZ, &unix.Winsize{Row: uint16(rows), Col: uint16(cols)})
		})
	}
}

// startPTY runs shell as a login shell, session leader on a fresh terminal.
// Every fd is close-on-exec, so a command another job forks meanwhile never
// inherits the terminal (the master would never see EOF).
func startPTY(shell, dir, home string, cols, rows int) (*os.File, *exec.Cmd, error) {
	mfd, name, err := openPTY()
	if err != nil {
		return nil, nil, err
	}
	sfd, err := unix.Open(name, unix.O_RDWR|unix.O_NOCTTY|unix.O_CLOEXEC, 0)
	if err != nil {
		unix.Close(mfd)
		return nil, nil, err
	}
	slave := os.NewFile(uintptr(sfd), name)
	defer slave.Close()
	if t, err := unix.IoctlGetTermios(sfd, ioctlGetTermios); err == nil {
		t.Iflag |= unix.IUTF8 // line editing erases whole UTF-8 characters
		_ = unix.IoctlSetTermios(sfd, ioctlSetTermios, t)
	}
	// Non-blocking before os.NewFile, so the master joins the poller and
	// Close ends a Read still waiting on it.
	if err := unix.SetNonblock(mfd, true); err != nil {
		unix.Close(mfd)
		return nil, nil, err
	}
	master := os.NewFile(uintptr(mfd), "/dev/ptmx")
	setWinsize(master, cols, rows)
	cmd := exec.Command(shell)
	cmd.Args = []string{"-" + filepath.Base(shell)} // a login shell, like sshd starts
	cmd.Dir = dir
	cmd.Env = ptyEnv(shell, home)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true, Setctty: true, Ctty: 0}
	if err := cmd.Start(); err != nil {
		master.Close()
		return nil, nil, err
	}
	return master, cmd, nil
}

// ptyOpen runs the pty_open op from spawn to its res: pty_ok once the shell
// runs, then the res with its exit code when it exits or is cancelled.
func (s *session) ptyOpen(id string, msg map[string]any, cancel <-chan struct{}) {
	if !ptyIDOK(id) {
		s.sendRes(id, false, 1, "", "", "invalid terminal id")
		return
	}
	cols := ptyClampDim(jsonInt(msg, "cols", 80), 80)
	rows := ptyClampDim(jsonInt(msg, "rows", 24), 24)
	home := userHome()
	dir := home
	if want := jsonStr(msg, "cwd", ""); want != "" && isDir(expandHome(want)) {
		dir = expandHome(want)
	}
	p, why := s.ptys.open(id, cols, rows)
	if p == nil {
		s.sendRes(id, false, 1, "", "", why)
		return
	}
	shell := loginShell()
	master, cmd, err := startPTY(shell, dir, home, cols, rows)
	if err != nil {
		s.ptys.close(p)
		s.sendRes(id, false, 1, "", "", "could not start "+filepath.Base(shell)+": "+err.Error())
		return
	}
	s.ptys.setOK(p, map[string]any{"v": 1, "t": "pty_ok", "id": id, "shell": shell, "pid": cmd.Process.Pid})
	code, reaped := s.ptyPump(p, master, cmd, cancel)
	s.ptyDone(p, id, code, reaped)
}

// ptyPump moves bytes until the shell has exited and its output is taken,
// then closes the master, which hangs up whatever else still runs on the
// terminal. reaped is false when a killed shell never died.
func (s *session) ptyPump(p *ptySlot, master *os.File, cmd *exec.Cmd, cancel <-chan struct{}) (code int, reaped bool) {
	h := s.ptys
	readDone := make(chan struct{})
	go func() {
		defer close(readDone)
		buf := make([]byte, ptyFrameMax)
		for {
			// Closing: read on and discard until the master is closed.
			want := h.waitRoom(p)
			if want < 0 {
				want = len(buf)
			}
			n, err := master.Read(buf[:want])
			if n > 0 {
				h.putOut(p, buf[:n])
			}
			if err != nil {
				return // EIO: no terminal fd left open
			}
		}
	}()
	go func() {
		for {
			b, ok := h.takeInput(p)
			if !ok {
				return
			}
			if _, err := master.Write(b); err != nil {
				return
			}
		}
	}()
	exited := make(chan struct{})
	var waitErr error
	go func() {
		waitErr = cmd.Wait()
		close(exited)
	}()
	pid := cmd.Process.Pid
	eof := readDone
	var exitAt, cancelAt time.Time
	done, cancelled, killed, gotEOF := false, false, false, false
	for {
		var timer <-chan time.Time
		if done {
			timer = time.After(50 * time.Millisecond)
		} else if cancelled {
			timer = time.After(time.Second)
		}
		select {
		case <-cancel:
			cancel = nil
			cancelled, cancelAt = true, time.Now()
			_ = syscall.Kill(-pid, syscall.SIGHUP)
		case <-exited:
			exited = nil
			done, exitAt = true, time.Now()
		case <-eof:
			eof, gotEOF = nil, true
		case <-p.wake:
			if cols, rows, ok := h.takeResize(p); ok {
				setWinsize(master, cols, rows)
			}
		case <-timer:
		}
		now := time.Now()
		// Exited: read on until EOF or the terminal is quiet (the last bytes
		// may still be on their way), but never wait long on a background
		// process that still holds it.
		if done && (gotEOF || h.quiet(p, exitAt, ptyQuietMS*time.Millisecond) || now.Sub(exitAt) >= 10*time.Second) {
			break
		}
		if cancelled && !done && !killed && now.Sub(cancelAt) >= ptyKillMS*time.Millisecond {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
			killed = true
		}
		if cancelled && !done && now.Sub(cancelAt) >= (ptyKillMS+10000)*time.Millisecond {
			log.Printf("fuse-agent: terminal shell %d unkillable after SIGKILL; abandoning", pid)
			h.setClosing(p)
			master.Close()
			return 0, false
		}
	}
	h.setClosing(p)
	master.Close()
	select {
	case <-readDone:
	case <-time.After(10 * time.Second):
		log.Printf("fuse-agent: terminal %s reader did not stop", p.id)
	}
	var ee *exec.ExitError
	if errors.As(waitErr, &ee) {
		if ws, ok := ee.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			return 128 + int(ws.Signal()), true
		}
		return ee.ExitCode(), true
	}
	if waitErr != nil {
		return 1, true
	}
	return 0, true
}

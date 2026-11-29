//go:build !windows

package main

import (
	"errors"
	"fmt"
	"log"
	"os"
	"os/exec"
	"syscall"
	"time"
)

// runExec runs cmd in bash as the Linux connector does (exec.c): its own
// process group, so a timeout or cancel kills the whole tree. The last
// result is true when output a background process kept open past the
// shell's exit was abandoned, so the result may be missing some.
func runExec(cwd, cmd string, timeoutMS int, cancel <-chan struct{}, setKill func(func()), onOut, onErr func([]byte), env []string) (string, string, int, error, bool, bool, bool) {
	if timeoutMS <= 0 {
		timeoutMS = 30000
	}
	started := time.Now()
	if _, err := os.Stat(cwd); err != nil {
		return "", fmt.Sprintf("fuse-agent: chdir %s: %v\n", cwd, err), 127, nil, false, true, false
	}
	c := exec.Command("/bin/bash", "--noprofile", "--norc", "-c", cmd)
	c.Dir = cwd
	if len(env) > 0 {
		c.Env = append(os.Environ(), env...)
	}
	c.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	// Our own pipes and copies (pipeCopy), as on Windows: runExec decides
	// when to stop waiting for output, not exec's WaitDelay. Stdin stays
	// /dev/null.
	or, ow, err := os.Pipe()
	if err != nil {
		return "", "", 1, err, false, true, false
	}
	er, ew, err := os.Pipe()
	if err != nil {
		or.Close()
		ow.Close()
		return "", "", 1, err, false, true, false
	}
	c.Stdout, c.Stderr = ow, ew
	err = c.Start()
	ow.Close()
	ew.Close()
	if err != nil {
		or.Close()
		er.Close()
		return "", "", 1, err, false, true, false
	}
	o := newExecOutput(onOut, onErr)
	outCopy, errCopy := startCopy(or, o.out), startCopy(er, o.err)
	pid := c.Process.Pid
	kill := func() { _ = syscall.Kill(-pid, syscall.SIGKILL) }
	if setKill != nil {
		setKill(kill)
	}
	done := make(chan error, 1)
	go func() { done <- c.Wait() }()
	timer := time.NewTimer(time.Duration(timeoutMS) * time.Millisecond)
	defer timer.Stop()
	var waitErr error
	timedOut, killed, reaped := false, false, true
	select {
	case <-cancel:
		kill()
		killed = true
	case <-timer.C:
		kill()
		killed, timedOut = true, true
	case waitErr = <-done:
	}
	if killed {
		// SIGKILL is not enough for a D-state child (NFS hang, ptrace):
		// never let it hold this job forever.
		select {
		case waitErr = <-done:
		case <-time.After(10 * time.Second):
			log.Printf("fuse-agent: child %d unkillable after SIGKILL; abandoning", pid)
			reaped = false
		}
	}
	// Output still queued for the link is waited for (sendChunk gives up at
	// the same limit); a background process that holds the pipe open is cut
	// shortly after the shell exits.
	limit := started.Add(time.Duration(timeoutMS)*time.Millisecond + 10*time.Second)
	cut := o.finish(outCopy, errCopy, limit)
	code := 0
	var ee *exec.ExitError
	if !reaped {
		code = -1
	} else if errors.As(waitErr, &ee) {
		code = ee.ExitCode()
		// Shell convention 128+N: an OOM kill (137) or SIGSEGV (139) must not
		// read as an ordinary exit 1, and a signal the agent did not send is
		// told, not left as a bare exit code.
		if ws, ok := ee.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			code = 128 + int(ws.Signal())
			if !killed {
				o.stderr.WriteString(fmt.Sprintf("\n[killed by signal %d]\n", int(ws.Signal())))
			}
		}
	} else if waitErr != nil {
		code = 1
	}
	return o.stdout.String(), o.stderr.String(), code, nil, timedOut, reaped, cut
}

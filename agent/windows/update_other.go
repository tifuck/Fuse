//go:build !windows

package main

import (
	"os"
	"syscall"
)

// A foreground pairing has already spent its single-use code. Resume from
// the saved config; a token-only run may have no saved profile at all.
func relaunchArgs(self, cfgPath string, args []string) ([]string, error) {
	_, cfg, headless, err := parseArgs(args)
	if err != nil {
		return nil, err
	}
	if cfg.Code == "" {
		return append([]string{self}, args...), nil
	}
	argv := []string{self, "run", "--config", cfgPath}
	if headless {
		argv = append(argv, "--headless")
	}
	return argv, nil
}

// POSIX has no delayed move/start script: the rename onto the binary is
// atomic and the relaunch is a re-exec, so there is no helper lifetime to
// cover. The locked fd is accepted for signature parity; ownership still
// ends with this process.
func swapAndRelaunch(self, neu, cfgPath string, lock *os.File) error {
	argv, err := relaunchArgs(self, cfgPath, os.Args[1:])
	if err != nil {
		return err
	}
	if err := os.Rename(neu, self); err != nil {
		return err
	}
	// Exec replaces this process with the new binary; returning an error here
	// would make maybeUpdate resume job intake on the old code with the on-disk
	// binary already swapped.
	return syscall.Exec(self, argv, os.Environ())
}

// doSwap is the Windows helper subcommand; not reachable on POSIX.
func doSwap(args []string) int {
	_ = args
	return 1
}

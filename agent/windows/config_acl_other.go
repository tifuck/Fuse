//go:build !windows

package main

import "os"

// createSecretFile creates path exclusively, 0600 from the first byte: on
// POSIX the mode bits already restrict the config to the owning user.
func createSecretFile(path string, previous string) (*os.File, error) {
	return os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
}

// programDataDir and programFilesDir name the Windows folders for builds
// and tests off Windows, which have no known folders to ask.
func programDataDir() string { return envDir("PROGRAMDATA", `C:\ProgramData`) }

func programFilesDir() string { return envDir("PROGRAMFILES", `C:\Program Files`) }

func envDir(name, fallback string) string {
	if dir := os.Getenv(name); dir != "" {
		return dir
	}
	return fallback
}

//go:build !darwin

package main

import (
	"os"
	"path/filepath"
)

func defaultUserConfigPath() string {
	base := os.Getenv("APPDATA")
	if base == "" {
		base = filepath.Join(userHome(), "AppData", "Roaming")
	}
	return filepath.Join(base, "FuseAgent", "agent.conf")
}

func defaultUserBinPath() string {
	base := os.Getenv("LOCALAPPDATA")
	if base == "" {
		base = filepath.Join(userHome(), "AppData", "Local")
	}
	return filepath.Join(base, "FuseAgent", "fuse-agent.exe")
}

func defaultSystemConfigPath() string {
	return filepath.Join(programDataDir(), "FuseAgent", "agent.conf")
}

func defaultSystemBinPath() string {
	return filepath.Join(programFilesDir(), "FuseAgent", "fuse-agent.exe")
}

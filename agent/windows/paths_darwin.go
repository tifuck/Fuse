package main

import "path/filepath"

// A user install keeps its binary and token in the user's Library; a root
// install (sudo) is a system LaunchDaemon.
func defaultUserConfigPath() string {
	return filepath.Join(userHome(), "Library", "Application Support", "FuseAgent", "agent.conf")
}

func defaultUserBinPath() string {
	return filepath.Join(userHome(), "Library", "Application Support", "FuseAgent", "fuse-agent")
}

func defaultSystemConfigPath() string {
	return "/Library/Application Support/FuseAgent/agent.conf"
}

func defaultSystemBinPath() string {
	return "/Library/Application Support/FuseAgent/fuse-agent"
}

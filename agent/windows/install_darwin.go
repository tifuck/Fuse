package main

import (
	"fmt"
	"log"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

func attachParentConsole() {}

func hideConsole() {}

func isElevated() bool { return os.Geteuid() == 0 }

// launchd runs the connector itself: there is no service beside a tray.
func serviceInstalled() bool { return false }

func serviceRunning() bool { return false }

func disableAutostart() {}

// launchdJob is where the job lives: a LaunchDaemon for root, else a
// LaunchAgent in the user's login session, or their background session
// when nobody is logged in at the screen (installed over SSH).
func launchdJob(root bool) (plist, logPath string, domains []string) {
	if root {
		return "/Library/LaunchDaemons/" + launchdLabel + ".plist", "/Library/Logs/fuse-agent.log", []string{"system"}
	}
	home, uid := userHome(), strconv.Itoa(os.Getuid())
	return filepath.Join(home, "Library", "LaunchAgents", launchdLabel+".plist"),
		filepath.Join(home, "Library", "Logs", "fuse-agent.log"),
		[]string{"gui/" + uid, "user/" + uid}
}

func launchctl(args ...string) error {
	out, err := exec.Command("/bin/launchctl", args...).CombinedOutput()
	if err != nil {
		return fmt.Errorf("launchctl %s: %v: %s", strings.Join(args, " "), err, strings.TrimSpace(string(out)))
	}
	return nil
}

func launchdStop(domains []string) {
	for _, d := range domains {
		_ = launchctl("bootout", d+"/"+launchdLabel)
	}
}

// launchdStart (re)loads the job. bootout returns before the old process has
// gone, so bootstrap is retried for a few seconds.
func launchdStart(plist string, domains []string) error {
	launchdStop(domains)
	var err error
	for range 10 {
		for _, d := range domains {
			if err = launchctl("bootstrap", d, plist); err == nil {
				return nil
			}
		}
		time.Sleep(time.Second)
	}
	return err
}

func doInstall(cfg *agentConfig) int {
	if cfg.URL == "" {
		log.Printf("fuse-agent: install requires --url")
		return 1
	}
	root := isElevated()
	if root {
		fmt.Fprintln(os.Stderr, "fuse-agent: installing as root; the paired Fuse account will be able to run commands as root on this machine. Prefer an unprivileged user if the workload allows it.")
	}
	bin, conf, home := defaultUserBinPath(), defaultUserConfigPath(), userHome()
	if root {
		bin, conf, home = defaultSystemBinPath(), defaultSystemConfigPath(), "/var/root"
	}
	plist, logPath, domains := launchdJob(root)
	self, err := os.Executable()
	if err == nil {
		self, err = filepath.EvalSymlinks(self)
	}
	if err != nil {
		log.Printf("fuse-agent: %v", err)
		return 1
	}
	if err := os.MkdirAll(filepath.Dir(conf), 0700); err != nil {
		log.Printf("fuse-agent: %v", err)
		return 1
	}
	if self != bin {
		// Staged and renamed into place: writing over a running connector's
		// binary would corrupt it.
		data, err := os.ReadFile(self)
		neu := ""
		if err == nil {
			neu, err = stageUpdateBinary(bin, data)
		}
		if err == nil {
			if err = os.Rename(neu, bin); err != nil {
				os.Remove(neu)
			}
		}
		if err != nil {
			log.Printf("fuse-agent: could not install binary to %s: %v", bin, err)
			return 1
		}
	}
	cfg.Path = conf
	cfg.AutoUpdate = true
	if cfg.Code != "" || cfg.Token == "" {
		if err := pairOnce(cfg); err != nil {
			log.Printf("fuse-agent: %v", err)
			return 1
		}
	}
	if err := saveConfig(cfg); err != nil {
		log.Printf("fuse-agent: could not write %s: %v", conf, err)
		return 1
	}
	env := map[string]string{"PATH": launchdPath(os.Getenv("PATH")), "HOME": home, "LANG": os.Getenv("LANG")}
	if env["LANG"] == "" {
		env["LANG"] = "en_US.UTF-8"
	}
	if sh := os.Getenv("SHELL"); sh != "" && !root {
		env["SHELL"] = sh
	}
	if u, err := user.Current(); err == nil && u.Username != "" {
		env["USER"] = u.Username
	}
	for _, dir := range []string{filepath.Dir(plist), filepath.Dir(logPath)} {
		if err := os.MkdirAll(dir, 0755); err != nil {
			log.Printf("fuse-agent: %v", err)
			return 1
		}
	}
	if err := os.WriteFile(plist, []byte(launchdPlist(bin, conf, logPath, env)), 0644); err != nil {
		log.Printf("fuse-agent: could not write %s: %v", plist, err)
		return 1
	}
	if err := launchdStart(plist, domains); err != nil {
		log.Printf("fuse-agent: could not start the connector: %v", err)
		return 1
	}
	kind := "user"
	if root {
		kind = "system"
	}
	fmt.Fprintf(os.Stderr, "fuse-agent: installed and started (%s); log: %s\n", kind, logPath)
	return 0
}

func doUninstall(cfg *agentConfig) int {
	root := isElevated()
	plist, _, domains := launchdJob(root)
	bin := defaultUserBinPath()
	if root {
		bin = defaultSystemBinPath()
	}
	launchdStop(domains)
	_ = os.Remove(plist)
	_ = os.Remove(bin)
	// The credential goes last, once nothing runs with it.
	if err := os.Remove(cfg.Path); err != nil && !os.IsNotExist(err) {
		log.Printf("fuse-agent: could not remove %s: %v", cfg.Path, err)
	}
	_ = os.Remove(filepath.Dir(bin)) // only once empty
	fmt.Fprintln(os.Stderr, "fuse-agent: uninstalled (launchd job, binary and credentials removed)\n"+
		"fuse-agent: also remove this machine in the Fuse dashboard to revoke its token")
	return 0
}

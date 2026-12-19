package main

import (
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
)

var version = "0.0.0"

func usage() {
	fmt.Fprintf(os.Stderr, "fuse-agent %s\n  run     [--url URL] [--code CODE] [--token TOK] [--config FILE]\n  install [--url URL] [--code CODE]\n  uninstall\n  update\n  service [--config FILE]\n  swap    (internal: commit helper)\n", version)
}

func parseArgs(args []string) (cmd string, cfg *agentConfig, headless bool, err error) {
	cmd = "run"
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		cmd = args[0]
		args = args[1:]
	}
	fs := flag.NewFlagSet("fuse-agent", flag.ContinueOnError)
	fs.SetOutput(os.Stderr)
	url := fs.String("url", "", "")
	code := fs.String("code", "", "")
	token := fs.String("token", "", "")
	config := fs.String("config", "", "")
	fg := fs.Bool("foreground", false, "")
	once := fs.Bool("once", false, "")
	hl := fs.Bool("headless", false, "")
	fs.Usage = usage
	if err := fs.Parse(args); err != nil {
		return "", nil, false, err
	}
	for _, a := range fs.Args() {
		if strings.HasPrefix(a, "fuse_") {
			*code = a
		}
	}
	cfg = &agentConfig{URL: *url, Token: *token, Code: *code, Path: *config, AutoUpdate: true}
	headless = *hl || *fg || *once
	return cmd, cfg, headless, nil
}

func main() {
	log.SetFlags(0)
	log.SetPrefix("")
	// The swap helper is a subcommand of the same binary (Windows commit);
	// it must not go through the generic flag parsing below.
	if len(os.Args) > 1 && os.Args[1] == "swap" {
		os.Exit(doSwap(os.Args[2:]))
	}
	cmd, cfg, headless, err := parseArgs(os.Args[1:])
	if err == flag.ErrHelp {
		return
	}
	if err != nil {
		os.Exit(2)
	}
	if cmd == "help" {
		usage()
		os.Exit(0)
	}

	if cfg.Path == "" {
		if isElevated() {
			cfg.Path = defaultSystemConfigPath()
		} else {
			cfg.Path = defaultUserConfigPath()
		}
	}
	hasConfig := false
	if loaded, err := loadConfig(cfg.Path); err == nil {
		hasConfig = true
		if cfg.URL == "" {
			cfg.URL = loaded.URL
		}
		// --code pairs one more account and --token is one session: the
		// config's profiles join only when neither is given.
		if cfg.Token == "" && cfg.Code == "" {
			cfg.Token = loaded.Token
			cfg.Extra = loaded.Extra
		}
		cfg.AutoUpdate = loaded.AutoUpdate
		cfg.Path = loaded.Path
	}

	switch cmd {
	case "install":
		os.Exit(doInstall(cfg))
	case "uninstall":
		os.Exit(doUninstall(cfg))
	case "update":
		os.Exit(doUpdate(cfg))
	case "service":
		os.Exit(runAsService(cfg.Path))
	case "run":
		if cfg.URL == "" && len(cfg.Extra) == 0 {
			die("missing --url or config url")
		}
		// A config whose accounts were all removed idles (runAll).
		if cfg.Token == "" && cfg.Code == "" && !hasConfig {
			die("missing --code/--token")
		}
		runInteractive(cfg, headless)
	default:
		usage()
		os.Exit(1)
	}
}

// traySessionWanted: the tray of an elevated install shares the service's
// config and token, so it never connects while the service exists. A check of
// "running" missed StartPending, the recovery delay and an update swap, and
// the two sessions then replaced each other for good.
func traySessionWanted(cfgPath string, serviceExists bool) bool {
	return !serviceExists || !strings.EqualFold(filepath.Clean(cfgPath), filepath.Clean(defaultSystemConfigPath()))
}

func die(msg string) {
	log.Printf("fuse-agent: %s", msg)
	os.Exit(1)
}

func runInteractive(cfg *agentConfig, headless bool) {
	if runningInService() {
		os.Exit(runAsService(cfg.Path))
	}
	hideConsole()
	stop := make(chan struct{})
	var once sync.Once
	quit := func(disable bool) {
		if disable {
			disableAutostart()
		}
		once.Do(func() { close(stop) })
	}
	// launchd stops the macOS connector with SIGTERM.
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, os.Interrupt, syscall.SIGTERM)
	defer signal.Stop(sig)
	go func() {
		select {
		case <-sig:
			quit(false)
		case <-stop:
		}
	}()
	onUpdate := func() {
		if serviceRunning() {
			// Jobs run in the service process; only it can reserve update
			// admission. Restarting the service from here would kill them.
			log.Printf("fuse-agent: update is owned by the running FuseAgent service; it will apply the update itself")
			return
		}
		if len(liveSessions()) == 0 {
			log.Printf("fuse-agent: update skipped; connector session is not running")
			return
		}
		// Tray-triggered updates bypass the auto-update flag, not admission:
		// maybeUpdate holds the reservation (in every session) across swap
		// and exit.
		maybeUpdate(cfg, true, reserveAllUpdateAdmission)
	}
	startSession := traySessionWanted(cfg.Path, serviceInstalled())
	if headless || startSession {
		wait := startAll(cfg, stop)
		defer func() { quit(false); wait() }()
	} else {
		traySetStatus("online")
	}
	if headless {
		<-stop
		return
	}
	runTray(cfg, stop, quit, onUpdate)
}

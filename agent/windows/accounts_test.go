package main

import (
	"flag"
	"os"
	"path/filepath"
	"testing"
)

func TestHelpAndInvalidFlagsNeverStartASession(t *testing.T) {
	for _, args := range [][]string{{"--help"}, {"-h"}, {"run", "--help"}, {"--invalid"}, {"run", "--code"}} {
		cmd, cfg, _, err := parseArgs(args)
		help := args[len(args)-1] == "--help" || args[len(args)-1] == "-h"
		if err == nil || (err == flag.ErrHelp) != help || cmd == "run" || cfg != nil {
			t.Fatalf("%v: cmd %q, config %v, err %v", args, cmd, cfg, err)
		}
	}
}

func TestConfigProfilesRoundTrip(t *testing.T) {
	path := filepath.Join(t.TempDir(), "agent.conf")

	// A legacy file loads as one profile and saves back unchanged.
	legacy := "url=https://a.example\ntoken=fa_one\nauto_update=1\n"
	if err := os.WriteFile(path, []byte(legacy), 0600); err != nil {
		t.Fatal(err)
	}
	cfg, err := loadConfig(path)
	if err != nil || len(cfg.profiles()) != 1 {
		t.Fatalf("legacy: %v %v", cfg.profiles(), err)
	}
	if err := saveConfig(cfg); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(path); string(got) != legacy {
		t.Fatalf("legacy file changed: %q", got)
	}

	// Extras in file order; malformed lines skipped; a duplicate token kept once.
	body := legacy + "extra=https://a.example fa_two\nextra=\nextra=https://b.example\nextra=https://b.example fa_one\nextra=https://b.example/ fa_three\nfuture=1\n"
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	cfg, _ = loadConfig(path)
	want := []profile{{"https://a.example", "fa_one"}, {"https://a.example", "fa_two"}, {"https://b.example/", "fa_three"}}
	if got := cfg.profiles(); len(got) != len(want) || got[0] != want[0] || got[1] != want[1] || got[2] != want[2] {
		t.Fatalf("profiles %v", got)
	}
	if have := cfg.tokensFor("https://b.example"); len(have) != 1 || have[0] != "fa_three" {
		t.Fatalf("have %v", have)
	}
	if err := saveConfig(cfg); err != nil {
		t.Fatal(err)
	}
	saved := legacy + "extra=https://a.example fa_two\nextra=https://b.example/ fa_three\n"
	if got, _ := os.ReadFile(path); string(got) != saved {
		t.Fatalf("saved %q", got)
	}

	// Locked updates: a held token adds nothing, a replaced one stays in place.
	if err := updateConfig(path, func(c *agentConfig) { c.addToken("https://a.example", "", "fa_two") }); err != nil {
		t.Fatal(err)
	}
	if err := updateConfig(path, func(c *agentConfig) { c.addToken("https://a.example", "fa_one", "fa_new") }); err != nil {
		t.Fatal(err)
	}
	cfg, _ = loadConfig(path)
	if got := cfg.profiles(); len(got) != 3 || got[0].Token != "fa_new" {
		t.Fatalf("after add %v", got)
	}

	// Dropping profile 0 promotes the next; dropping all keeps the last url.
	if err := updateConfig(path, func(c *agentConfig) { c.removeTokens("fa_new") }); err != nil {
		t.Fatal(err)
	}
	cfg, _ = loadConfig(path)
	if cfg.URL != "https://a.example" || cfg.Token != "fa_two" || len(cfg.Extra) != 1 {
		t.Fatalf("after drop %+v", cfg)
	}
	if err := updateConfig(path, func(c *agentConfig) { c.removeTokens("fa_two", "fa_three") }); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(path); string(got) != "url=https://a.example\ntoken=\nauto_update=1\n" {
		t.Fatalf("empty %q", got)
	}

	cfg.Extra = []profile{{"https://a.example", "fa x"}}
	if err := saveConfig(cfg); err == nil {
		t.Fatal("saved a token with a space")
	}
}

func TestRevokedProfileIsDroppedAfterThreeReplies(t *testing.T) {
	revoked := map[string]any{"t": "hello_err", "code": "auth", "revoked": true}
	disabled := map[string]any{"t": "hello_err", "code": "auth"}
	n := 0
	for _, r := range []map[string]any{revoked, revoked, disabled, revoked, revoked} {
		n = revokedStrikes(n, r)
	}
	if n != 2 {
		t.Fatalf("a non-revoked reply must reset the count: %d", n)
	}
	if n = revokedStrikes(n, revoked); n < revokedDropAfter {
		t.Fatalf("third revoked reply in a row not counted: %d", n)
	}

	path := filepath.Join(t.TempDir(), "agent.conf")
	body := "url=https://a.example\ntoken=fa_gone\nauto_update=1\nextra=https://b.example fa_kept\n"
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	s := &session{cfg: &agentConfig{URL: "https://a.example", Token: "fa_gone", Path: path}, jobs: newJobHub()}
	job := &liveJob{id: "j", cancel: make(chan struct{})}
	s.jobs.live["j"] = job
	s.dropRevoked()
	if !isStopped(job.cancel) {
		t.Fatal("the removed account's job still runs")
	}
	if got, _ := os.ReadFile(path); string(got) != "url=https://b.example\ntoken=fa_kept\nauto_update=1\n" {
		t.Fatalf("config after drop %q", got)
	}
}

// One session's end aborts its own transfers only.
func TestTransferAbortIsPerSession(t *testing.T) {
	a, b := &session{}, &session{}
	defer xferAbortAll(a)
	defer xferAbortAll(b)
	dir := t.TempDir()
	open := func(s *session, tid string) {
		msg := map[string]any{"transfer": tid, "action": "open", "path": filepath.Join(dir, tid), "size": float64(1)}
		if _, err := writeBinary(s, xferEpoch(s), msg); err != nil {
			t.Fatal(err)
		}
	}
	open(a, "aaaaaaaaaaaaaaaa")
	open(b, "bbbbbbbbbbbbbbbb")
	if _, err := writeBinary(b, xferEpoch(b), map[string]any{"transfer": "aaaaaaaaaaaaaaaa", "action": "abort"}); err != nil {
		t.Fatal(err)
	}
	xferAbortAll(a)
	if partExists(dir, "aaaaaaaaaaaaaaaa") || !partExists(dir, "bbbbbbbbbbbbbbbb") {
		t.Fatal("abort crossed sessions")
	}
}

func TestUpdateWaitsForOpenTransferBetweenJobs(t *testing.T) {
	s := &session{jobs: newJobHub()}
	addSession(s)
	defer removeSession(s)
	defer xferAbortAll(s)
	open := map[string]any{"transfer": xferID, "action": "open", "path": filepath.Join(t.TempDir(), "file"), "size": 1}
	if _, err := writeBinary(s, xferEpoch(s), open); err != nil {
		t.Fatal(err)
	}
	if allIdleForUpdate() {
		t.Fatal("open transfer counted idle")
	}
	if _, ok := reserveAllUpdateAdmission(); ok {
		t.Fatal("admission granted between chunks")
	}
	xferAbortAll(s)
	if !allIdleForUpdate() {
		t.Fatal("aborted transfer still holds update")
	}
	release, ok := reserveAllUpdateAdmission()
	if !ok {
		t.Fatal("refused after abort")
	}
	release()
}

// Update admission covers every session: one busy session refuses it and
// the others are released again.
func TestUpdateAdmissionCoversAllSessions(t *testing.T) {
	idle, busy := &session{jobs: newJobHub()}, &session{jobs: newJobHub()}
	busy.jobs.live["j"] = &liveJob{id: "j", cancel: make(chan struct{})}
	addSession(idle)
	addSession(busy)
	defer removeSession(idle)
	defer removeSession(busy)
	if allIdleForUpdate() {
		t.Fatal("busy session counted idle")
	}
	if _, ok := reserveAllUpdateAdmission(); ok {
		t.Fatal("admission granted with a busy session")
	}
	if idle.jobs.paused {
		t.Fatal("idle session left paused")
	}
}

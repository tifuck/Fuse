package main

import (
	"fmt"
	"log"
	"sync"
	"sync/atomic"
	"time"
)

// One process serves every profile in the config, one session each. The
// registry is what the process-wide parts (tray status, update admission,
// wake on resume or network change) act on.
var (
	sessionsMu sync.Mutex
	sessions   = map[*session]bool{}
)

func addSession(s *session) {
	sessionsMu.Lock()
	sessions[s] = true
	sessionsMu.Unlock()
}

func removeSession(s *session) {
	sessionsMu.Lock()
	delete(sessions, s)
	sessionsMu.Unlock()
	traySetStatus(aggregateStatus())
}

func liveSessions() []*session {
	sessionsMu.Lock()
	defer sessionsMu.Unlock()
	out := make([]*session, 0, len(sessions))
	for s := range sessions {
		out = append(out, s)
	}
	return out
}

// aggregateStatus is the tray's status: online if any account is.
func aggregateStatus() string {
	best := "offline"
	for _, s := range liveSessions() {
		switch s.Status() {
		case "online":
			return "online"
		case "reconnecting":
			best = "reconnecting"
		}
	}
	return best
}

// allIdleForUpdate: an update restarts the whole process, so every session
// must be idle.
func allIdleForUpdate() bool {
	for _, s := range liveSessions() {
		if !s.idleForUpdate() {
			return false
		}
	}
	return true
}

// reserveAllUpdateAdmission holds update admission in every session, or in
// none when one of them is busy.
func reserveAllUpdateAdmission() (hold func(), ok bool) {
	var holds []func()
	release := func() {
		for _, h := range holds {
			h()
		}
	}
	for _, s := range liveSessions() {
		h, ok := s.reserveUpdateAdmission()
		if !ok {
			release()
			return nil, false
		}
		holds = append(holds, h)
	}
	return release, true
}

// revokedDropAfter consecutive hello_err replies with revoked:true drop a
// profile: its machine was removed in that account's dashboard.
const revokedDropAfter = 3

// revokedStrikes counts revoked replies in a row; any other reply resets it.
func revokedStrikes(n int, reply map[string]any) int {
	if r, _ := reply["revoked"].(bool); r {
		return n + 1
	}
	return 0
}

// tokenPrefix is what a log line may show of a token.
func tokenPrefix(tok string) string {
	return tok[:min(6, len(tok))]
}

// dropRevoked removes the session's profile from the config (re-read under
// its lock) and cancels the session's jobs.
func (s *session) dropRevoked() {
	tok := s.cfg.Token
	if err := updateConfig(s.cfg.Path, func(c *agentConfig) { c.removeTokens(tok) }); err != nil {
		log.Printf("fuse-agent: could not remove the account from %s: %v", s.cfg.Path, err)
	}
	log.Printf("fuse-agent: dropped the account at %s (token %s...): this machine was removed in its Fuse dashboard", s.cfg.URL, tokenPrefix(tok))
	s.jobs.cancelAll()
}

func idleNotice() {
	log.Printf("fuse-agent: no Fuse account is paired any more; idle until reinstalled")
	traySetStatus("not paired")
}

// startAll returns a join for tray and service shutdown. Leave a bound for
// a filesystem or driver that does not respond to cancellation.
func startAll(cfg *agentConfig, stop chan struct{}) func() {
	done := make(chan struct{})
	go func() {
		runAll(cfg, stop)
		close(done)
	}()
	return func() {
		select {
		case <-done:
		case <-time.After(20 * time.Second):
			log.Printf("fuse-agent: timed out waiting for shutdown")
		}
	}
}

// runAll serves every profile of cfg until stop closes. A session ends early
// only when its account was removed; with none left the process idles rather
// than exits (the service manager would restart it in a loop). With --code
// it is the one pairing session.
func runAll(cfg *agentConfig, stop chan struct{}) {
	list := cfg.profiles()
	if cfg.Code != "" {
		list = []profile{{cfg.URL, cfg.Token}}
	}
	if len(list) == 0 {
		idleNotice()
	}
	var workers sync.WaitGroup
	var left atomic.Int32
	left.Store(int32(len(list)))
	for _, p := range list {
		c := *cfg
		c.URL, c.Token, c.Extra = p.URL, p.Token, nil
		workers.Go(func() {
			if runSession(&c, stop) && left.Add(-1) == 0 {
				idleNotice()
			}
		})
	}
	<-stop
	// A session can be waiting for hello during a reconnect with jobs
	// still running from the previous connection.
	for _, s := range liveSessions() {
		if s.stop == stop {
			s.jobs.cancelAll()
			s.closeConn()
		}
	}
	workers.Wait()
}

// installAccount pairs cfg.Code (or, as before, a config with no token) and
// merges the result into the config at conf under its lock: profiles the
// server reports dead are dropped, the code's token is added unless already
// held. Without a code the existing profiles stay.
func installAccount(cfg *agentConfig, conf string) error {
	tok := cfg.Token
	var dead []string
	if cfg.Code != "" || cfg.Token == "" {
		cur, _ := loadConfig(conf)
		have := cur.tokensFor(cfg.URL)
		if len(have) > 16 {
			have = have[:16]
		}
		pair := &agentConfig{URL: cfg.URL, Code: cfg.Code}
		var err error
		if dead, err = pairOnce(pair, have); err != nil {
			return err
		}
		tok = pair.Token
	}
	err := updateConfig(conf, func(c *agentConfig) {
		c.AutoUpdate = true
		if c.URL == "" {
			c.URL = cfg.URL
		}
		c.removeTokens(dead...)
		if tok != "" {
			c.addToken(cfg.URL, "", tok)
		}
	})
	if err != nil {
		return fmt.Errorf("could not write %s: %w", conf, err)
	}
	return nil
}

package main

import (
	"bufio"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// A profile is one Fuse account this connector serves: profile 0 is the
// legacy url=/token= pair, each extra=<url> <token> line one more.
type profile struct {
	URL   string
	Token string
}

type agentConfig struct {
	URL        string
	Token      string
	Code       string
	Path       string
	AutoUpdate bool
	Extra      []profile
}

func loadConfig(path string) (*agentConfig, error) {
	cfg := &agentConfig{Path: path, AutoUpdate: true}
	f, err := os.Open(path)
	if err != nil {
		return cfg, err
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		switch strings.TrimSpace(k) {
		case "url":
			cfg.URL = strings.TrimSpace(v)
		case "token":
			cfg.Token = strings.TrimSpace(v)
		case "auto_update":
			n, _ := strconv.Atoi(strings.TrimSpace(v))
			cfg.AutoUpdate = n != 0
		case "extra":
			u, t, ok := strings.Cut(strings.TrimSpace(v), " ")
			if ok && u != "" && t != "" && !strings.Contains(t, " ") {
				cfg.Extra = append(cfg.Extra, profile{u, t})
			}
		}
	}
	return cfg, sc.Err()
}

// profiles lists every account with a token, in file order, each token once.
func (c *agentConfig) profiles() []profile {
	var out []profile
	seen := map[string]bool{}
	for _, p := range append([]profile{{c.URL, c.Token}}, c.Extra...) {
		if p.Token == "" || seen[p.Token] {
			continue
		}
		seen[p.Token] = true
		out = append(out, p)
	}
	return out
}

// setProfiles makes list the config's accounts. With none left url= keeps
// the last url and token= is empty.
func (c *agentConfig) setProfiles(list []profile) {
	if len(list) == 0 {
		c.Token, c.Extra = "", nil
		return
	}
	c.URL, c.Token = list[0].URL, list[0].Token
	c.Extra = append([]profile(nil), list[1:]...)
}

// addToken records tok for url: in place of old when old is a profile (a
// token the server replaced), else appended unless already held.
func (c *agentConfig) addToken(url, old, tok string) {
	list := c.profiles()
	for i, p := range list {
		if p.Token == tok {
			return
		}
		if old != "" && p.Token == old {
			list[i].Token = tok
			c.setProfiles(list)
			return
		}
	}
	c.setProfiles(append(list, profile{url, tok}))
}

// removeTokens drops every profile holding one of toks.
func (c *agentConfig) removeTokens(toks ...string) {
	var keep []profile
	for _, p := range c.profiles() {
		gone := false
		for _, t := range toks {
			gone = gone || p.Token == t
		}
		if !gone {
			keep = append(keep, p)
		}
	}
	c.setProfiles(keep)
}

// tokensFor lists the tokens held for url (a trailing "/" ignored).
func (c *agentConfig) tokensFor(url string) []string {
	var out []string
	for _, p := range c.profiles() {
		if strings.TrimSuffix(p.URL, "/") == strings.TrimSuffix(url, "/") {
			out = append(out, p.Token)
		}
	}
	return out
}

// updateConfig applies change to the config as it is on disk now, under an
// exclusive lock on <path>.lock: install, a token saved at runtime and a
// dropped profile each re-read the file, so none writes back a stale copy.
// A missing file starts empty.
func updateConfig(path string, change func(*agentConfig)) error {
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	lf, err := os.OpenFile(path+".lock", os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lf.Close()
	if err := lockUpdateFileBlocking(lf); err != nil {
		return err
	}
	defer unlockUpdateFile(lf)
	cfg, err := loadConfig(path)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	change(cfg)
	return saveConfig(cfg)
}

func saveConfig(cfg *agentConfig) error {
	if cfg.Path == "" {
		return fmt.Errorf("missing config path")
	}
	// Values are written as bare k=v lines: a newline in the server-sent token
	// would inject extra keys (url=) on the next load, as config.c refuses too.
	// A space would split an extra= line in the wrong place.
	list := cfg.profiles()
	for _, p := range append(list, profile{cfg.URL, cfg.Token}) {
		if strings.ContainsAny(p.URL+p.Token, "\r\n") {
			return fmt.Errorf("refusing a config value with a line break")
		}
		if strings.Contains(p.URL+p.Token, " ") {
			return fmt.Errorf("refusing a config value with a space")
		}
	}
	if err := os.MkdirAll(filepath.Dir(cfg.Path), 0700); err != nil {
		return err
	}
	auto := 0
	if cfg.AutoUpdate {
		auto = 1
	}
	url, token := cfg.URL, ""
	if len(list) > 0 {
		url, token = list[0].URL, list[0].Token
	}
	var body strings.Builder
	fmt.Fprintf(&body, "url=%s\ntoken=%s\nauto_update=%d\n", url, token, auto)
	for i := 1; i < len(list); i++ {
		fmt.Fprintf(&body, "extra=%s %s\n", list[i].URL, list[i].Token)
	}
	tmp := cfg.Path + ".tmp"
	// A stale temp file may carry someone else's handle or ACL: never reuse it.
	if err := os.Remove(tmp); err != nil && !os.IsNotExist(err) {
		return err
	}
	// The token file is restricted from creation (see createSecretFile), so
	// no other local user can ever hold a handle to it.
	f, err := createSecretFile(tmp, cfg.Path)
	if err != nil {
		return err
	}
	if _, err := f.WriteString(body.String()); err != nil {
		f.Close()
		os.Remove(tmp)
		return err
	}
	// The only copy of the device token: durable before it replaces the old.
	if err := f.Sync(); err != nil {
		f.Close()
		os.Remove(tmp)
		return err
	}
	if err := f.Close(); err != nil {
		os.Remove(tmp)
		return err
	}
	return os.Rename(tmp, cfg.Path)
}

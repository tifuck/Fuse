package main

import (
	"encoding/binary"
	"fmt"
	"sort"
	"strings"
)

// The macOS build's pure helpers live here, untagged, so the tests cover them
// on any system.

// if_msghdr2 (net/if.h) as NET_RT_IFLIST2 returns it; stats_darwin.go checks
// these offsets against x/sys/unix at compile time.
const (
	ifm2Type    = 3
	ifm2Flags   = 8
	ifm2Ibytes  = 96
	ifm2Obytes  = 104
	ifm2Min     = ifm2Obytes + 8
	rtmIfinfo2  = 0x12
	iffLoopback = 0x8
)

// ifList2Bytes sums the received and sent bytes of every interface but
// loopback in a NET_RT_IFLIST2 sysctl buffer.
func ifList2Bytes(b []byte) (rx, tx uint64) {
	for len(b) >= 4 {
		n := int(binary.LittleEndian.Uint16(b))
		if n < 4 || n > len(b) {
			break
		}
		m := b[:n]
		b = b[n:]
		if m[ifm2Type] != rtmIfinfo2 || n < ifm2Min || binary.LittleEndian.Uint32(m[ifm2Flags:])&iffLoopback != 0 {
			continue
		}
		rx += binary.LittleEndian.Uint64(m[ifm2Ibytes:])
		tx += binary.LittleEndian.Uint64(m[ifm2Obytes:])
	}
	return rx, tx
}

const launchdLabel = "fuse-agent"

func plistEscape(s string) string {
	return strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;").Replace(s)
}

// launchdPlist keeps the connector running (at load, restarted when it
// exits) with env, since launchd's own PATH misses Homebrew and the like.
func launchdPlist(bin, cfg, logPath string, env map[string]string) string {
	var b strings.Builder
	b.WriteString(`<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>` + launchdLabel + `</string>
	<key>ProgramArguments</key>
	<array>
`)
	for _, a := range []string{bin, "run", "--config", cfg} {
		fmt.Fprintf(&b, "\t\t<string>%s</string>\n", plistEscape(a))
	}
	b.WriteString("\t</array>\n\t<key>EnvironmentVariables</key>\n\t<dict>\n")
	keys := make([]string, 0, len(env))
	for k := range env {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		fmt.Fprintf(&b, "\t\t<key>%s</key>\n\t\t<string>%s</string>\n", plistEscape(k), plistEscape(env[k]))
	}
	fmt.Fprintf(&b, `	</dict>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<true/>
	<key>ThrottleInterval</key>
	<integer>10</integer>
	<!-- Jobs (builds, tests) run without background throttling. -->
	<key>ProcessType</key>
	<string>Interactive</string>
	<key>StandardOutPath</key>
	<string>%s</string>
	<key>StandardErrorPath</key>
	<string>%s</string>
</dict>
</plist>
`, plistEscape(logPath), plistEscape(logPath))
	return b.String()
}

// launchdPath is the installing shell's PATH plus the usual tool folders it
// lacks (sudo's secure_path has no Homebrew).
func launchdPath(cur string) string {
	parts := []string{}
	seen := map[string]bool{}
	for _, p := range append(strings.Split(cur, ":"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin") {
		if strings.HasPrefix(p, "/") && !seen[p] {
			seen[p] = true
			parts = append(parts, p)
		}
	}
	return strings.Join(parts, ":")
}

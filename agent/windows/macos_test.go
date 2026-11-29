package main

import (
	"encoding/binary"
	"strings"
	"testing"
)

func ifMsg2(typ byte, flags uint32, rx, tx uint64) []byte {
	m := make([]byte, 160)
	binary.LittleEndian.PutUint16(m, uint16(len(m)))
	m[ifm2Type] = typ
	binary.LittleEndian.PutUint32(m[ifm2Flags:], flags)
	binary.LittleEndian.PutUint64(m[ifm2Ibytes:], rx)
	binary.LittleEndian.PutUint64(m[ifm2Obytes:], tx)
	return m
}

func TestIfList2SumsInterfacesButLoopback(t *testing.T) {
	var b []byte
	b = append(b, ifMsg2(rtmIfinfo2, 0, 100, 10)...)
	b = append(b, ifMsg2(rtmIfinfo2, iffLoopback|1, 5000, 5000)...) // lo0
	b = append(b, ifMsg2(0x13, 0, 7000, 7000)...)                   // RTM_NEWMAXADDR2
	b = append(b, ifMsg2(rtmIfinfo2, 0, 23, 2)...)
	b = append(b, 0xff, 0xff, 0, 0) // a message longer than what is left ends the walk
	if rx, tx := ifList2Bytes(b); rx != 123 || tx != 12 {
		t.Fatalf("rx=%d tx=%d", rx, tx)
	}
}

func TestLaunchdPlistEscapesAndCarriesEnv(t *testing.T) {
	p := launchdPlist("/Users/a&b/fuse-agent", "/Users/a&b/agent.conf", "/tmp/<log>", map[string]string{"PATH": "/opt/homebrew/bin:/usr/bin", "LANG": "en_US.UTF-8"})
	for _, want := range []string{
		"<string>/Users/a&amp;b/fuse-agent</string>",
		"<string>--config</string>\n\t\t<string>/Users/a&amp;b/agent.conf</string>",
		"<string>/tmp/&lt;log&gt;</string>",
		"<key>LANG</key>\n\t\t<string>en_US.UTF-8</string>\n\t\t<key>PATH</key>",
		"<key>KeepAlive</key>\n\t<true/>",
	} {
		if !strings.Contains(p, want) {
			t.Fatalf("plist lacks %q:\n%s", want, p)
		}
	}
	if strings.Contains(p, "a&b") {
		t.Fatal("unescaped ampersand")
	}
}

func TestLaunchdPathAddsHomebrewOnce(t *testing.T) {
	got := launchdPath("/usr/local/sbin:/usr/bin:relative::/usr/bin")
	if got != "/usr/local/sbin:/usr/bin:/opt/homebrew/bin:/usr/local/bin:/bin:/usr/sbin:/sbin" {
		t.Fatal(got)
	}
}

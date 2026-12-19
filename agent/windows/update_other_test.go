//go:build !windows

package main

import (
	"slices"
	"testing"
)

func TestRelaunchUsesSavedPairingInsteadOfSpentCode(t *testing.T) {
	for _, args := range [][]string{
		{"run", "--url", "https://a.example", "--foreground", "--code", "fuse_once"},
		{"run", "--headless", "fuse_once"},
	} {
		got, err := relaunchArgs("agent", "saved.conf", args)
		if err != nil || !slices.Equal(got, []string{"agent", "run", "--config", "saved.conf", "--headless"}) {
			t.Fatal(got, err)
		}
	}
	args := []string{"run", "--token", "fa_one"}
	if got, err := relaunchArgs("agent", "saved.conf", args); err != nil || !slices.Equal(got[1:], args) {
		t.Fatal(got, err)
	}
}

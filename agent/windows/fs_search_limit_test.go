package main

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"testing/synctest"
	"time"
)

func searchTree(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	for i, name := range []string{"a.js", "b.js", filepath.Join("sub", "c.js")} {
		p := filepath.Join(dir, name)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(strings.Repeat("x\n", i)+"needle\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

func TestGrepWithinBudgetIsComplete(t *testing.T) {
	dir := searchTree(t)
	out, partial, err := grepDirSearch(dir, "needle", "", 50, grepOpts{limit: searchBudget(20, nil)})
	if err != nil || partial {
		t.Fatalf("err=%v partial=%v", err, partial)
	}
	if strings.Count(out, "needle") != 3 {
		t.Fatalf("want 3 matches, got %q", out)
	}
}

func TestGrepPastItsDeadlineStopsWithPartialResults(t *testing.T) {
	dir := searchTree(t)
	out, partial, err := grepDirSearch(dir, "needle", "", 50, grepOpts{limit: searchLimit{deadline: time.Now().Add(-time.Second)}})
	if err != nil || !partial {
		t.Fatalf("a spent budget must stop the walk as partial, not fail: err=%v partial=%v", err, partial)
	}
	if out != "" {
		t.Fatalf("nothing is searched past the deadline, got %q", out)
	}
}

func TestGrepStopsWhenTheJobIsCancelled(t *testing.T) {
	dir := searchTree(t)
	cancel := make(chan struct{})
	close(cancel)
	_, partial, err := grepDirSearch(dir, "needle", "", 50, grepOpts{limit: searchLimit{cancel: cancel}})
	if err != nil || !partial {
		t.Fatalf("a cancelled job must stop its walk: err=%v partial=%v", err, partial)
	}
}

func TestGrepErrorsStayErrorsUnderALimit(t *testing.T) {
	dir := searchTree(t)
	if _, partial, err := grepDirSearch(dir, "(", "", 50, grepOpts{limit: searchBudget(20, nil)}); err == nil || partial {
		t.Fatalf("an invalid pattern is an error, not a partial result: err=%v partial=%v", err, partial)
	}
}

func TestGlobPastItsDeadlineStopsWithPartialResults(t *testing.T) {
	dir := searchTree(t)
	out, partial, err := globDirSearch(dir, "**/*.js", "path", searchBudget(20, nil))
	if err != nil || partial || strings.Count(out, ".js") != 3 {
		t.Fatalf("within budget: out=%q partial=%v err=%v", out, partial, err)
	}
	out, partial, err = globDirSearch(dir, "**/*.js", "path", searchLimit{deadline: time.Now().Add(-time.Second)})
	if err != nil || !partial || out != "" {
		t.Fatalf("past the deadline: out=%q partial=%v err=%v", out, partial, err)
	}
}

func TestGlobStopsDuringPrefixResolution(t *testing.T) {
	dir := searchTree(t)
	cancel := make(chan struct{})
	close(cancel)
	limit := searchLimit{cancel: cancel}
	if limit.walkEnters(dir, map[string][]string{"sub": {"*.js"}}) {
		t.Fatal("cancelled prefix lookup descended into sub")
	}
	out, partial, err := globDirSearch(dir, "sub/*.{js,ts}", "path", limit)
	if err != nil || !partial || out != "" {
		t.Fatalf("cancelled prefix: %q partial=%v err=%v", out, partial, err)
	}
}

func TestGrepStopsWhileWaitingForLargeFileBudget(t *testing.T) {
	for _, reason := range []string{"cap", "cancel", "deadline"} {
		t.Run(reason, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				cancel := make(chan struct{})
				scan := grepScan{big: make(chan struct{}, 1), stop: make(chan struct{})}
				scan.opt.limit = searchBudget(1, cancel)
				scan.big <- struct{}{}
				file := &grepFile{}
				done := make(chan bool, 1)
				go func() { done <- scan.acquireBig(file) }()
				synctest.Wait()
				switch reason {
				case "cap":
					close(scan.stop)
				case "cancel":
					close(cancel)
				case "deadline":
					time.Sleep(time.Second)
				}
				synctest.Wait()
				select {
				case got := <-done:
					if got || (file.err == errSearchStopped) != (reason != "cap") {
						t.Fatalf("acquired=%v err=%v", got, file.err)
					}
				default:
					<-scan.big
					t.Fatal("worker stayed blocked")
				}
			})
		})
	}
}

func TestGrepStopsBetweenReadsAndInsideLongMatches(t *testing.T) {
	text := strings.Repeat("x", 2*grepBlock)
	src := strings.NewReader(text)
	scan := grepScan{stop: make(chan struct{}), re: regexp.MustCompile(`^x+$`), maxMatches: 1}
	stopped := func() bool {
		select {
		case <-scan.stop:
			return true
		default:
			return false
		}
	}
	r := grepReader{src, stopped}
	buf := make([]byte, len(text))
	if n, err := r.Read(buf); err != nil || n != grepBlock {
		t.Fatalf("read %d bytes: %v", n, err)
	}
	checks := 0
	hits := scan.matchLines("later", []byte(text), func() bool {
		checks++
		if checks == 5 {
			close(scan.stop)
		}
		return stopped()
	})
	if !stopped() || len(hits) != 0 {
		t.Fatalf("long match didn't stop: checks=%d hits=%v", checks, hits)
	}
	if n, err := r.Read(buf); n != 0 || err != errSearchStopped || src.Len() != grepBlock {
		t.Fatalf("read after stop: n=%d err=%v left=%d", n, err, src.Len())
	}
}

func TestGrepPreservesMatchesAcrossBlocks(t *testing.T) {
	dir := writeTree(t, map[string]string{
		"utf8":  strings.Repeat("x", grepBlock-2) + "aéneedle\r\n",
		"utf16": "\xff\xfe" + strings.Repeat("x\x00", grepBlock/2-1) + "\x3d\xd8\x00\xde\r\x00\n\x00",
	})
	for name, pattern := range map[string]string{"utf8": "^x+aéneedle$", "utf16": "^x+\U0001f600$"} {
		p := filepath.Join(dir, name)
		out, err := grepDirMode(p, pattern, "", 1, grepOpts{mode: "count"})
		if err != nil || out != p+":1\n" {
			t.Fatalf("%s: %q %v", name, out, err)
		}
	}
}

func TestSearchBudgetDefaultsWhenTheServerSendsNone(t *testing.T) {
	for _, sent := range []int{0, -5, 100000} {
		left := time.Until(searchBudget(sent, nil).deadline)
		if left < 19*time.Second || left > 20*time.Second {
			t.Fatalf("timeout_s=%d: want the 20 s default, got %v", sent, left)
		}
	}
	if left := time.Until(searchBudget(5, nil).deadline); left < 4*time.Second || left > 5*time.Second {
		t.Fatalf("timeout_s=5: got %v", left)
	}
}

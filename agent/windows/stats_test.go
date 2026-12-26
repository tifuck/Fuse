package main

import (
	"encoding/json"
	"testing"
	"time"
)

func TestStatsBuild(t *testing.T) {
	t0 := time.Unix(100, 0)
	a := statsSample{at: t0, cpuBusy: 100, cpuTotal: 1000, netTx: 500,
		diskBusy: []uint64{0, 0}, diskTime: []uint64{0, 0}}
	b := statsSample{at: t0.Add(2 * time.Second), cpuBusy: 200, cpuTotal: 1400,
		memUsed: 6, memTotal: 16, netRx: 4000, netTx: 100, diskR: 1000, diskW: 3000,
		diskBusy: []uint64{250, 900}, diskTime: []uint64{1000, 1000}, volUsed: 7, volTotal: 9}
	f, ok := statsBuild(&a, &b)
	if !ok {
		t.Fatal("no frame")
	}
	got, _ := json.Marshal(f)
	// 25% CPU, rates per second, a counter that went back counts 0, the busiest disk wins.
	want := `{"v":1,"t":"stats","cpu":25,"mem":[6,16],"net":[2000,0],"disk":[90,500,1500],"vol":[7,9]}`
	if string(got) != want {
		t.Fatalf("got %s want %s", got, want)
	}

	b.diskBusy, b.diskTime, b.volTotal = nil, nil, 0
	got, _ = json.Marshal(mustBuild(t, &a, &b))
	if string(got) != `{"v":1,"t":"stats","cpu":25,"mem":[6,16],"net":[2000,0]}` {
		t.Fatalf("nothing seen should send nothing: %s", got)
	}
	b.at = a.at
	if _, ok := statsBuild(&a, &b); ok {
		t.Fatal("zero interval built a frame")
	}
}

func mustBuild(t *testing.T, a, b *statsSample) statsFrame {
	f, ok := statsBuild(a, b)
	if !ok {
		t.Fatal("no frame")
	}
	return f
}

func TestStatsRebaselineChangedDiskSet(t *testing.T) {
	a := statsSample{at: time.Unix(100, 0), diskMask: 1, diskBusy: []uint64{10}, diskTime: []uint64{100}}
	b := statsSample{at: a.at.Add(time.Second), diskMask: 2, diskBusy: []uint64{900}, diskTime: []uint64{1000}, diskR: 9999999}
	if f := mustBuild(t, &a, &b); f.Disk != nil {
		t.Fatalf("compared different disks: %v", f.Disk)
	}
	c := b
	c.at = b.at.Add(time.Second)
	c.diskR += 42
	if f := mustBuild(t, &b, &c); len(f.Disk) != 3 || f.Disk[1] != 42 {
		t.Fatalf("new counters not used: %v", f.Disk)
	}
}

func TestStatsLoopOnOff(t *testing.T) {
	var l statsLoop
	send := func(any) error { return nil }
	if l.quit != nil {
		t.Fatal("off loop runs")
	}
	l.set(true, 50, send)
	if l.quit == nil || time.Duration(l.every.Load()) != time.Second {
		t.Fatalf("on: interval %v", time.Duration(l.every.Load()))
	}
	quit := l.quit
	l.set(true, 60000, send)
	if l.quit != quit || time.Duration(l.every.Load()) != 10*time.Second {
		t.Fatalf("interval not capped, or a second sampler: %v", time.Duration(l.every.Load()))
	}
	l.set(false, 0, nil)
	if l.quit != nil {
		t.Fatal("off left the sampler running")
	}
	select {
	case <-quit:
	default:
		t.Fatal("sampler not told to stop")
	}
}

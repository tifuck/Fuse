package main

import (
	"sync"
	"sync/atomic"
)

// Wake callbacks fire from non-Go-origin threads (IPN change callback,
// tray window thread). Publication is atomic so those threads read a fully
// constructed closure without a data race on the package variable.
var wakeFnVal atomic.Value // stores func(int)

func setWakeFn(f func(int)) { wakeFnVal.Store(f) }

func notifyWake(reason int) {
	if f, ok := wakeFnVal.Load().(func(int)); ok && f != nil {
		f(reason)
	}
}

var watchOnce sync.Once

// startWatch makes a resume or network change wake every session; the OS
// watch starts once per process.
func startWatch() {
	watchOnce.Do(func() {
		setWakeFn(func(reason int) {
			for _, s := range liveSessions() {
				s.requestWake(reason)
			}
		})
		startWatchOS()
	})
}

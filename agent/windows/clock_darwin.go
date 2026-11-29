package main

import "golang.org/x/sys/unix"

func clockMS(id int32) int64 {
	var ts unix.Timespec
	if unix.ClockGettime(id, &ts) != nil {
		return 0
	}
	return ts.Nano() / 1e6
}

// On macOS CLOCK_MONOTONIC counts sleep and CLOCK_UPTIME_RAW does not; the
// gap between them is how a resume is seen (reconnect.go).
func nowBootMSOS() int64 { return clockMS(unix.CLOCK_MONOTONIC) }

func nowMonoMSOS() int64 { return clockMS(unix.CLOCK_UPTIME_RAW) }

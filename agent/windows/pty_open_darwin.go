package main

import (
	"syscall"
	"unsafe"

	"golang.org/x/sys/unix"
)

const ioctlGetTermios, ioctlSetTermios = unix.TIOCGETA, unix.TIOCSETA

// openPTY returns a new terminal's master fd and its slave's path
// (posix_openpt, grantpt, unlockpt and ptsname, as ioctls).
func openPTY() (int, string, error) {
	fd, err := unix.Open("/dev/ptmx", unix.O_RDWR|unix.O_NOCTTY|unix.O_CLOEXEC, 0)
	if err != nil {
		return -1, "", err
	}
	fail := func(err error) (int, string, error) {
		unix.Close(fd)
		return -1, "", err
	}
	if err := unix.IoctlSetInt(fd, unix.TIOCPTYGRANT, 0); err != nil {
		return fail(err)
	}
	if err := unix.IoctlSetInt(fd, unix.TIOCPTYUNLK, 0); err != nil {
		return fail(err)
	}
	// TIOCPTYGNAME fills a 128-byte buffer; x/sys/unix has no wrapper for it.
	var name [128]byte
	if _, _, e := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), uintptr(unix.TIOCPTYGNAME), uintptr(unsafe.Pointer(&name[0]))); e != 0 {
		return fail(e)
	}
	return fd, unix.ByteSliceToString(name[:]), nil
}

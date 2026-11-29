package main

import (
	"encoding/binary"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/unix"
)

// CPU and memory come from Mach host_statistics, called through libSystem as
// x/sys/unix calls it (trampolines in stats_darwin.s), so the build needs no
// cgo; network from the NET_RT_IFLIST2 sysctl, the volume from statfs. Disk
// throughput would need IOKit and is left out.

//go:cgo_import_dynamic libc_mach_host_self mach_host_self "/usr/lib/libSystem.B.dylib"
//go:cgo_import_dynamic libc_host_statistics host_statistics "/usr/lib/libSystem.B.dylib"

var (
	libc_mach_host_self_trampoline_addr  uintptr
	libc_host_statistics_trampoline_addr uintptr
)

//go:linkname syscall_syscall syscall.syscall
func syscall_syscall(fn, a1, a2, a3 uintptr) (r1, r2 uintptr, err syscall.Errno)

//go:linkname syscall_syscall6 syscall.syscall6
func syscall_syscall6(fn, a1, a2, a3, a4, a5, a6 uintptr) (r1, r2 uintptr, err syscall.Errno)

// The if_msghdr2 offsets macos.go reads, checked against x/sys/unix (made
// from the macOS headers): a wrong one fails the build.
var (
	_ = [1]struct{}{}[unsafe.Offsetof(unix.IfMsghdr2{}.Type)-ifm2Type]
	_ = [1]struct{}{}[unsafe.Offsetof(unix.IfMsghdr2{}.Flags)-ifm2Flags]
	_ = [1]struct{}{}[unsafe.Offsetof(unix.IfMsghdr2{}.Data)+unsafe.Offsetof(unix.IfData64{}.Ibytes)-ifm2Ibytes]
	_ = [1]struct{}{}[unsafe.Offsetof(unix.IfMsghdr2{}.Data)+unsafe.Offsetof(unix.IfData64{}.Obytes)-ifm2Obytes]
	_ = [1]struct{}{}[unix.RTM_IFINFO2-rtmIfinfo2]
	_ = [1]struct{}{}[unix.IFF_LOOPBACK-iffLoopback]
)

const (
	hostVMInfo      = 2 // HOST_VM_INFO: vm_statistics, 15 natural_t
	hostCPULoadInfo = 3 // HOST_CPU_LOAD_INFO: user, system, idle, nice ticks
)

type statsProbe struct {
	host     uintptr
	page     uint64
	memTotal uint64
}

func openStatsProbe() *statsProbe {
	// mach_port_t and kern_return_t are 32-bit: the register's upper half is
	// not theirs.
	r, _, _ := syscall_syscall(libc_mach_host_self_trampoline_addr, 0, 0, 0)
	p := &statsProbe{host: uintptr(uint32(r))}
	p.memTotal, _ = unix.SysctlUint64("hw.memsize")
	if b, err := unix.SysctlRaw("hw.pagesize"); err == nil && len(b) == 8 {
		p.page = binary.LittleEndian.Uint64(b)
	} else if len(b) == 4 {
		p.page = uint64(binary.LittleEndian.Uint32(b))
	}
	return p
}

func (p *statsProbe) hostStatistics(flavor uintptr, info []uint32) bool {
	count := uint32(len(info))
	r, _, _ := syscall_syscall6(libc_host_statistics_trampoline_addr, p.host, flavor,
		uintptr(unsafe.Pointer(&info[0])), uintptr(unsafe.Pointer(&count)), 0, 0)
	return int32(r) == 0
}

func (p *statsProbe) sample(s *statsSample) bool {
	s.at = time.Now()
	var cpu [4]uint32
	if !p.hostStatistics(hostCPULoadInfo, cpu[:]) {
		return false
	}
	s.cpuBusy = uint64(cpu[0]) + uint64(cpu[1]) + uint64(cpu[3])
	s.cpuTotal = s.cpuBusy + uint64(cpu[2])
	var vm [15]uint32
	if p.memTotal > 0 && p.page > 0 && p.hostStatistics(hostVMInfo, vm[:]) {
		// Free, inactive and speculative pages are what can be had at once;
		// the rest (active, wired, compressed) is in use.
		free := (uint64(vm[0]) + uint64(vm[2]) + uint64(vm[14])) * p.page
		s.memTotal = p.memTotal
		s.memUsed = p.memTotal - min(free, p.memTotal)
	}
	if b, err := unix.SysctlRaw("net.routetable", 0, 0, unix.NET_RT_IFLIST2, 0); err == nil {
		s.netRx, s.netTx = ifList2Bytes(b)
	}
	// The data volume holds what the user has; "/" is the sealed system one.
	var st unix.Statfs_t
	if unix.Statfs("/System/Volumes/Data", &st) == nil || unix.Statfs("/", &st) == nil {
		s.volTotal = st.Blocks * uint64(st.Bsize)
		s.volUsed = s.volTotal - min(st.Bavail*uint64(st.Bsize), s.volTotal)
	}
	return true
}

func (p *statsProbe) close() {}

//go:build windows

package main

import (
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/mgr"
)

const (
	runValueName = "FuseAgent"
	serviceName  = "FuseAgent"
	serviceDisp  = "Fuse Connector"
)

func attachParentConsole() {
	mod := windows.NewLazySystemDLL("kernel32.dll")
	attach := mod.NewProc("AttachConsole")
	r, _, _ := attach.Call(^uintptr(0))
	if r == 0 {
		return
	}
	os.Stdout = os.NewFile(uintptr(syscall.Stdout), "stdout")
	os.Stderr = os.NewFile(uintptr(syscall.Stderr), "stderr")
	log.SetOutput(os.Stderr)
}

func isElevated() bool {
	var token windows.Token
	err := windows.OpenProcessToken(windows.CurrentProcess(), windows.TOKEN_QUERY, &token)
	if err != nil {
		return false
	}
	defer token.Close()
	return token.IsElevated()
}

func copyFile(src, dst string) error {
	if err := os.MkdirAll(filepath.Dir(dst), 0755); err != nil {
		return err
	}
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	tmp := dst + ".new"
	out, err := os.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0755)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		os.Remove(tmp)
		return err
	}
	if err := out.Sync(); err != nil {
		out.Close()
		os.Remove(tmp)
		return err
	}
	if err := out.Close(); err != nil {
		os.Remove(tmp)
		return err
	}
	if err := os.Rename(tmp, dst); err != nil {
		// Keep the previous binary until the new one is in place: removing it
		// first left nothing behind when the second rename also failed.
		bak := dst + ".old"
		_ = os.Remove(bak)
		if err2 := os.Rename(dst, bak); err2 != nil {
			os.Remove(tmp)
			return err
		}
		if err2 := os.Rename(tmp, dst); err2 != nil {
			_ = os.Rename(bak, dst) // restore
			os.Remove(tmp)
			return err2
		}
		_ = os.Remove(bak)
	}
	return nil
}

func selfPath() (string, error) {
	p, err := os.Executable()
	if err != nil {
		return "", err
	}
	return filepath.EvalSymlinks(p)
}

func writeRunKey(cmdline string) error {
	k, _, err := registry.CreateKey(registry.CURRENT_USER,
		`Software\Microsoft\Windows\CurrentVersion\Run`, registry.SET_VALUE)
	if err != nil {
		return err
	}
	defer k.Close()
	return k.SetStringValue(runValueName, cmdline)
}

func deleteRunKey() {
	k, err := registry.OpenKey(registry.CURRENT_USER,
		`Software\Microsoft\Windows\CurrentVersion\Run`, registry.SET_VALUE)
	if err != nil {
		return
	}
	defer k.Close()
	_ = k.DeleteValue(runValueName)
}

func runCommandLine(bin, cfg string) string {
	return fmt.Sprintf(`"%s" run --config "%s"`, bin, cfg)
}

func startDetached(bin string, args ...string) error {
	cmd := exec.Command(bin, args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow:    true,
		CreationFlags: 0x00000008 | createNoWindow, // DETACHED_PROCESS
	}
	return cmd.Start()
}

// queryService opens the service for status queries only. mgr.Connect and
// mgr.OpenService ask for full access, which an unelevated tray never gets,
// so the tray could not see the service at all.
func queryService(fn func(windows.Handle)) error {
	m, err := windows.OpenSCManager(nil, nil, windows.SC_MANAGER_CONNECT)
	if err != nil {
		return err
	}
	defer windows.CloseServiceHandle(m)
	name, err := windows.UTF16PtrFromString(serviceName)
	if err != nil {
		return err
	}
	s, err := windows.OpenService(m, name, windows.SERVICE_QUERY_STATUS)
	if err != nil {
		return err
	}
	defer windows.CloseServiceHandle(s)
	fn(s)
	return nil
}

func serviceInstalled() bool {
	err := queryService(func(windows.Handle) {})
	// Denied query rights still means the service exists.
	return err == nil || err == windows.ERROR_ACCESS_DENIED
}

func serviceRunning() bool {
	running := false
	_ = queryService(func(s windows.Handle) {
		var st windows.SERVICE_STATUS
		if windows.QueryServiceStatus(s, &st) == nil {
			running = st.CurrentState == windows.SERVICE_RUNNING
		}
	})
	return running
}

func installWindowsService(bin, cfg string) error {
	m, err := mgr.Connect()
	if err != nil {
		return err
	}
	defer m.Disconnect()
	c := mgr.Config{
		DisplayName: serviceDisp,
		StartType:   mgr.StartAutomatic,
		Description: "Outbound Fuse connector. Lets your Fuse account run PowerShell on this machine.",
	}
	s, err := m.OpenService(serviceName)
	existed := err == nil
	if existed {
		_ = s.UpdateConfig(c)
		s.Close()
	} else {
		s, err = m.CreateService(serviceName, bin, c, "service", "--config", cfg)
		if err != nil {
			return err
		}
		s.Close()
	}
	s, err = m.OpenService(serviceName)
	if err != nil {
		return err
	}
	defer s.Close()
	// Restart after a crash: a connector that dies (or an update that does)
	// must not stay down until the next reboot.
	if err := s.SetRecoveryActions([]mgr.RecoveryAction{
		{Type: mgr.ServiceRestart, Delay: 10 * time.Second},
		{Type: mgr.ServiceRestart, Delay: 30 * time.Second},
		{Type: mgr.ServiceRestart, Delay: 60 * time.Second},
	}, 86400); err != nil {
		fmt.Fprintf(os.Stderr, "fuse-agent: could not set service recovery actions: %v\n", err)
	}
	// A running service must reload the profiles: Start alone fails on it.
	if existed {
		if err := stopServiceWait(s); err != nil {
			return err
		}
	}
	return s.Start()
}

// stopServiceWait stops s and waits until it has stopped.
func stopServiceWait(s *mgr.Service) error {
	deadline := time.Now().Add(30 * time.Second)
	for {
		st, err := s.Query()
		if err != nil {
			return err
		}
		if st.State == svc.Stopped {
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("the service did not stop")
		}
		if st.State == svc.Running {
			_, _ = s.Control(svc.Stop)
		}
		time.Sleep(300 * time.Millisecond)
	}
}

// stopOtherConnectors ends this user's other connector processes started
// from bin (or a .old copy an update left running), so the one install
// starts next is the only process serving the config. Matching both image
// path and user SID never reaches another user's connector or the service
// (LocalSystem).
func stopOtherConnectors(bin string) {
	tok, err := windows.OpenCurrentProcessToken()
	if err != nil {
		return
	}
	defer tok.Close()
	me, err := tok.GetTokenUser()
	if err != nil {
		return
	}
	snap, err := windows.CreateToolhelp32Snapshot(windows.TH32CS_SNAPPROCESS, 0)
	if err != nil {
		return
	}
	defer windows.CloseHandle(snap)
	self := uint32(os.Getpid())
	var pe windows.ProcessEntry32
	pe.Size = uint32(unsafe.Sizeof(pe))
	for err = windows.Process32First(snap, &pe); err == nil; err = windows.Process32Next(snap, &pe) {
		if pe.ProcessID != self {
			stopIfConnector(pe.ProcessID, bin, me.User.Sid)
		}
	}
}

func stopIfConnector(pid uint32, bin string, me *windows.SID) {
	h, err := windows.OpenProcess(windows.PROCESS_QUERY_LIMITED_INFORMATION|windows.PROCESS_TERMINATE|windows.SYNCHRONIZE, false, pid)
	if err != nil {
		return
	}
	defer windows.CloseHandle(h)
	buf := make([]uint16, 4096)
	n := uint32(len(buf))
	if windows.QueryFullProcessImageName(h, 0, &buf[0], &n) != nil {
		return
	}
	img, want := strings.ToLower(windows.UTF16ToString(buf[:n])), strings.ToLower(bin)
	if img != want && !strings.HasPrefix(img, want+".old") {
		return
	}
	var tok windows.Token
	if windows.OpenProcessToken(h, windows.TOKEN_QUERY, &tok) != nil {
		return
	}
	tu, err := tok.GetTokenUser()
	same := err == nil && tu.User.Sid.Equals(me)
	tok.Close()
	if !same {
		return
	}
	if windows.TerminateProcess(h, 1) == nil {
		_, _ = windows.WaitForSingleObject(h, 5000)
	}
}

func removeWindowsService() {
	m, err := mgr.Connect()
	if err != nil {
		return
	}
	defer m.Disconnect()
	s, err := m.OpenService(serviceName)
	if err != nil {
		return
	}
	_, _ = s.Control(svc.Stop)
	_ = s.Delete()
	s.Close()
}

func doInstall(cfg *agentConfig) int {
	attachParentConsole()
	if cfg.URL == "" {
		log.Printf("fuse-agent: install requires --url")
		return 1
	}
	elev := isElevated()
	if elev {
		fmt.Fprintln(os.Stderr, "fuse-agent: installing elevated; the paired Fuse account can run PowerShell as this service account, including at the lock screen. Prefer an unelevated install if the workload allows it.")
	}
	self, err := selfPath()
	if err != nil {
		log.Printf("fuse-agent: %v", err)
		return 1
	}
	var bin, conf string
	if elev {
		bin = defaultSystemBinPath()
		conf = defaultSystemConfigPath()
	} else {
		bin = defaultUserBinPath()
		conf = defaultUserConfigPath()
	}
	if err := copyFile(self, bin); err != nil {
		log.Printf("fuse-agent: could not install binary to %s: %v", bin, err)
		return 1
	}
	if elev {
		if err := secureSystemDir(filepath.Dir(conf)); err != nil {
			log.Printf("fuse-agent: %v", err)
			return 1
		}
	}
	cfg.Path = conf
	cfg.AutoUpdate = true
	if err := installAccount(cfg, conf); err != nil {
		log.Printf("fuse-agent: %v", err)
		return 1
	}
	cmdline := runCommandLine(bin, conf)
	if err := writeRunKey(cmdline); err != nil {
		log.Printf("fuse-agent: could not write logon autostart: %v", err)
	}
	if elev {
		if err := installWindowsService(bin, conf); err != nil {
			log.Printf("fuse-agent: could not install boot service: %v", err)
			return 1
		}
		stopOtherConnectors(bin)
		if err := startDetached(bin, "run", "--config", conf); err != nil {
			log.Printf("fuse-agent: started service; tray launch failed: %v", err)
		}
		fmt.Fprintln(os.Stderr, "fuse-agent: installed and started (service + tray)")
		return 0
	}
	// The running tray serves the old profiles: the new process replaces it.
	stopOtherConnectors(bin)
	if err := startDetached(bin, "run", "--config", conf); err != nil {
		log.Printf("fuse-agent: installed but could not start: %v", err)
		return 1
	}
	fmt.Fprintln(os.Stderr, "fuse-agent: installed and started (user)")
	return 0
}

func doUninstall(cfg *agentConfig) int {
	attachParentConsole()
	deleteRunKey()
	if isElevated() {
		removeWindowsService()
	}
	// The device token would otherwise outlive the connector on disk.
	if err := os.Remove(cfg.Path); err != nil && !os.IsNotExist(err) {
		log.Printf("fuse-agent: could not remove %s: %v", cfg.Path, err)
	}
	fmt.Fprintln(os.Stderr, "fuse-agent: uninstalled autostart and removed the device token\n"+
		"fuse-agent: a running tray connector stays online until you quit it; also remove this machine in the Fuse dashboard to revoke its token")
	return 0
}

func disableAutostart() {
	deleteRunKey()
}

func hideConsole() {
	mod := windows.NewLazySystemDLL("kernel32.dll")
	get := mod.NewProc("GetConsoleWindow")
	hwnd, _, _ := get.Call()
	if hwnd != 0 {
		user32 := windows.NewLazySystemDLL("user32.dll")
		show := user32.NewProc("ShowWindow")
		show.Call(hwnd, 0) // SW_HIDE
	}
	free := mod.NewProc("FreeConsole")
	free.Call()
}

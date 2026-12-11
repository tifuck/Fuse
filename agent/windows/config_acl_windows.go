//go:build windows

package main

import (
	"encoding/binary"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"unsafe"

	"golang.org/x/sys/windows"
)

// createSecretFile creates path exclusively with a protected DACL attached at
// creation: the writing user, the previous config's owner (a SYSTEM rewrite
// must not lock the tray out), SYSTEM and BuiltinAdministrators, nothing
// inherited (access per secretAccess). Mode bits are meaningless on Windows,
// and hardening after the write leaves a window in which another local user
// can open the file under C:\ProgramData's inherited Users:(RX) ACL and keep
// that handle.
// previous may be "" (fresh install).
func createSecretFile(path string, previous string) (*os.File, error) {
	sids := secretSIDs(previous)
	if len(sids) == 0 {
		return nil, windows.ERROR_INVALID_SID
	}
	dacl, buf, err := buildSecretACL(sids, isElevated(), 0)
	if err != nil {
		return nil, err
	}
	sd, err := windows.NewSecurityDescriptor()
	if err != nil {
		return nil, err
	}
	if err := sd.SetDACL(dacl, true, false); err != nil {
		return nil, err
	}
	if err := sd.SetControl(windows.SE_DACL_PROTECTED, windows.SE_DACL_PROTECTED); err != nil {
		return nil, err
	}
	name, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	sa := windows.SecurityAttributes{SecurityDescriptor: sd}
	sa.Length = uint32(unsafe.Sizeof(sa))
	h, err := windows.CreateFile(name, windows.GENERIC_WRITE, 0, &sa,
		windows.CREATE_NEW, windows.FILE_ATTRIBUTE_NORMAL, 0)
	_ = buf // keep the ACL bytes alive across the call
	if err != nil {
		return nil, err
	}
	return os.NewFile(uintptr(h), path), nil
}

func secretSIDs(previous string) []*windows.SID {
	sids := make([]*windows.SID, 0, 4)
	add := func(sid *windows.SID, err error) {
		if err != nil || sid == nil {
			return
		}
		owned, err := sid.Copy()
		if err != nil {
			return
		}
		for _, s := range sids {
			if s.Equals(owned) {
				return
			}
		}
		sids = append(sids, owned)
	}
	if tok, err := windows.OpenCurrentProcessToken(); err == nil {
		defer tok.Close()
		if tu, err := tok.GetTokenUser(); err == nil {
			add(tu.User.Sid, nil)
		}
	}
	if previous != "" {
		if sd, err := windows.GetNamedSecurityInfo(previous, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION); err == nil {
			owner, _, err := sd.Owner()
			add(owner, err)
		}
	}
	add(windows.CreateWellKnownSid(windows.WinLocalSystemSid))
	add(windows.CreateWellKnownSid(windows.WinBuiltinAdministratorsSid))
	return sids
}

// secureSystemDir makes the elevated install's config folder (under
// C:\ProgramData) belong to Administrators with a protected DACL: SYSTEM,
// Administrators and the installing user (read only, see secretAccess),
// inherited by what it holds.
// ProgramData lets any local user create a folder, which they then own, and
// write into subfolders; a folder squatted before the install could later
// swap agent.conf for one naming the squatter's server, run as SYSTEM. A new
// folder is created with its DACL, so it is never open to others. An
// existing one is opened without following a junction (whose target would
// be re-secured and used instead) and kept only if SYSTEM or Administrators
// own it: one owned by anyone else, the installing user's unelevated
// processes included, is refused rather than taken over, as they may still
// hold an open handle to it.
func secureSystemDir(dir string) error {
	admins, err := windows.CreateWellKnownSid(windows.WinBuiltinAdministratorsSid)
	if err != nil {
		return err
	}
	dacl, buf, err := buildSecretACL(secretSIDs(""), true, windows.OBJECT_INHERIT_ACE|windows.CONTAINER_INHERIT_ACE)
	if err != nil {
		return err
	}
	defer runtime.KeepAlive(buf)
	sd, err := windows.NewSecurityDescriptor()
	if err != nil {
		return err
	}
	if err := sd.SetOwner(admins, false); err != nil {
		return err
	}
	if err := sd.SetDACL(dacl, true, false); err != nil {
		return err
	}
	if err := sd.SetControl(windows.SE_DACL_PROTECTED, windows.SE_DACL_PROTECTED); err != nil {
		return err
	}
	name, err := windows.UTF16PtrFromString(dir)
	if err != nil {
		return err
	}
	sa := windows.SecurityAttributes{SecurityDescriptor: sd}
	sa.Length = uint32(unsafe.Sizeof(sa))
	if err := windows.CreateDirectory(name, &sa); err != windows.ERROR_ALREADY_EXISTS {
		return err
	}
	h, err := windows.CreateFile(name, windows.READ_CONTROL|windows.WRITE_DAC|windows.WRITE_OWNER|windows.FILE_READ_ATTRIBUTES,
		windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE, nil, windows.OPEN_EXISTING,
		windows.FILE_FLAG_BACKUP_SEMANTICS|windows.FILE_FLAG_OPEN_REPARSE_POINT, 0)
	if err != nil {
		return err
	}
	defer windows.CloseHandle(h)
	var attrs windows.ByHandleFileInformation
	if err := windows.GetFileInformationByHandle(h, &attrs); err != nil {
		return err
	}
	if attrs.FileAttributes&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0 || attrs.FileAttributes&windows.FILE_ATTRIBUTE_DIRECTORY == 0 {
		return fmt.Errorf("%s is not a plain folder: delete it and install again", dir)
	}
	cur, err := windows.GetSecurityInfo(h, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION)
	if err != nil {
		return err
	}
	owner, _, err := cur.Owner()
	if err != nil {
		return err
	}
	if !owner.IsWellKnown(windows.WinLocalSystemSid) && !owner.IsWellKnown(windows.WinBuiltinAdministratorsSid) {
		return fmt.Errorf("%s is owned by %s, not SYSTEM or Administrators: delete the folder and install again", dir, owner.String())
	}
	return windows.SetSecurityInfo(h, windows.SE_FILE_OBJECT,
		windows.OWNER_SECURITY_INFORMATION|windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION,
		admins, nil, dacl, nil)
}

// knownFolder is a system folder from the shell's known folders, never from
// the environment: an elevated install inherits the user's own variables,
// and PROGRAMDATA or PROGRAMFILES set there would put the SYSTEM service's
// config and binary in a folder that user can write.
func knownFolder(id *windows.KNOWNFOLDERID, fallback string) string {
	if dir, err := windows.KnownFolderPath(id, 0); err == nil && filepath.IsAbs(dir) {
		return dir
	}
	return fallback
}

func programDataDir() string { return knownFolder(windows.FOLDERID_ProgramData, `C:\ProgramData`) }

func programFilesDir() string { return knownFolder(windows.FOLDERID_ProgramFiles, `C:\Program Files`) }

// secretAccess is one SID's access to the config and its folder. Written by
// an elevated process (installer, SYSTEM service), the config steers the
// SYSTEM service, so only SYSTEM and Administrators may change it: an
// installing user with write access could repoint url= from an unelevated
// process and bypass UAC. That user (the tray) only reads it.
func secretAccess(sid *windows.SID, elevated bool) uint32 {
	if !elevated || sid.IsWellKnown(windows.WinLocalSystemSid) || sid.IsWellKnown(windows.WinBuiltinAdministratorsSid) {
		return windows.GENERIC_ALL
	}
	return windows.GENERIC_READ | windows.GENERIC_EXECUTE
}

// buildSecretACL packs one ACCESS_ALLOWED ACE (secretAccess) per SID into a
// single ACL block; SetEntriesInAcl is unexported in x/sys so the layout is
// written directly (ACE sizes are 8+sidLen, always DWORD-aligned).
func buildSecretACL(sids []*windows.SID, elevated bool, aceFlags uint8) (*windows.ACL, []byte, error) {
	size := 8 // ACL header
	for _, sid := range sids {
		size += 8 + sid.Len()
	}
	buf := make([]byte, size)
	buf[0] = 2 // ACL_REVISION
	binary.LittleEndian.PutUint16(buf[2:], uint16(size))
	binary.LittleEndian.PutUint16(buf[4:], uint16(len(sids)))
	off := 8
	for _, sid := range sids {
		sidLen := sid.Len()
		buf[off] = windows.ACCESS_ALLOWED_ACE_TYPE
		buf[off+1] = aceFlags
		binary.LittleEndian.PutUint16(buf[off+2:], uint16(8+sidLen))
		binary.LittleEndian.PutUint32(buf[off+4:], secretAccess(sid, elevated))
		copy(buf[off+8:], unsafe.Slice((*byte)(unsafe.Pointer(sid)), sidLen))
		off += 8 + sidLen
	}
	return (*windows.ACL)(unsafe.Pointer(&buf[0])), buf, nil
}

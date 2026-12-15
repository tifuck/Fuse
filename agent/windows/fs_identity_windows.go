//go:build windows

package main

import (
	"fmt"
	"os"

	"golang.org/x/sys/windows"
)

func binaryFileID(f *os.File) (string, error) {
	h := windows.Handle(f.Fd())
	// FILE_ID_INFO: volume serial and the full 128-bit file ID (ReFS).
	var id [24]byte
	if err := windows.GetFileInformationByHandleEx(h, windows.FileIdInfo, &id[0], uint32(len(id))); err != nil {
		return "", err
	}
	// FILE_BASIC_INFO's fourth 64-bit timestamp is ChangeTime, not last access.
	var basic [40]byte
	if err := windows.GetFileInformationByHandleEx(h, windows.FileBasicInfo, &basic[0], uint32(len(basic))); err != nil {
		return "", err
	}
	return fmt.Sprintf("%x:%x", id, basic[24:32]), nil
}

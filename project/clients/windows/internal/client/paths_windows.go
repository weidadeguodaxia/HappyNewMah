//go:build windows

package client

import (
	"errors"
	"path/filepath"
	"syscall"
)

// Reject all reparse components (junctions included), not just file symlinks.
func verifyPathComponents(path string) error {
	current := filepath.Clean(path)
	for {
		ptr, err := syscall.UTF16PtrFromString(current)
		if err != nil {
			return err
		}
		attributes, err := syscall.GetFileAttributes(ptr)
		if err == nil && attributes&0x400 != 0 {
			return errors.New("不允许通过符号链接或目录联接访问文件")
		}
		if err != nil && err != syscall.ERROR_FILE_NOT_FOUND && err != syscall.ERROR_PATH_NOT_FOUND {
			return errors.New("无法核验文件路径")
		}
		parent := filepath.Dir(current)
		if parent == current {
			break
		}
		current = parent
	}
	return nil
}

//go:build windows

package client

import (
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"
)

func systemFolder(id uintptr) (string, error) {
	var buf [260]uint16
	r, _, _ := syscall.NewLazyDLL("shell32.dll").NewProc("SHGetFolderPathW").Call(0, id, 0, 0, uintptr(unsafe.Pointer(&buf[0])))
	path := syscall.UTF16ToString(buf[:])
	if r != 0 || !filepath.IsAbs(path) {
		return "", errors.New("无法定位当前用户的系统目录")
	}
	return path, nil
}
func InstalledPath() (string, error) {
	root, err := systemFolder(0x1c)
	if err != nil {
		return "", err
	}
	return filepath.Join(root, "Programs", "HappyNewMah", "DeviceClient", "HappyNewMah.exe"), nil
}
func IsInstalled() bool {
	want, err := InstalledPath()
	self, e := os.Executable()
	return err == nil && e == nil && strings.EqualFold(self, want) && safeUpdatePath(want) == nil
}
func ShortcutPath(startup bool) (string, error) {
	id := uintptr(2)
	if startup {
		id = 7
	}
	p, e := systemFolder(id)
	if e != nil {
		return "", e
	}
	if e = safeUpdatePath(p); e != nil {
		return "", e
	}
	return filepath.Join(p, "HappyNewMah 电脑连接器.lnk"), nil
}
func InstallCopy() (string, error) {
	dst, e := InstalledPath()
	if e != nil {
		return "", e
	}
	src, e := os.Executable()
	if e != nil {
		return "", e
	}
	if e = safeUpdatePath(src); e != nil {
		return "", e
	}
	root, e := systemFolder(0x1c)
	if e != nil {
		return "", e
	}
	for _, name := range []string{"", "Programs", "HappyNewMah", "DeviceClient"} {
		root = filepath.Join(root, name)
		if name != "" {
			if e = os.Mkdir(root, 0700); e != nil && !os.IsExist(e) {
				return "", e
			}
		}
		if e = safeUpdatePath(root); e != nil {
			return "", e
		}
	}
	if _, e = os.Lstat(dst); e == nil {
		if e = safeUpdatePath(dst); e != nil {
			return "", e
		}
		if !sameExecutable(src, dst) {
			return "", errors.New("安装目录已有不同的程序；请从开始菜单打开已安装版并使用客户端更新，不会覆盖原文件")
		}
		return dst, nil
	} else if !os.IsNotExist(e) {
		return "", e
	}
	tmp, e := os.MkdirTemp(root, ".install-")
	if e != nil {
		return "", e
	}
	defer os.Remove(tmp)
	f := filepath.Join(tmp, "install.exe")
	defer os.Remove(f)
	if e = copyExecutable(src, f); e != nil {
		return "", e
	}
	if !sameExecutable(src, f) {
		return "", errors.New("程序复制后校验失败")
	}
	from, _ := syscall.UTF16PtrFromString(f)
	to, _ := syscall.UTF16PtrFromString(dst)
	if e = syscall.MoveFile(from, to); e != nil {
		return "", e
	}
	return dst, nil
}

func InstalledHash() (string, error) {
	if !IsInstalled() {
		return "", errors.New("无法核对已安装程序")
	}
	path, e := os.Executable()
	if e != nil {
		return "", e
	}
	sum, e := binaryDigest(path)
	return hex.EncodeToString(sum), e
}

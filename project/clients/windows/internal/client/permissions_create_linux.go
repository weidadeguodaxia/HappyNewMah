//go:build linux && hnm_ubuntu && (amd64 || arm64)

package client

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

// Reuse the descriptor-pinned read boundary, treating *both* rule types as
// inaccessible. A preflight never authorizes a later pathname-based open.
func createPermissionParent(p *devicePermissions, target string) (*permissionTarget, error) {
	share, err := UbuntuShare()
	if err != nil || p == nil || !permissionPathValid(target) || len(target) > 1024 || !permissionWithin(target, share) || target == share || filepath.Ext(target) != ".txt" || sensitivePath(target) {
		return nil, errPermissionPath
	}
	rel, err := filepath.Rel(share, target)
	if err != nil {
		return nil, errPermissionPath
	}
	for _, part := range strings.Split(rel, "/") {
		if strings.HasPrefix(part, ".") {
			return nil, errPermissionPath
		}
	}
	strict := *p
	strict.Directories = nil
	if p.Protect {
		for _, r := range p.Directories {
			if permissionWithin(target, r.Path) {
				return nil, errPermissionPath
			}
			strict.Directories = append(strict.Directories, permissionDirectory{r.Path, "none"})
		}
	}
	return openPermissionTarget(&strict, "fs.list", filepath.Dir(target))
}
func permissionCreate(ctx context.Context, p *devicePermissions, path, content string, preflight bool) (any, error) {
	if len(content) > 16384 || strings.ContainsRune(content, 0) {
		return nil, errors.New("仅支持不超过 16 KiB 的纯文本")
	}
	dir, err := createPermissionParent(p, path)
	if err != nil {
		return nil, err
	}
	defer dir.f.Close()
	// For a negative admission result, no open with O_CREAT or filename cleanup.
	name := filepath.Base(path)
	existing, err := syscall.Openat(int(dir.f.Fd()), name, permissionOPath|syscall.O_CLOEXEC|syscall.O_NOFOLLOW, 0)
	if err == nil {
		syscall.Close(existing)
	}
	if err != syscall.ENOENT {
		return nil, errors.New("只允许新建文本，不允许覆盖已有文件")
	}
	if preflight {
		return nil, nil
	}
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	// O_TMPFILE creates an unnamed inode; on cancellation/error close releases it.
	// linkat with no replace flag publishes it only if the name is still unused.
	const oTmpfile = 0x410000
	fd, err := syscall.Openat(int(dir.f.Fd()), ".", oTmpfile|syscall.O_CLOEXEC|syscall.O_WRONLY, 0600)
	if err != nil {
		return nil, errPermissionPath
	}
	f := os.NewFile(uintptr(fd), "unnamed")
	defer f.Close()
	if _, err = f.WriteString(content); err != nil {
		return nil, errPermissionPath
	}
	if err = f.Sync(); err != nil {
		return nil, errPermissionPath
	}
	check, err := createPermissionParent(p, path)
	if err != nil {
		return nil, err
	}
	defer check.f.Close()
	a, err := dir.f.Stat()
	if err != nil {
		return nil, errPermissionPath
	}
	b, err := check.f.Stat()
	if err != nil || !os.SameFile(a, b) || !permissionNamed(dir.f, filepath.Dir(path)) {
		return nil, errPermissionPath
	}
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	src, _ := syscall.BytePtrFromString(permissionProcFD(f))
	dest, _ := syscall.BytePtrFromString(name)
	atFDCWD := -100
	_, _, errno := syscall.Syscall6(syscall.SYS_LINKAT, uintptr(atFDCWD), uintptr(unsafe.Pointer(src)), dir.f.Fd(), uintptr(unsafe.Pointer(dest)), 0x400, 0) // AT_SYMLINK_FOLLOW on the owned procfd only
	runtime.KeepAlive(f)
	runtime.KeepAlive(dir.f)
	if errno != 0 {
		return nil, errors.New("未能安全新建文件；不会替换已有目标")
	}
	return map[string]any{"bytesWritten": len(content)}, nil
}

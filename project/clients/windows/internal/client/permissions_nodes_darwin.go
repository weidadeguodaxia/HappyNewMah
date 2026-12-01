package client

import (
	"bytes"
	"encoding/binary"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"syscall"
	"unicode"
	"unicode/utf8"
	"unsafe"
)

var errMacPath = errors.New("无法核验本机目录或文件权限，已拒绝访问")

// XNU bsd/kern/syscalls.master, sys/fcntl.h, sys/mount.h and sys/stat.h.
// syscall is frozen and does not export these on Darwin. No cgo, helper
// process or pathname-based fallback if the kernel cannot supply a proof.
const (
	macOpenat       = 463
	macFstatat64    = 470
	macNoFollowAt   = 0x20
	macPhysicalPath = 102 // F_GETPATH_NOFIRMLINK
	macLocal        = 0x1000
	macNoWait       = 2
	macDataless     = 0x40000000
	macFirmlink     = 0x00800000
)

func macPathOK(path string) bool {
	return filepath.IsAbs(path) && filepath.Clean(path) == path && len(path) <= 2048 && utf8.ValidString(path) && strings.IndexFunc(path, unicode.IsControl) < 0
}
func macCString(a []int8) string {
	b := make([]byte, 0, len(a))
	for _, v := range a {
		if v == 0 {
			return string(b)
		}
		b = append(b, byte(v))
	}
	return ""
}

var macDiskDevice = regexp.MustCompile(`^/dev/disk[0-9]+(s[0-9]+)*$`)

func macDisk(s *syscall.Statfs_t) bool {
	if s.Flags&macLocal == 0 || !macDiskDevice.MatchString(macCString(s.Mntfromname[:])) || !macPathOK(macCString(s.Mntonname[:])) {
		return false
	}
	switch macCString(s.Fstypename[:]) {
	case "apfs", "hfs", "msdos", "exfat":
		return true
	}
	return false
}
func macFDPath(f *os.File, cmd uintptr) (string, error) {
	var buf [1024]byte
	_, _, e := syscall.Syscall(syscall.SYS_FCNTL, f.Fd(), cmd, uintptr(unsafe.Pointer(&buf[0])))
	runtime.KeepAlive(f)
	n := bytes.IndexByte(buf[:], 0)
	if e != 0 || n < 1 || !macPathOK(string(buf[:n])) {
		return "", errMacPath
	}
	return string(buf[:n]), nil
}
func macStatAt(d *os.File, name string) (s syscall.Stat_t, err error) {
	n, err := syscall.BytePtrFromString(name)
	if err != nil {
		return s, errMacPath
	}
	_, _, e := syscall.Syscall6(macFstatat64, d.Fd(), uintptr(unsafe.Pointer(n)), uintptr(unsafe.Pointer(&s)), macNoFollowAt, 0, 0)
	runtime.KeepAlive(d)
	if e != 0 {
		return s, e
	}
	return s, nil
}
func macOpenAt(d *os.File, name string, dir bool) (*os.File, error) {
	if name == "" || name == "." || name == ".." || strings.Contains(name, "/") {
		return nil, errMacPath
	}
	n, err := syscall.BytePtrFromString(name)
	if err != nil {
		return nil, errMacPath
	}
	flags := syscall.O_RDONLY
	if dir {
		flags |= syscall.O_DIRECTORY
	}
	fd, _, e := syscall.Syscall6(macOpenat, d.Fd(), uintptr(unsafe.Pointer(n)), uintptr(flags|syscall.O_CLOEXEC|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_NOCTTY), 0, 0, 0)
	runtime.KeepAlive(d)
	if e != 0 {
		return nil, errMacPath
	}
	return os.NewFile(fd, name), nil
}

// Finder alias files are regular files to stat(2). Inspect FinderInfo on the
// already opened vnode, not a separately resolved name. Unknown != safe.
func macNotAlias(f *os.File) bool {
	key, _ := syscall.BytePtrFromString("com.apple.FinderInfo")
	var b [32]byte
	n, _, e := syscall.Syscall6(syscall.SYS_FGETXATTR, f.Fd(), uintptr(unsafe.Pointer(key)), uintptr(unsafe.Pointer(&b[0])), uintptr(len(b)), 0, 0)
	runtime.KeepAlive(f)
	return e == syscall.ENOATTR || (e == 0 && n == 32 && binary.BigEndian.Uint16(b[8:10])&0x8000 == 0 && string(b[:4]) != "alis")
}

type macID struct {
	dev int32
	ino uint64
}

func macIdentity(s syscall.Stat_t) macID { return macID{s.Dev, s.Ino} }

type macNode struct {
	f  *os.File
	st syscall.Stat_t
	fs syscall.Statfs_t
}

func (n *macNode) close() { n.f.Close() }

// Check search permission as well as read, using the effective credential and ACL.
func macSearchable(f *os.File) bool {
	dot := [2]byte{'.', 0}
	_, _, e := syscall.Syscall6(466, f.Fd(), uintptr(unsafe.Pointer(&dot[0])), 1, 0x10, 0, 0) // faccessat(fd, ".", X_OK, AT_EACCESS)
	runtime.KeepAlive(f)
	return e == 0
}
func macTypeOK(s syscall.Stat_t, dir bool) bool {
	if s.Ino == 0 || s.Flags&macDataless != 0 {
		return false
	}
	if dir {
		return s.Mode&syscall.S_IFMT == syscall.S_IFDIR
	}
	return s.Mode&syscall.S_IFMT == syscall.S_IFREG && s.Nlink == 1
}

// Own f on entry, including all errors.
func macInspect(f *os.File, dir bool) (*macNode, error) {
	n := &macNode{f: f}
	fd := int(f.Fd())
	if syscall.Fstat(fd, &n.st) != nil || !macTypeOK(n.st, dir) || syscall.Fstatfs(fd, &n.fs) != nil || !macDisk(&n.fs) || !macNotAlias(f) || (dir && !macSearchable(f)) {
		f.Close()
		return nil, errMacPath
	}
	return n, nil
}
func macChild(parent *macNode, name string, dir bool) (*macNode, error) {
	st, err := macStatAt(parent.f, name)
	if err != nil || !macTypeOK(st, dir) {
		return nil, errMacPath
	}
	f, err := macOpenAt(parent.f, name, dir)
	if err != nil {
		return nil, err
	}
	n, err := macInspect(f, dir)
	if err == nil && macIdentity(n.st) != macIdentity(st) {
		n.close()
		return nil, errMacPath
	}
	return n, err
}

type macVisit func(*macNode) bool

// Every lookup is one non-link component relative to its pinned parent. No
// lexical case folding, EvalSymlinks or string prefix decides containment.
func macWalk(path string, dir bool, visit macVisit) (*macNode, error) {
	if !macPathOK(path) {
		return nil, errMacPath
	}
	f, err := os.Open("/")
	if err != nil {
		return nil, errMacPath
	}
	n, err := macInspect(f, true)
	if err != nil {
		return nil, err
	}
	if visit != nil && !visit(n) {
		n.close()
		return nil, errMacPath
	}
	if path == "/" {
		if !dir {
			n.close()
			return nil, errMacPath
		}
		return n, nil
	}
	parts := strings.Split(path[1:], "/")
	for i, part := range parts {
		child, err := macChild(n, part, dir || i < len(parts)-1)
		n.close()
		if err != nil {
			return nil, err
		}
		n = child
		if visit != nil && !visit(n) {
			n.close()
			return nil, errMacPath
		}
	}
	return n, nil
}
func macSame(n, m *macNode) bool {
	return macIdentity(n.st) == macIdentity(m.st) && n.fs.Fsid == m.fs.Fsid
}

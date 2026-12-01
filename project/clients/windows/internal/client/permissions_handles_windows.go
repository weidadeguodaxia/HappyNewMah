package client

import (
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

var (
	winPermissionDenied = errors.New("无法验证本机路径、文件身份或目录权限，已拒绝操作")
	winVolumeRoot       = regexp.MustCompile(`(?i)^\\\\\?\\Volume\{[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\}\\$`)
	winDriveType        = kernel32.NewProc("GetDriveTypeW")
	winDriveMask        = kernel32.NewProc("GetLogicalDrives")
	winFinalName        = kernel32.NewProc("GetFinalPathNameByHandleW")
	winVolumePaths      = kernel32.NewProc("GetVolumePathNamesForVolumeNameW")
	winVolumeInfo       = kernel32.NewProc("GetVolumeInformationByHandleW")
	winHandleInfoEx     = kernel32.NewProc("GetFileInformationByHandleEx")
	winSetHandleInfo    = kernel32.NewProc("SetFileInformationByHandle")
	winNT               = syscall.NewLazyDLL("ntdll.dll")
	winNtCreate         = winNT.NewProc("NtCreateFile")
	winNtQueryDir       = winNT.NewProc("NtQueryDirectoryFile")
	winReopen           = kernel32.NewProc("ReOpenFile")
)

type winUnicode struct {
	length, capacity uint16
	data             *uint16
}
type winObjectAttrs struct {
	size          uint32
	root          syscall.Handle
	name          *winUnicode
	flags         uint32
	security, qos uintptr
}

const (
	winOpenReparsePoint = 0x00200000 // NT FILE_OPEN_REPARSE_POINT (not a Win32 flags argument)
	winReadAttrs        = 0x80
	winSync             = 0x100000
	winDelete           = 0x10000
	winOpen             = 1 // NT FILE_OPEN (OPEN_EXISTING)
	winCreate           = 2 // NT FILE_CREATE (CREATE_NEW, never replace)
	winDirectory        = 1
	winNonDirectory     = 0x40
)

// A single component relative to an already-open directory. No path-based
// fallback: absolute CreateFileW after a preflight could traverse a new mount.
func winOpenAt(parent *os.File, name string, access, share, disposition, kind uint32) (*os.File, error) {
	if name == "" || strings.HasPrefix(name, "$") || strings.ContainsAny(name, `\/:`) || !validWindowsPermissionRule(`C:\`+name) {
		return nil, winPermissionDenied
	}
	buf, err := syscall.UTF16FromString(name)
	if err != nil {
		return nil, winPermissionDenied
	}
	u := winUnicode{uint16(2 * (len(buf) - 1)), uint16(2 * len(buf)), &buf[0]}
	oa := winObjectAttrs{root: syscall.Handle(parent.Fd()), name: &u, flags: 0x40 | 0x1000} // OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE
	oa.size = uint32(unsafe.Sizeof(oa))
	var ioStatus [2]uintptr
	var h syscall.Handle
	status, _, _ := winNtCreate.Call(uintptr(unsafe.Pointer(&h)), uintptr(access|winReadAttrs|winSync), uintptr(unsafe.Pointer(&oa)), uintptr(unsafe.Pointer(&ioStatus)), 0, syscall.FILE_ATTRIBUTE_NORMAL, uintptr(share), uintptr(disposition), uintptr(kind|0x20|winOpenReparsePoint), 0, 0)
	runtime.KeepAlive(parent)
	runtime.KeepAlive(oa)
	runtime.KeepAlive(buf)
	if uint32(status) == 0xc0000034 {
		return nil, os.ErrNotExist
	} // STATUS_OBJECT_NAME_NOT_FOUND only
	if status != 0 {
		return nil, winPermissionDenied
	}
	return os.NewFile(uintptr(h), name), nil
}

func winGuidName(h syscall.Handle) (string, error) {
	var b [4096]uint16
	n, _, _ := winFinalName.Call(uintptr(h), uintptr(unsafe.Pointer(&b[0])), uintptr(len(b)), 1) // NORMALIZED | VOLUME_NAME_GUID
	if n == 0 || n >= uintptr(len(b)) {
		return "", winPermissionDenied
	}
	return syscall.UTF16ToString(b[:n]), nil
}

// A mounted volume may have several drive letters or directory mount points.
// Reject all of them if it's not mounted at this single drive root. A SUBST
// subdirectory also fails the normalized GUID-root check.
func winSingleMount(root, guid string) bool {
	if !winVolumeRoot.MatchString(guid) {
		return false
	}
	p, _ := syscall.UTF16PtrFromString(guid)
	var paths [512]uint16
	var n uint32
	ok, _, _ := winVolumePaths.Call(uintptr(unsafe.Pointer(p)), uintptr(unsafe.Pointer(&paths[0])), uintptr(len(paths)), uintptr(unsafe.Pointer(&n)))
	// A single drive root is exactly five WCHARs: C, colon, backslash, NUL, NUL.
	// Reject partial, unexpected length or additional aliases; never infer mounts.
	return ok != 0 && n == 5 && paths[3] == 0 && paths[4] == 0 && syscall.UTF16ToString(paths[:3]) == root
}

type winID struct{ volume, high, low uint32 }
type winPin struct {
	f              *os.File
	path, guidPath string
	id             winID
	dir            bool
}

func (p *winPin) inspect() (syscall.ByHandleFileInformation, error) {
	h := syscall.Handle(p.f.Fd())
	defer runtime.KeepAlive(p)
	var i syscall.ByHandleFileInformation
	typ, err := syscall.GetFileType(h)
	if err != nil || typ != syscall.FILE_TYPE_DISK || syscall.GetFileInformationByHandle(h, &i) != nil {
		return i, winPermissionDenied
	}
	dir := i.FileAttributes&syscall.FILE_ATTRIBUTE_DIRECTORY != 0
	// Deny reparse points (including junctions/placeholders), device and offline files.
	if i.FileAttributes&(syscall.FILE_ATTRIBUTE_REPARSE_POINT|0x40|0x1000) != 0 || (!dir && i.NumberOfLinks != 1) || (i.FileIndexHigh == 0 && i.FileIndexLow == 0) {
		return i, winPermissionDenied
	}
	actual, err := winGuidName(h)
	if err != nil || actual != p.guidPath {
		return i, winPermissionDenied
	}
	id := winID{i.VolumeSerialNumber, i.FileIndexHigh, i.FileIndexLow}
	if p.id != (winID{}) && (id != p.id || dir != p.dir) {
		return i, winPermissionDenied
	}
	if dir {
		var flags uint32
		ok, _, _ := winHandleInfoEx.Call(uintptr(h), 23, uintptr(unsafe.Pointer(&flags)), 4)
		if ok == 0 || flags != 0 {
			return i, winPermissionDenied
		}
	} // FileCaseSensitiveInfo
	p.id, p.dir = id, dir
	return i, nil
}

type winWalk struct{ dirs map[string]*winPin }

func (w *winWalk) close() {
	for _, d := range w.dirs {
		d.f.Close()
	}
}
func (w *winWalk) verify() error {
	for _, d := range w.dirs {
		if _, err := d.inspect(); err != nil {
			return err
		}
		if len(d.path) == 3 && !winSingleMount(d.path, d.guidPath) {
			return winPermissionDenied
		}
	}
	return nil
}
func (w *winWalk) dir(path string) (*winPin, error) {
	if !validWindowsPermissionRule(path) || path[0] < 'A' || path[0] > 'Z' {
		return nil, winPermissionDenied
	}
	if d := w.dirs[path]; d != nil {
		return d, nil
	}
	if w.dirs == nil {
		w.dirs = make(map[string]*winPin)
	}
	var p *winPin
	if len(path) == 3 {
		u, _ := syscall.UTF16PtrFromString(path)
		t, _, _ := winDriveType.Call(uintptr(unsafe.Pointer(u)))
		if t != 2 && t != 3 {
			return nil, winPermissionDenied
		}
		h, err := syscall.CreateFile(u, 1|0x20|winReadAttrs, syscall.FILE_SHARE_READ, nil, syscall.OPEN_EXISTING, syscall.FILE_FLAG_BACKUP_SEMANTICS|syscall.FILE_FLAG_OPEN_REPARSE_POINT, 0)
		if err != nil {
			return nil, winPermissionDenied
		}
		f := os.NewFile(uintptr(h), path)
		guid, err := winGuidName(h)
		var fs [32]uint16
		ok, _, _ := winVolumeInfo.Call(uintptr(h), 0, 0, 0, 0, 0, uintptr(unsafe.Pointer(&fs[0])), uintptr(len(fs)))
		if err != nil || !winSingleMount(path, guid) || ok == 0 || syscall.UTF16ToString(fs[:]) != "NTFS" {
			f.Close()
			return nil, winPermissionDenied
		}
		p = &winPin{f: f, path: path, guidPath: guid}
	} else {
		parent, err := w.dir(filepath.Dir(path))
		if err != nil {
			return nil, err
		}
		p, err = parent.child(filepath.Base(path), winDirectory)
		if err != nil {
			return nil, err
		}
	}
	if _, err := p.inspect(); err != nil || !p.dir || len(w.dirs) >= 2048 {
		p.f.Close()
		return nil, winPermissionDenied
	}
	w.dirs[path] = p
	return p, nil
}
func (p *winPin) childPin(f *os.File, name string) *winPin {
	return &winPin{f: f, path: filepath.Join(p.path, name), guidPath: strings.TrimSuffix(p.guidPath, `\`) + `\` + name}
}
func (p *winPin) child(name string, kind uint32) (*winPin, error) {
	access := uint32(1)
	if kind == winDirectory {
		access |= 0x20
	} // FILE_TRAVERSE
	f, err := winOpenAt(p.f, name, access, syscall.FILE_SHARE_READ, winOpen, kind)
	if err != nil {
		return nil, err
	}
	c := p.childPin(f, name)
	if _, err = c.inspect(); err != nil || !p.exactEntry(name, c) {
		f.Close()
		return nil, winPermissionDenied
	}
	return c, nil
}

// Query the parent's directory record, not the name used to open the child.
// Compare both its stored long spelling and NTFS ID. A private enumeration
// handle is needed: NT remembers the *first* search pattern on each handle.
func (p *winPin) exactEntry(name string, child *winPin) bool {
	if child.id.volume != p.id.volume {
		return false
	}
	h, _, _ := winReopen.Call(p.f.Fd(), 1, syscall.FILE_SHARE_READ, syscall.FILE_FLAG_BACKUP_SEMANTICS|syscall.FILE_FLAG_OPEN_REPARSE_POINT)
	runtime.KeepAlive(p)
	if syscall.Handle(h) == syscall.InvalidHandle {
		return false
	}
	defer syscall.CloseHandle(syscall.Handle(h))
	buf, err := syscall.UTF16FromString(name)
	if err != nil {
		return false
	}
	u := winUnicode{uint16((len(buf) - 1) * 2), uint16(len(buf) * 2), &buf[0]}
	// FILE_ID_FULL_DIR_INFORMATION: six LARGE_INTEGERs follow the two
	// ULONG indices; after the attributes, lengths and padding comes FileId.
	var rec struct {
		indices                       [2]uint32
		timesAndSizes                 [6]uint64
		attrs, nameBytes, eaSize, pad uint32
		id                            uint64
		name                          [256]uint16
	}
	var ios [2]uintptr
	status, _, _ := winNtQueryDir.Call(h, 0, 0, 0, uintptr(unsafe.Pointer(&ios)), uintptr(unsafe.Pointer(&rec)), unsafe.Sizeof(rec), 38, 1, uintptr(unsafe.Pointer(&u)), 1)
	runtime.KeepAlive(buf)
	return status == 0 && rec.nameBytes > 0 && rec.nameBytes <= uint32(len(rec.name)*2) && rec.nameBytes%2 == 0 && ios[1] >= unsafe.Offsetof(rec.name)+uintptr(rec.nameBytes) && rec.id == uint64(child.id.high)<<32|uint64(child.id.low) && syscall.UTF16ToString(rec.name[:rec.nameBytes/2]) == name
}

//go:build linux && hnm_ubuntu && (amd64 || arm64)

package client

import (
	"bytes"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"unicode"
	"unicode/utf8"
	"unsafe"
)

var errPermissionPath = errors.New("无法核验本机目录或文件权限，已拒绝访问")

// Linux UAPI, identical on the two supported Ubuntu architectures. No fallback
// to open(2) on kernels/seccomp profiles without the required resolve flags.
const (
	permissionOpenat2    = 437
	permissionOPath      = 0x200000
	permissionNoXdev     = 0x01
	permissionNoSymlinks = 0x04 // also rejects magic links
	permissionBeneath    = 0x08
)

func permissionOpen(dir *os.File, name string, flags int) (*os.File, error) {
	fd := -100 // AT_FDCWD; only used for absolute mountpoints
	resolve := permissionNoSymlinks
	if dir != nil {
		fd = int(dir.Fd())
		resolve |= permissionBeneath | permissionNoXdev
	}
	c, err := syscall.BytePtrFromString(name)
	if err != nil {
		return nil, errPermissionPath
	}
	how := [3]uint64{uint64(flags | syscall.O_CLOEXEC), 0, uint64(resolve)}
	n, _, errno := syscall.Syscall6(permissionOpenat2, uintptr(fd), uintptr(unsafe.Pointer(c)), uintptr(unsafe.Pointer(&how)), unsafe.Sizeof(how), 0, 0)
	runtime.KeepAlive(dir)
	if errno != 0 {
		return nil, errPermissionPath
	}
	return os.NewFile(n, name), nil
}

func permissionWithin(path, root string) bool {
	return root == "/" || path == root || strings.HasPrefix(path, root+"/")
}
func permissionPathValid(path string) bool {
	if !filepath.IsAbs(path) || filepath.Clean(path) != path || len(path) > 2048 || !utf8.ValidString(path) || strings.IndexFunc(path, unicode.IsControl) >= 0 {
		return false
	}
	for part := range strings.SplitSeq(path, "/") {
		if s := strings.TrimSpace(part); s == "." || s == ".." {
			return false
		}
	}
	return true
}

// Mount IDs, not st_dev alone: bind mounts share a device number. Reject
// sub-tree mounts and ambiguous duplicate whole-filesystem mounts. Only offer
// whole-volume picker formats. File operations use the narrower ext policy.
type permissionMount struct{ id, dev, root, path, kind, source string }
type permissionMounts struct {
	rows   []permissionMount
	whole  map[string]int
	byPath map[string]permissionMount
}

var mountUnescape = strings.NewReplacer(`\040`, " ", `\011`, "\t", `\012`, "\n", `\134`, `\`)

func permissionMountTable() (*permissionMounts, error) {
	f, err := os.Open("/proc/self/mountinfo")
	if err != nil {
		return nil, errPermissionPath
	}
	defer f.Close()
	const max = 4 << 20
	b, err := io.ReadAll(io.LimitReader(f, max+1))
	if err != nil || len(b) > max {
		return nil, errPermissionPath
	}
	return parsePermissionMounts(b)
}
func parsePermissionMounts(b []byte) (*permissionMounts, error) {
	t := &permissionMounts{whole: map[string]int{}, byPath: map[string]permissionMount{}}
	for line := range strings.Lines(string(b)) {
		left, right, ok := strings.Cut(line, " - ")
		a, z := strings.Split(left, " "), strings.Split(strings.TrimSpace(right), " ")
		if !ok || len(a) < 6 || len(z) < 3 || len(t.rows) >= 16384 {
			return nil, errPermissionPath
		}
		m := permissionMount{a[0], a[2], mountUnescape.Replace(a[3]), mountUnescape.Replace(a[4]), z[0], mountUnescape.Replace(z[1])}
		t.rows = append(t.rows, m)
		if _, ok := t.byPath[m.path]; ok {
			t.byPath[m.path] = permissionMount{}
		} else {
			t.byPath[m.path] = m
		}
		if m.root == "/" {
			t.whole[m.dev]++
		}
	}
	if len(t.rows) == 0 {
		return nil, errPermissionPath
	}
	return t, nil
}

// Picker eligibility only; not an operational file permission.
func (t *permissionMounts) usable(m permissionMount) bool {
	if m.root != "/" || t.whole[m.dev] != 1 || !permissionPathValid(m.path) {
		return false
	}
	for _, blocked := range []string{"/dev", "/proc", "/sys"} {
		if permissionWithin(m.path, blocked) {
			return false
		}
	}
	if permissionWithin(m.path, "/run") && !permissionWithin(m.path, "/run/media") {
		return false
	}
	switch m.kind {
	case "ext2", "ext3", "ext4", "xfs", "btrfs", "vfat", "exfat", "ntfs3", "ntfs", "fuseblk", "fuse.ntfs-3g":
	default:
		return false
	}
	return strings.HasPrefix(m.source, "/dev/")
}
func (t *permissionMounts) at(path string) (permissionMount, error) {
	for {
		if m, ok := t.byPath[path]; ok {
			if m.id != "" {
				return m, nil
			}
			break
		}
		parent := filepath.Dir(path)
		if parent == path {
			break
		}
		path = parent
	}
	return permissionMount{}, errPermissionPath
}
func permissionProcFD(f *os.File) string {
	return "/proc/self/fd/" + strconv.FormatUint(uint64(f.Fd()), 10)
}
func permissionNamed(f *os.File, path string) bool {
	name, err := os.Readlink(permissionProcFD(f))
	runtime.KeepAlive(f)
	return err == nil && name == path
}
func (m permissionMount) pin() (*os.File, error) {
	mp, err := permissionOpen(nil, m.path, permissionOPath|syscall.O_DIRECTORY)
	if err != nil {
		return nil, err
	}
	// Validate the live pinned mount against the namespace snapshot before any
	// traversal. A replaced/stacked mount must not inherit the old approval.
	b, err := os.ReadFile("/proc/self/fdinfo/" + strconv.FormatUint(uint64(mp.Fd()), 10))
	if err != nil || !bytes.Contains(b, []byte("\nmnt_id:\t"+m.id+"\n")) {
		mp.Close()
		return nil, errPermissionPath
	}
	return mp, nil
}
func (m permissionMount) openDir(path string) (*os.File, error) {
	mp, err := m.pin()
	if err != nil {
		return nil, err
	}
	defer mp.Close()
	rel, err := filepath.Rel(m.path, path)
	if err != nil {
		return nil, errPermissionPath
	}
	d, err := permissionOpen(mp, rel, permissionOPath|syscall.O_DIRECTORY)
	if err != nil {
		return nil, err
	}
	if !permissionNamed(d, path) {
		d.Close()
		return nil, errPermissionPath
	}
	return d, nil
}

// FS_IOC_GETFLAGS needs a readable descriptor (not O_PATH). Opening "."
// relative to the pinned directory cannot follow a mutable pathname.
func permissionDirFlags(d *os.File, flags *uint64) error {
	f, err := permissionOpen(d, ".", syscall.O_RDONLY|syscall.O_DIRECTORY)
	if err != nil {
		return err
	}
	defer f.Close()
	_, _, e := syscall.Syscall(syscall.SYS_IOCTL, f.Fd(), 0x80086601, uintptr(unsafe.Pointer(flags)))
	if e != 0 {
		return errPermissionPath
	}
	return nil
}

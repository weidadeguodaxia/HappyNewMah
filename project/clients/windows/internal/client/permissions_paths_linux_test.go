//go:build linux && hnm_ubuntu && (amd64 || arm64)

package client

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"syscall"
	"testing"
	"unsafe"
)

// TMPDIR may be tmpfs in CI. Run operational acceptance with TMPDIR on an
// actual ext filesystem, never by turning off mount or inode checks in tests.
func pathsShare(t *testing.T) string {
	t.Helper()
	home := t.TempDir()
	var fs syscall.Statfs_t
	if err := syscall.Statfs(home, &fs); err != nil {
		t.Fatal(err)
	}
	if fs.Type != 0xef53 {
		t.Skip("needs ext-backed TMPDIR")
	}
	t.Setenv("HOME", home)
	share, err := UbuntuShare()
	if err != nil {
		t.Fatal(err)
	}
	mustPath(t, os.Mkdir(share, 0700))
	return share
}
func mustPath(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func pathCmd(action, path string) Command { return command(action, map[string]any{"path": path}) }
func pathRows(result map[string]any, key string) []string {
	var names []string
	for _, row := range result[key].([]map[string]any) {
		names = append(names, row["name"].(string))
	}
	return names
}
func denyPath(t *testing.T, p *devicePermissions, action, path string) {
	t.Helper()
	if err := checkPermissionFile(p, action, map[string]any{"path": path}); err == nil {
		t.Errorf("admitted %s %s", action, path)
	}
	if v, err := executePermissionFile(t.Context(), p, pathCmd(action, path)); err == nil || v != nil {
		t.Errorf("executed %s %s: %v, %v", action, path, v, err)
	}
}

func TestPermissionPathsScoped(t *testing.T) {
	s := pathsShare(t)
	join := func(name string) string { return filepath.Join(s, name) }
	hidden := join("hidden")
	readable := join("hidden-sibling")
	for _, d := range []string{hidden, readable} {
		mustPath(t, os.Mkdir(d, 0700))
	}
	txt := filepath.Join(readable, "note")
	mustPath(t, os.WriteFile(txt, []byte("hello"), 0600))
	private := filepath.Join(hidden, "note")
	mustPath(t, os.WriteFile(private, []byte("private"), 0600))
	outside := filepath.Join(filepath.Dir(s), "outside")
	mustPath(t, os.WriteFile(outside, []byte("outside"), 0600))
	mustPath(t, os.Link(private, join("hard")))
	mustPath(t, os.Symlink(outside, join("link")))
	mustPath(t, os.Symlink(hidden, join("dirlink")))
	mustPath(t, syscall.Mkfifo(join("fifo"), 0600))
	p := &devicePermissions{Protect: true, Directories: []permissionDirectory{{hidden, "none"}, {readable, "readonly"}}}
	mustPath(t, checkPermissionFile(p, "fs.read", map[string]any{"path": txt}))
	v, err := executePermissionFile(t.Context(), p, command("fs.read", map[string]any{"path": txt, "maxBytes": 3}))
	mustPath(t, err)
	if !reflect.DeepEqual(v, map[string]any{"content": "hel", "truncated": true}) {
		t.Fatal(v)
	}
	v, err = executePermissionFile(t.Context(), p, pathCmd("fs.list", s))
	mustPath(t, err)
	if names := pathRows(v.(map[string]any), "entries"); !slices.Equal(names, []string{"hidden-sibling"}) {
		t.Fatal(names)
	}
	for _, path := range []string{private, outside, join("link"), join("dirlink/note"), join("hard"), join("fifo"), s + "/hidden/../hidden-sibling/note", s, readable} {
		denyPath(t, p, "fs.read", path)
	}
	for _, path := range []string{filepath.Dir(s), hidden, join("dirlink"), txt} {
		denyPath(t, p, "fs.list", path)
	}
	for _, rule := range []string{filepath.Dir(s), join("dirlink"), join("missing")} {
		denyPath(t, &devicePermissions{Protect: true, Directories: []permissionDirectory{{rule, "none"}}}, "fs.read", txt)
	}
	for _, action := range []string{"files.upload", "files.download", "fs.move", "fs.delete"} {
		denyPath(t, p, action, txt)
	}
	denyPath(t, nil, "fs.read", txt)
	// A dormant rule is not a grant or a denial. The share boundary remains.
	p.Protect = false
	mustPath(t, checkPermissionFile(p, "fs.list", map[string]any{"path": hidden}))
	denyPath(t, p, "fs.read", outside)
	for _, bad := range []any{0, 32769, nil, "3"} {
		if _, err = executePermissionFile(t.Context(), p, command("fs.read", map[string]any{"path": txt, "maxBytes": bad})); err == nil {
			t.Fatal(bad)
		}
	}
	mustPath(t, os.WriteFile(txt, []byte("a\x00b"), 0600))
	if _, err = executePermissionFile(t.Context(), p, pathCmd("fs.read", txt)); err == nil {
		t.Fatal("returned binary")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = executePermissionFile(ctx, p, pathCmd("fs.list", s)); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestPermissionPathsPinned(t *testing.T) {
	s := pathsShare(t)
	for _, action := range []string{"fs.read", "fs.list"} {
		t.Run(action, func(t *testing.T) {
			path := filepath.Join(s, action)
			if action == "fs.read" {
				mustPath(t, os.WriteFile(path, []byte("first"), 0600))
			} else {
				mustPath(t, os.Mkdir(path, 0700))
			}
			p := &devicePermissions{Protect: true}
			old, err := openPermissionTarget(p, action, path)
			mustPath(t, err)
			defer old.f.Close()
			mustPath(t, os.Rename(path, path+"-moved"))
			mustPath(t, os.Symlink(filepath.Dir(s), path))
			if v, err := old.execute(t.Context(), action, 8); err == nil || v != nil {
				t.Fatalf("returned replaced object: %v", v)
			}
			denyPath(t, p, action, path)
		})
	}
}
func TestPermissionPathsPicker(t *testing.T) {
	s := pathsShare(t)
	base := filepath.Dir(s)
	m, err := permissionMountTable()
	mustPath(t, err)
	volume, err := m.at(base)
	mustPath(t, err)
	v, err := browsePermissionDirectories("")
	mustPath(t, err)
	if !slices.Contains(pathRows(v, "directories"), volume.path) {
		t.Fatal("actual mount missing", v)
	}
	mustPath(t, os.Mkdir(filepath.Join(base, "another"), 0700))
	mustPath(t, os.Symlink(s, filepath.Join(base, "dirlink")))
	mustPath(t, os.WriteFile(filepath.Join(base, "file"), nil, 0600))
	v, err = browsePermissionDirectories(base)
	mustPath(t, err)
	if !slices.Equal(pathRows(v, "directories"), []string{filepath.Base(s), "another"}) {
		t.Fatal(v)
	}
	for _, p := range []string{"/proc", filepath.Join(base, "dirlink"), base + "/../", filepath.Join(base, "file"), filepath.Join(base, "absent")} {
		if v, err = browsePermissionDirectories(p); err == nil || v != nil {
			t.Fatal(p, v)
		}
	}
	for i := 0; i < permissionScan+5; i++ {
		mustPath(t, os.Mkdir(filepath.Join(s, fmt.Sprintf("folder-%03d", i)), 0700))
	}
	v, err = browsePermissionDirectories(s)
	mustPath(t, err)
	if v["truncated"] != true || len(pathRows(v, "directories")) > permissionScan {
		t.Fatal("unbounded picker")
	}
	r, err := executePermissionFile(t.Context(), &devicePermissions{Protect: true}, pathCmd("fs.list", s))
	mustPath(t, err)
	if r.(map[string]any)["truncated"] != true {
		t.Fatal("unbounded list")
	}
}

// FS_CASEFOLD_FL can only be set on an empty directory of an ext4 filesystem
// created with the casefold feature. Never change the host filesystem features.
func TestPermissionPathsLiveCasefold(t *testing.T) {
	s := pathsShare(t)
	path := filepath.Join(s, "folded")
	mustPath(t, os.Mkdir(path, 0700))
	f, err := os.Open(path)
	mustPath(t, err)
	defer f.Close()
	var flags uint64
	mustPath(t, permissionDirFlags(f, &flags))
	flags |= 0x40000000
	_, _, e := syscall.Syscall(syscall.SYS_IOCTL, f.Fd(), 0x40086602, uintptr(unsafe.Pointer(&flags)))
	if e == syscall.EOPNOTSUPP || e == syscall.ENOTTY || e == syscall.EINVAL {
		t.Skip("test filesystem lacks ext4 casefold feature")
	}
	if e != 0 {
		t.Fatal(e)
	}
	private := filepath.Join(path, "Private")
	mustPath(t, os.Mkdir(private, 0700))
	mustPath(t, os.WriteFile(filepath.Join(private, "note"), []byte("private"), 0600))
	p := &devicePermissions{Protect: true, Directories: []permissionDirectory{{private, "none"}}}
	denyPath(t, p, "fs.read", filepath.Join(path, "PRIVATE", "note"))
	denyPath(t, p, "fs.list", path)
	denyPath(t, p, "fs.list", s)
}
func TestPermissionPathsMountRules(t *testing.T) {
	parse := func(item string) *permissionMounts {
		m, err := parsePermissionMounts([]byte("1 0 8:1 / / rw - ext4 /dev/disk rw\n" + item))
		mustPath(t, err)
		return m
	}
	for _, kind := range []string{"vfat", "exfat", "ntfs3", "fuseblk"} {
		m := parse("2 1 8:2 / /media/USB\\040Disk rw - " + kind + " /dev/sdb1 rw\n")
		row, err := m.at("/media/USB Disk/music")
		mustPath(t, err)
		if !m.usable(row) || permissionExt(row) {
			t.Fatal(kind)
		}
	}
	for _, line := range []string{"2 1 8:1 /private /alias rw - ext4 /dev/disk rw\n", "2 1 8:1 / /alias rw - ext4 /dev/disk rw\n", "2 1 0:3 / /alias rw - proc proc rw\n", "2 1 8:2 / /alias rw - fuseblk fabricated rw\n"} {
		m := parse(line)
		row, err := m.at("/alias/dir")
		mustPath(t, err)
		if m.usable(row) {
			t.Fatal(line)
		}
	}
	if permissionExactFlags(0x40080000) || !permissionExactFlags(0x00080000) {
		t.Fatal("FS_CASEFOLD_FL")
	}
}

// Exercise actual same-device bind aliases without touching the parent's
// mount namespace. A runner without mount privileges skips only this test.
func TestPermissionPathsBind(t *testing.T) {
	if os.Getenv("HNM_PATH_BIND_CHILD") != "1" {
		cmd := exec.Command(os.Args[0], "-test.run=^TestPermissionPathsBind$", "-test.v")
		cmd.SysProcAttr = &syscall.SysProcAttr{Cloneflags: syscall.CLONE_NEWNS}
		cmd.Env = append(os.Environ(), "HNM_PATH_BIND_CHILD=1")
		b, err := cmd.CombinedOutput()
		if errors.Is(err, syscall.EPERM) {
			t.Skip("private mount namespaces unavailable")
		}
		if err != nil {
			t.Fatalf("%v: %s", err, b)
		}
		if strings.Contains(string(b), "--- SKIP") {
			t.Skip(string(b))
		}
		return
	}
	// Even if the environment marker is set accidentally, never modify a shared namespace.
	ours, err := os.Readlink("/proc/self/ns/mnt")
	mustPath(t, err)
	parent, err := os.Readlink(fmt.Sprintf("/proc/%d/ns/mnt", os.Getppid()))
	mustPath(t, err)
	if ours == parent {
		t.Fatal("test requires isolated namespace")
	}
	err = syscall.Mount("", "/", "", syscall.MS_REC|syscall.MS_PRIVATE, "")
	if errors.Is(err, syscall.EPERM) {
		t.Skip("no private mount privileges")
	}
	mustPath(t, err)
	s := pathsShare(t)
	p := &devicePermissions{Protect: true}
	data := filepath.Join(s, "data")
	alias := filepath.Join(filepath.Dir(s), "alias")
	nested := filepath.Join(s, "forward")
	for _, path := range []string{data, alias, nested} {
		mustPath(t, os.Mkdir(path, 0700))
	}
	txt := filepath.Join(data, "note")
	mustPath(t, os.WriteFile(txt, []byte("hello"), 0600))
	for _, target := range []string{alias, nested} {
		mustPath(t, syscall.Mount(data, target, "", syscall.MS_BIND, ""))
		defer syscall.Unmount(target, 0)
	}
	denyPath(t, p, "fs.list", nested)
	denyPath(t, p, "fs.read", filepath.Join(nested, "note"))
	if _, err = browsePermissionDirectories(alias); err == nil {
		t.Fatal("picker followed bind")
	}
	p.Directories = []permissionDirectory{{alias, "none"}}
	denyPath(t, p, "fs.read", txt)
	denyPath(t, p, "fs.list", s)
}

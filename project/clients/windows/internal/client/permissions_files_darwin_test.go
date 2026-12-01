package client

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"testing"
	"unsafe"
)

func macMust(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func macFixture(t *testing.T) string {
	t.Helper()
	home, err := filepath.EvalSymlinks(t.TempDir())
	macMust(t, err)
	t.Setenv("HOME", home)
	var fs syscall.Statfs_t
	macMust(t, syscall.Statfs(home, &fs))
	if macCString(fs.Fstypename[:]) != "apfs" {
		t.Skip("scoped operations require local APFS TMPDIR")
	}
	share, err := UbuntuShare()
	macMust(t, err)
	macMust(t, os.Mkdir(share, 0700))
	return share
}
func macNames(rows map[string]any, key string) []string {
	var names []string
	for _, r := range rows[key].([]map[string]any) {
		names = append(names, r["name"].(string))
	}
	return names
}
func macCmd(action, path string) Command { return command(action, map[string]any{"path": path}) }
func macDeny(t *testing.T, p *devicePermissions, action, path string) {
	t.Helper()
	if checkPermissionFile(p, action, map[string]any{"path": path}) == nil {
		t.Fatalf("admitted %s %q", action, path)
	}
	if result, err := executePermissionFile(t.Context(), p, macCmd(action, path)); err == nil || result != nil {
		t.Fatalf("executed %s %q: %v, %v", action, path, result, err)
	}
}
func macFinderAlias(t *testing.T, path string) {
	t.Helper()
	f, err := os.OpenFile(path, os.O_RDWR, 0)
	macMust(t, err)
	defer f.Close()
	var info [32]byte
	info[8] = 0x80
	key, _ := syscall.BytePtrFromString("com.apple.FinderInfo")
	_, _, e := syscall.Syscall6(syscall.SYS_FSETXATTR, f.Fd(), uintptr(unsafe.Pointer(key)), uintptr(unsafe.Pointer(&info[0])), 32, 0, 0)
	runtime.KeepAlive(f)
	if e != 0 {
		t.Fatal(e)
	}
}
func TestMacPermissionReadList(t *testing.T) {
	s := macFixture(t)
	ro := filepath.Join(s, "allowed")
	deny := filepath.Join(ro, "denied")
	macMust(t, os.MkdirAll(deny, 0700))
	p := &devicePermissions{Protect: true, Directories: []permissionDirectory{{deny, "none"}, {ro, "readonly"}, {s, "readonly"}}}
	note := filepath.Join(ro, "note")
	secret := filepath.Join(deny, "private")
	outside := filepath.Join(filepath.Dir(s), "outside")
	for _, path := range []string{note, secret, outside} {
		macMust(t, os.WriteFile(path, []byte("hello"), 0600))
	}
	hard, link, alias, fifo := filepath.Join(ro, "hard"), filepath.Join(ro, "link"), filepath.Join(ro, "alias"), filepath.Join(ro, "fifo")
	macMust(t, os.Link(secret, hard))
	macMust(t, os.Symlink(outside, link))
	macMust(t, os.WriteFile(alias, []byte("alias data"), 0600))
	macFinderAlias(t, alias)
	macMust(t, syscall.Mkfifo(fifo, 0600))
	dirlink := filepath.Join(ro, "dirlink")
	macMust(t, os.Symlink(deny, dirlink))
	macMust(t, checkPermissionFile(p, "fs.read", map[string]any{"path": note}))
	v, err := executePermissionFile(t.Context(), p, command("fs.read", map[string]any{"path": note, "maxBytes": 3}))
	macMust(t, err)
	if !reflect.DeepEqual(v, map[string]any{"content": "hel", "truncated": true}) {
		t.Fatal(v)
	}
	v, err = executePermissionFile(t.Context(), p, macCmd("fs.list", ro))
	macMust(t, err)
	if names := macNames(v.(map[string]any), "entries"); !slices.Equal(names, []string{"note"}) {
		t.Fatal(names)
	}
	for _, path := range []string{secret, outside, hard, link, alias, fifo, dirlink + "/private", ro + "/../allowed/note", ro} {
		macDeny(t, p, "fs.read", path)
	}
	for _, path := range []string{deny, dirlink, filepath.Dir(s), note} {
		macDeny(t, p, "fs.list", path)
	}
	for _, action := range []string{"files.upload", "fs.write", "files.download", "fs.delete", "browser.open", "shell.exec"} {
		macDeny(t, p, action, note)
	}
	macDeny(t, nil, "fs.read", note)
	for _, r := range []permissionDirectory{{link, "none"}, {ro + "/missing", "none"}, {s, "unknown"}} {
		macDeny(t, &devicePermissions{Protect: true, Directories: []permissionDirectory{r}}, "fs.read", note)
	}
	p.Protect = false
	macMust(t, checkPermissionFile(p, "fs.list", map[string]any{"path": deny}))
	macDeny(t, p, "fs.read", outside)
	for _, bad := range []any{0, 32769, nil, "3"} {
		if _, err := executePermissionFile(t.Context(), p, command("fs.read", map[string]any{"path": note, "maxBytes": bad})); err == nil {
			t.Fatal(bad)
		}
	}
	for _, bad := range []string{"a\x00b", strings.Repeat("<", 10000)} {
		macMust(t, os.WriteFile(note, []byte(bad), 0600))
		if v, err := executePermissionFile(t.Context(), p, macCmd("fs.read", note)); err == nil || v != nil {
			t.Fatal("returned non-text or oversized response")
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := executePermissionFile(ctx, p, macCmd("fs.list", s)); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
func TestMacPermissionEquivalentNames(t *testing.T) {
	s := macFixture(t)
	for _, pair := range [][2]string{{"Secret", "sECRET"}, {"Caf\u00e9", "Cafe\u0301"}} {
		t.Run(pair[0], func(t *testing.T) {
			d := filepath.Join(s, pair[0])
			alias := filepath.Join(s, pair[1])
			macMust(t, os.Mkdir(d, 0700))
			a, err := os.Stat(alias)
			if os.IsNotExist(err) {
				t.Skip("volume distinguishes these names")
			}
			macMust(t, err)
			b, err := os.Stat(d)
			macMust(t, err)
			if !os.SameFile(a, b) {
				t.Fatal("different test objects")
			}
			p := &devicePermissions{Protect: true, Directories: []permissionDirectory{{alias, "none"}, {d, "readonly"}}}
			macDeny(t, p, "fs.list", d)
			macDeny(t, p, "fs.list", alias)
			v, err := executePermissionFile(t.Context(), p, macCmd("fs.list", s))
			macMust(t, err)
			for _, name := range macNames(v.(map[string]any), "entries") {
				info, err := os.Stat(filepath.Join(s, name))
				macMust(t, err)
				if os.SameFile(info, b) {
					t.Fatal("leaked equivalent spelling", name)
				}
			}
		})
	}
}
func TestMacPermissionFirmlink(t *testing.T) {
	s := macFixture(t)
	dir, err := macWalk(s, true, nil)
	macMust(t, err)
	defer dir.close()
	logical, err := macFDPath(dir.f, syscall.F_GETPATH)
	macMust(t, err)
	physical, err := macFDPath(dir.f, macPhysicalPath)
	macMust(t, err)
	const data = "/System/Volumes/Data"
	if physical == logical || !strings.HasPrefix(physical, data+"/") {
		t.Skip("TMPDIR does not cross a system/data firmlink")
	}
	for _, path := range []string{logical, physical} {
		macMust(t, checkPermissionFile(&devicePermissions{}, "fs.list", map[string]any{"path": path}))
		for _, rule := range []string{data, filepath.Dir(logical)} {
			macDeny(t, &devicePermissions{Protect: true, Directories: []permissionDirectory{{rule, "none"}}}, "fs.list", path)
		}
	}
}
func TestMacPermissionNeverCreates(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	s, err := UbuntuShare()
	macMust(t, err)
	macMust(t, os.Mkdir(s, 0700))
	dst := filepath.Join(s, "new.txt")
	existing := filepath.Join(s, "old.txt")
	macMust(t, os.WriteFile(existing, []byte("unchanged"), 0600))
	for _, p := range []*devicePermissions{nil, {}, {Protect: true}, {NoDeleteMove: true}} {
		for _, preflight := range []bool{true, false} {
			for _, name := range []string{existing, dst} {
				if v, err := permissionCreate(t.Context(), p, name, "text", preflight); err == nil || v != nil {
					t.Fatal(p, preflight, name, v, err)
				}
			}
		}
	}
	if _, err := os.Lstat(dst); !os.IsNotExist(err) {
		t.Fatal("created target", err)
	}
	b, err := os.ReadFile(existing)
	macMust(t, err)
	if string(b) != "unchanged" {
		t.Fatal("modified existing file")
	}
}

package client

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
)

// Use an isolated USERPROFILE; a native acceptance run needs a local NTFS
// test directory with canonical spelling and one mounted volume path. A broken
// implementation on that baseline must FAIL, not skip as "unavailable".
func winTestShare(t *testing.T) string {
	t.Helper()
	// Default %TEMP% is under AppData, an intentionally denied write path.
	root := os.Getenv("HNM_WINDOWS_PERMISSION_TEST_ROOT")
	if root == "" {
		var err error
		root, err = os.UserHomeDir()
		winTestOK(t, err)
	}
	home, err := os.MkdirTemp(root, "HnmPermissionTest-")
	winTestOK(t, err)
	t.Cleanup(func() {
		if err := os.RemoveAll(home); err != nil {
			t.Error(err)
		}
	})
	t.Setenv("USERPROFILE", home)
	share := filepath.Join(home, "HappyNewMah-Share")
	winTestOK(t, os.Mkdir(share, 0700))
	return share
}
func winTestOK(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func winTestNames(v map[string]any, key string) []string {
	var names []string
	for _, r := range v[key].([]map[string]any) {
		names = append(names, r["name"].(string))
	}
	return names
}
func winTestDeny(t *testing.T, p *devicePermissions, action, path string) {
	t.Helper()
	args := map[string]any{"path": path}
	if err := checkPermissionFile(p, action, args); err == nil {
		t.Errorf("admitted %s %s", action, path)
	}
	if v, err := executePermissionFile(t.Context(), p, command(action, args)); err == nil || v != nil {
		t.Errorf("executed %s %s: %v", action, path, v)
	}
}
func TestWindowsPermissionPolicyAndPicker(t *testing.T) {
	s := winTestShare(t)
	ro := filepath.Join(s, "Visible")
	hidden := filepath.Join(ro, "Private")
	winTestOK(t, os.MkdirAll(hidden, 0700))
	note := filepath.Join(ro, "note.txt")
	winTestOK(t, os.WriteFile(note, []byte("hello"), 0600))
	secret := filepath.Join(hidden, "inside.txt")
	winTestOK(t, os.WriteFile(secret, []byte("private"), 0600))
	alias := filepath.Join(ro, "hard.txt")
	winTestOK(t, os.Link(secret, alias))
	p := &devicePermissions{Protect: true, Directories: []permissionDirectory{{ro, "readonly"}, {hidden, "none"}}}
	args := map[string]any{"path": note, "maxBytes": 3}
	winTestOK(t, checkPermissionFile(p, "fs.read", args))
	v, err := executePermissionFile(t.Context(), p, command("fs.read", args))
	winTestOK(t, err)
	if !reflect.DeepEqual(v, map[string]any{"content": "hel", "truncated": true}) {
		t.Fatal(v)
	}
	v, err = executePermissionFile(t.Context(), p, command("fs.list", map[string]any{"path": ro}))
	winTestOK(t, err)
	if names := winTestNames(v.(map[string]any), "entries"); !slices.Equal(names, []string{"note.txt"}) {
		t.Fatal(names)
	}
	for _, path := range []string{secret, alias, note + ":other", filepath.Join(s, "visible", "note.txt"), filepath.Join(ro, "NOTE.txt"), strings.ToLower(s[:1]) + note[1:], filepath.Join(filepath.Dir(s), "outside.txt"), ro, s} {
		winTestDeny(t, p, "fs.read", path)
	}
	winTestDeny(t, p, "fs.list", hidden)
	winTestDeny(t, p, "fs.list", note)
	winTestDeny(t, nil, "fs.read", note)
	for _, a := range []string{"files.upload", "files.download", "fs.move", "fs.delete", "shell.exec"} {
		winTestDeny(t, p, a, note)
	}
	for _, rule := range []string{filepath.Join(s, "Missing"), filepath.Join(s, "visible"), filepath.Dir(s)} {
		winTestDeny(t, &devicePermissions{Protect: true, Directories: []permissionDirectory{{rule, "none"}}}, "fs.read", note)
	}
	for _, target := range []string{filepath.Join(hidden, "new.txt"), filepath.Join(ro, "new.txt")} {
		if _, err := permissionCreate(t.Context(), p, target, "x", false); err == nil {
			t.Fatal(target)
		}
	}
	picker, err := browsePermissionDirectories(ro)
	winTestOK(t, err)
	if names := winTestNames(picker, "directories"); !slices.Equal(names, []string{"Private"}) {
		t.Fatal(names)
	}
	row := picker["directories"].([]map[string]any)[0]
	if row["path"] != hidden || len(row) != 2 {
		t.Fatal(row)
	}
	roots, err := browsePermissionDirectories("")
	winTestOK(t, err)
	if !slices.Contains(winTestNames(roots, "directories"), s[:3]) {
		t.Fatal(roots)
	}
	for _, bad := range []string{note, `\\server\share`, `C:\..`, filepath.Join(s, "visible")} {
		if v, err := browsePermissionDirectories(bad); err == nil || v != nil {
			t.Fatal(bad, v)
		}
	}
	p.Protect = false
	winTestOK(t, checkPermissionFile(p, "fs.list", map[string]any{"path": hidden}))
	winTestDeny(t, p, "fs.list", filepath.Dir(s))
}
func TestWindowsPermissionPinAndReparse(t *testing.T) {
	s := winTestShare(t)
	folder := filepath.Join(s, "Folder")
	winTestOK(t, os.Mkdir(folder, 0700))
	note := filepath.Join(folder, "a.txt")
	winTestOK(t, os.WriteFile(note, []byte("safe"), 0600))
	p := &devicePermissions{}
	func() {
		var b winBoundary
		defer b.close()
		leaf, err := b.target(p, "fs.read", note)
		winTestOK(t, err)
		defer leaf.f.Close()
		for _, path := range []string{s, folder, note} {
			if err := os.Rename(path, path+"-moved"); err == nil {
				t.Fatalf("rename escaped pin: %s", path)
			}
		}
		winTestOK(t, b.verify())
	}()
	winTestOK(t, os.Rename(note, note+"-moved"))
	winTestDeny(t, p, "fs.read", note)
	t.Run("reparse", func(t *testing.T) {
		alias := filepath.Join(s, "Redirect")
		if err := os.Symlink(folder, alias); err != nil {
			if errors.Is(err, syscall.Errno(1314)) {
				t.Skip("Windows symlink privilege unavailable")
			}
			t.Fatal(err)
		}
		winTestDeny(t, p, "fs.list", alias)
		winTestDeny(t, p, "fs.read", filepath.Join(alias, "a.txt-moved"))
		if _, err := permissionCreate(t.Context(), p, filepath.Join(alias, "new.txt"), "no", false); err == nil {
			t.Fatal("created through a reparse point")
		}
		rows, err := browsePermissionDirectories(s)
		winTestOK(t, err)
		if slices.Contains(winTestNames(rows, "directories"), "Redirect") {
			t.Fatal(rows)
		}
	})
}
func TestWindowsPermissionNewText(t *testing.T) {
	s := winTestShare(t)
	p := &devicePermissions{NoDeleteMove: true}
	dst := filepath.Join(s, "report.txt")
	ctx := t.Context()
	_, err := permissionCreate(ctx, p, dst, "good", true)
	winTestOK(t, err)
	if _, err := os.Lstat(dst); !os.IsNotExist(err) {
		t.Fatalf("preflight side effect: %v", err)
	}
	for _, bad := range []string{".dot.txt", "note.TXT", "run.cmd", "secret.txt", "a.txt:ads", "NUL.txt", "x~1.txt"} {
		if _, err := permissionCreate(ctx, p, filepath.Join(s, bad), "no", false); err == nil {
			t.Fatal(bad)
		}
	}
	for _, bad := range []string{"a\x00b", strings.Repeat("a", 16385), "\xff"} {
		if _, err := permissionCreate(ctx, p, dst, bad, false); err == nil {
			t.Fatal("accepted invalid text")
		}
	}
	cancelCtx, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := permissionCreate(cancelCtx, p, dst, "no", false); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	var winners atomic.Int32
	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if v, err := permissionCreate(ctx, p, dst, "complete", false); err == nil {
				if !reflect.DeepEqual(v, map[string]any{"bytesWritten": 8}) {
					t.Errorf("%v", v)
				}
				winners.Add(1)
			}
		}()
	}
	wg.Wait()
	if winners.Load() != 1 {
		t.Fatalf("%d successful creates", winners.Load())
	}
	raw, err := os.ReadFile(dst)
	winTestOK(t, err)
	if string(raw) != "complete" {
		t.Fatal(string(raw))
	}
	for _, probe := range []bool{false, true} {
		for _, name := range []string{"report.txt", "REPORT.txt"} {
			if _, err := permissionCreate(ctx, p, filepath.Join(s, name), "overwrite", probe); err == nil {
				t.Fatal(name)
			}
		}
	}
}
func TestWindowsPermissionBounds(t *testing.T) {
	s := winTestShare(t)
	p := &devicePermissions{}
	path := filepath.Join(s, "text")
	for _, raw := range [][]byte{{'a', 0, 'b'}, []byte(strings.Repeat("<", 9000))} {
		winTestOK(t, os.WriteFile(path, raw, 0600))
		if _, err := executePermissionFile(t.Context(), p, command("fs.read", map[string]any{"path": path})); err == nil {
			t.Fatal("returned binary or oversized wire result")
		}
	}
	for _, max := range []any{0, 32769, nil, "3"} {
		if _, err := executePermissionFile(t.Context(), p, command("fs.read", map[string]any{"path": path, "maxBytes": max})); err == nil {
			t.Fatal(max)
		}
	}
	for i := 0; i < 201; i++ {
		winTestOK(t, os.Mkdir(filepath.Join(s, fmt.Sprintf("child-%03d", i)), 0700))
	}
	v, err := browsePermissionDirectories(s)
	winTestOK(t, err)
	if v["truncated"] != true || len(winTestNames(v, "directories")) > 200 {
		t.Fatal("unbounded picker")
	}
}

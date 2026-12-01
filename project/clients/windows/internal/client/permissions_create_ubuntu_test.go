//go:build linux && hnm_ubuntu && (amd64 || arm64)

package client

import (
	"context"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
)

func TestUbuntuExclusiveTextCreation(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	share, _ := UbuntuShare()
	ro := filepath.Join(share, "locked")
	if err := os.MkdirAll(ro, 0700); err != nil {
		t.Fatal(err)
	}
	p := &devicePermissions{NoDeleteMove: true, Protect: true, Directories: []permissionDirectory{{ro, "readonly"}}, Revision: 2}
	path := filepath.Join(share, "report.txt")
	ctx := context.Background()
	probe, err := createPermissionParent(p, path)
	if err != nil {
		if os.Getenv("HNM_REQUIRE_EXT4_TEST") == "1" {
			t.Fatal("expected verified ext filesystem", err)
		}
		t.Skip("requires a verified ext2/3/4 test filesystem (set TMPDIR)")
	}
	probe.f.Close()
	for _, target := range []string{filepath.Join(ro, "report.txt"), filepath.Join(share, ".dot.txt"), filepath.Join(share, "note.desktop"), filepath.Join(home, "outside.txt")} {
		if _, err := permissionCreate(ctx, p, target, "no", false); err == nil {
			t.Fatal(target)
		}
	}
	var successes atomic.Int32
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := permissionCreate(ctx, p, path, "complete", false); err == nil {
				successes.Add(1)
			}
		}()
	}
	wg.Wait()
	raw, err := os.ReadFile(path)
	if err != nil || string(raw) != "complete" || successes.Load() != 1 {
		t.Fatal("unexpected publish result", string(raw), err, successes.Load())
	}
	if _, err := permissionCreate(ctx, p, path, "", false); err == nil {
		t.Fatal("truncated existing file")
	}
	alias := filepath.Join(share, "alias.txt")
	if err := os.Symlink(path, alias); err != nil {
		t.Fatal(err)
	}
	if _, err := permissionCreate(ctx, p, alias, "overwrite", false); err == nil {
		t.Fatal("overwrote symlink")
	}
	c, cancel := context.WithCancel(ctx)
	cancel()
	dst := filepath.Join(share, "cancel.txt")
	if _, err := permissionCreate(c, p, dst, "never", false); err == nil {
		t.Fatal("cancel ignored")
	}
	if _, err := os.Lstat(dst); !os.IsNotExist(err) {
		t.Fatal("cancel left named file")
	}
}

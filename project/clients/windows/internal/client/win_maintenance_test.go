package client

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestWinBackupRotation(t *testing.T) {
	sign, base := testSignedRelease(t)
	root := t.TempDir()
	target := filepath.Join(root, "HappyNewMah.exe")
	old, cur := bytes.Repeat([]byte("A"), 1024), bytes.Repeat([]byte("B"), 1024)
	write := func(p string, b []byte) {
		t.Helper()
		if e := os.WriteFile(p, b, 0600); e != nil {
			t.Fatal(e)
		}
	}
	write(target, cur)
	makeTx := func(name, ver, prev string, data, backup []byte) string {
		p := filepath.Join(root, ".hnm-update-"+name)
		if e := os.Mkdir(p, 0700); e != nil {
			t.Fatal(e)
		}
		v := base
		v.Version = ver
		sum := sha256.Sum256(data)
		v.SHA256 = hex.EncodeToString(sum[:])
		v.Path = "/device/releases/" + v.SHA256 + ".exe"
		nonce := strings.Repeat("a", 48)
		b, _ := json.Marshal(updatePlan{Target: target, Nonce: nonce, PreviousVersion: prev, Release: sign(v)})
		for n, val := range map[string][]byte{"plan.json": b, "commit": []byte(nonce), "healthy": []byte(nonce), "result.txt": []byte("客户端已更新至 " + ver), "previous.exe": backup, "helper.exe": backup} {
			write(filepath.Join(p, n), val)
		}
		return p
	}
	a := makeTx("old", "0.1.1", "0.1.0", old, []byte("first"))
	b := makeTx("new", Version, "0.1.1", cur, old)
	c := makeTx("failed", "0.1.1", "0.1.0", old, old)
	os.Remove(filepath.Join(c, "healthy"))
	d := makeTx("unknown", "0.1.1", "0.1.0", old, old)
	write(filepath.Join(d, "mine.txt"), old)
	check := func(p string) error { _, e := os.Stat(p); return e }
	exists := func(p string) bool { _, e := os.Stat(p); return e == nil }
	cleanCompletedUpdates(target, target+".external", check)
	if !exists(a) {
		t.Fatal("cleaned portable directory")
	}
	write(filepath.Join(b, "previous.exe"), []byte("corrupt"))
	cleanCompletedUpdates(target, target, check)
	if !exists(a) {
		t.Fatal("removed fallback when retained copy corrupt")
	}
	write(filepath.Join(b, "previous.exe"), old)
	cleanCompletedUpdates(target, target, check)
	cleanCompletedUpdates(target, target, check)
	if exists(a) || !exists(filepath.Join(b, "previous.exe")) || exists(filepath.Join(b, "helper.exe")) || !exists(filepath.Join(c, "previous.exe")) || !exists(filepath.Join(d, "mine.txt")) {
		t.Fatal("incorrect retention")
	}
}

package client

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

type updatePlan struct {
	Target          string         `json:"target"`
	PID             uint32         `json:"pid"`
	Nonce           string         `json:"nonce"`
	PreviousVersion string         `json:"previousVersion"`
	Release         UpdateEnvelope `json:"release"`
}

// Inspect only completed transactions under the managed installation. Unknown files,
// junctions and failed/in-flight updates (possibly the only usable EXE) are left intact.
var updateFiles = map[string]bool{"plan.json": true, "ready": true, "commit": true, "healthy": true, "result.txt": true, "previous.exe": true, "helper.exe": true}

func smallText(p string, limit int64) string {
	f, e := os.Open(p)
	if e != nil {
		return ""
	}
	defer f.Close()
	b, e := io.ReadAll(io.LimitReader(f, limit+1))
	if e != nil || int64(len(b)) > limit {
		return ""
	}
	return string(b)
}

type completedUpdate struct {
	dir      string
	release  Release
	previous string
}

func completedWork(dir, target string, check func(string) error) (completedUpdate, bool) {
	var c completedUpdate
	if check(dir) != nil {
		return c, false
	}
	entries, e := os.ReadDir(dir)
	if e != nil {
		return c, false
	}
	for _, entry := range entries {
		p := filepath.Join(dir, entry.Name())
		if !updateFiles[entry.Name()] || !entry.Type().IsRegular() || check(p) != nil {
			return c, false
		}
	}
	var plan updatePlan
	if json.Unmarshal([]byte(smallText(filepath.Join(dir, "plan.json"), 16384)), &plan) != nil || !strings.EqualFold(plan.Target, target) || len(plan.Nonce) != 48 {
		return c, false
	}
	r, e := verifyReleaseForPlatform(plan.Release, runtime.GOARCH, "windows")
	if e != nil || !NewerVersion(r.Version, plan.PreviousVersion) || smallText(filepath.Join(dir, "commit"), 64) != plan.Nonce || smallText(filepath.Join(dir, "healthy"), 64) != plan.Nonce || smallText(filepath.Join(dir, "result.txt"), 128) != "客户端已更新至 "+r.Version {
		return c, false
	}
	c.previous = plan.PreviousVersion
	c.release = r
	c.dir = dir
	return c, true
}
func cleanCompletedUpdates(target, installed string, check func(string) error) {
	if !strings.EqualFold(target, installed) || check(target) != nil {
		return
	}
	root := filepath.Dir(target)
	entries, e := os.ReadDir(root)
	if e != nil {
		return
	}
	var txs []completedUpdate
	var kept completedUpdate
	for _, v := range entries {
		if !v.IsDir() || !strings.HasPrefix(v.Name(), ".hnm-update-") {
			continue
		}
		tx, ok := completedWork(filepath.Join(root, v.Name()), target, check)
		if !ok {
			continue
		}
		txs = append(txs, tx)
		if tx.release.Version == Version {
			if _, e := os.Stat(filepath.Join(tx.dir, "previous.exe")); e == nil && verifyPackage(target, tx.release) == nil {
				if kept.dir != "" {
					return
				}
				kept = tx
			}
		}
	}
	if kept.dir == "" {
		return
	}
	// Never retire an older backup on the strength of a filename alone. A completed
	// earlier update supplies a signed hash for the backup we are retaining.
	verifiedPrevious := false
	for _, tx := range txs {
		if tx.release.Version == kept.previous && verifyPackage(filepath.Join(kept.dir, "previous.exe"), tx.release) == nil {
			verifiedPrevious = true
			break
		}
	}
	for _, tx := range txs {
		if tx.dir == kept.dir {
			helper := filepath.Join(kept.dir, "helper.exe")
			if verifiedPrevious || sameExecutable(helper, filepath.Join(kept.dir, "previous.exe")) {
				_ = os.Remove(helper)
			}
			continue
		}
		if !verifiedPrevious || !NewerVersion(Version, tx.release.Version) {
			continue
		} // Keep proof files until all larger files have gone (e.g. scanner or helper locks).
		ok := true
		for _, n := range []string{"previous.exe", "helper.exe", "ready"} {
			if e := os.Remove(filepath.Join(tx.dir, n)); e != nil && !os.IsNotExist(e) {
				ok = false
			}
		}
		if ok {
			for _, n := range []string{"healthy", "result.txt", "plan.json", "commit"} {
				_ = os.Remove(filepath.Join(tx.dir, n))
			}
			_ = os.Remove(tx.dir)
		}
	}
}

func binaryDigest(p string) ([]byte, error) {
	f, e := os.Open(p)
	if e != nil {
		return nil, e
	}
	defer f.Close()
	h := sha256.New()
	_, e = io.Copy(h, f)
	return h.Sum(nil), e
}
func sameExecutable(a, b string) bool {
	x, e := binaryDigest(a)
	if e != nil {
		return false
	}
	y, e := binaryDigest(b)
	return e == nil && bytes.Equal(x, y)
}

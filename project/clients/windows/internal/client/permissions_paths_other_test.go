//go:build !windows && !darwin && (!linux || !hnm_ubuntu || (!amd64 && !arm64))

package client

import "testing"

func TestPermissionPathsUnsupported(t *testing.T) {
	p := &devicePermissions{Protect: true}
	if result, err := browsePermissionDirectories(""); err == nil || result != nil {
		t.Fatal("fictional mount roots")
	}
	if err := checkPermissionFile(p, "fs.list", map[string]any{"path": "/"}); err == nil {
		t.Fatal("admitted on unsupported platform")
	}
	if result, err := executePermissionFile(t.Context(), p, Command{Action: "fs.list"}); err == nil || result != nil {
		t.Fatal("unexpected execution")
	}
}

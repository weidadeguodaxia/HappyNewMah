//go:build linux && hnm_ubuntu

package main

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

func TestDiskRedactsPathsAndClassifies(t *testing.T) {
	rows, _, err := inventory([]byte(`{"blockdevices":[{"kname":"sdb1","pkname":"sdb","type":"part","size":123,"fstype":"ntfs","rm":true,"ro":false,"mountpoints":["/media/private-owner/private-label"]},{"kname":"sdc1","type":"part","mountpoints":[null]}]}`))
	if err != nil || len(rows) != 2 || rows[0].Parent != "sdb" || !rows[0].Mounted || rows[1].Mounted {
		t.Fatal(rows, err)
	}
	input := []byte(`{"MESSAGE":"ntfs3: sdb1: volume is dirty (private)","__REALTIME_TIMESTAMP":"1700000000000000"}
{"MESSAGE":"unrelated: permission denied for private-owner"}
{"MESSAGE":"sdb1: I/O error sector 123"}`)
	j := journal(input, false, nil, true, map[string]bool{"sdb1": true})
	if len(j.Events) != 2 || j.Events[0].Category != "dirty_filesystem" || j.Events[1].Category != "io_error" || j.Events[1].Device != "sdb1" {
		t.Fatal(j)
	}
	b, _ := json.Marshal([]any{j, rows})
	if strings.Contains(string(b), "private") || strings.Contains(string(b), "sector") {
		t.Fatal("leaked raw metadata")
	}
	if journal(nil, true, nil, false, nil).Status != "limited_visibility" || journal(nil, false, errors.New("no permission"), false, nil).Status != "unavailable" {
		t.Fatal("unknown treated as healthy")
	}
	if len(journal([]byte(`{"MESSAGE":"wrong fs type, bad option, bad superblock"}`), false, nil, false, nil).Events) != 1 {
		t.Fatal("missing generic mount rejection")
	}
}
func TestDiskProbeReadOnlyEnvironment(t *testing.T) {
	result, err := (ubuntu{}).DiskDiagnostics(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if result.(map[string]any)["inventoryStatus"] != "available" {
		t.Fatal("no inventory")
	}
	c, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err = (ubuntu{}).DiskDiagnostics(c); err == nil {
		t.Fatal("ignored cancellation")
	}
}

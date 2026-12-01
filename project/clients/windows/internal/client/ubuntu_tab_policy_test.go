//go:build linux && hnm_ubuntu

package client

import (
	"context"
	"testing"
)

func TestUbuntuTabMutationsAlwaysRequireApproval(t *testing.T) {
	e := &Engine{}
	e.enabled.Store(true)
	for _, mode := range []int{ModeStandard, ModeOrdinary, ModeUnattended} {
		e.unattended.Store(mode == ModeUnattended)
		for _, action := range []string{"browser.open", "browser.click", "browser.type", "browser.snapshot"} {
			c := Command{Action: action}
			ask := e.approvalReason(context.Background(), c, mode == ModeOrdinary) != ""
			if ubuntuScope(c) != nil || ask != (action != "browser.snapshot" || mode == ModeStandard) {
				t.Fatal(mode, action, ask)
			}
		}
	}
	if ubuntuScope(Command{Action: "shell.exec"}) == nil {
		t.Fatal("browser support must not enable shell")
	}
}

func TestUbuntuDiskApprovalAndExactContract(t *testing.T) {
	e := &Engine{}
	e.enabled.Store(true)
	c := command("disk.diagnose", map[string]any{})
	if Validate(c) != nil || ubuntuScope(c) != nil || !Sensitive(c) {
		t.Fatal("invalid action policy")
	}
	for _, mode := range []int{ModeStandard, ModeOrdinary, ModeUnattended} {
		e.unattended.Store(mode == ModeUnattended)
		if e.approvalReason(context.Background(), c, mode == ModeOrdinary) == "" {
			t.Fatal("implicit consent", mode)
		}
	}
	if Validate(command("disk.diagnose", map[string]any{"path": "/dev/sda"})) == nil {
		t.Fatal("accepted arbitrary input")
	}
}

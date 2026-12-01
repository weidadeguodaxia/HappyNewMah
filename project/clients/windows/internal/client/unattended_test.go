package client

import (
	"context"
	"path/filepath"
	"testing"
	"time"
)

func TestUnattendedIsLocalAndResetsOnStopUnbindAndRestart(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	e := NewEngine(s, &testUI{}, &testPlatform{})
	e.SetUnattended(true)
	if e.Unattended() {
		t.Fatal("unattended enabled without main switch")
	}
	e.SetEnabled(true)
	e.SetUnattended(true)
	if !e.Unattended() || e.FullControl() {
		t.Fatal("unattended must be independent of full control")
	}
	if e.controlStatus()["unattended"] != true {
		t.Fatal("missing status")
	}
	fresh := NewEngine(s, &testUI{}, &testPlatform{})
	fresh.SetEnabled(true)
	if fresh.Unattended() {
		t.Fatal("unattended persisted across launches")
	}
	e.SetEnabled(false)
	e.SetEnabled(true)
	if e.Unattended() {
		t.Fatal("main switch did not revoke unattended")
	}
	e.SetUnattended(true)
	e.Unbind()
	e.SetEnabled(true)
	if e.Unattended() {
		t.Fatal("unbind did not revoke unattended")
	}
}

func TestUnattendedSkipsRiskInspectionForEverySupportedAction(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	e := NewEngine(s, &testUI{}, &testPlatform{})
	e.SetEnabled(true)
	e.SetUnattended(true)
	// No browser/desktop inspector is available: unattended still requires no consent.
	for action := range actions {
		if reason := e.approvalReason(context.Background(), command(action, map[string]any{}), false); reason != "" {
			t.Errorf("%s still requires approval: %s", action, reason)
		}
	}
}

func TestUnattendedSensitiveActionBoundary(t *testing.T) {
	for _, c := range []Command{
		command("shell.exec", map[string]any{"command": "Remove-Item document.txt"}),
		command("desktop.key", map[string]any{"keys": []string{"SHIFT", "DELETE"}}),
		command("desktop.type", map[string]any{"text": "password\n"}),
		command("fs.write", map[string]any{"path": filepath.Join(t.TempDir(), "run.ps1"), "content": "Get-Date"}),
	} {
		t.Run(c.Action, func(t *testing.T) {
			// Without a desktop keychain, test admission directly on Ubuntu. The
			// encrypted-journal TLS integration runs in TestUbuntuPermissionsWire.
			if ubuntuDesktop {
				if permissionAdmission(&devicePermissions{Revision: 1}, c, true) == nil {
					t.Fatal("bounded operation admitted")
				}
				return
			}
			s, _ := NewStore(t.TempDir())
			ui := &testUI{}
			e := NewEngine(s, ui, &testPlatform{})
			e.SetEnabled(true)
			e.SetUnattended(true)
			e.permissions.Store(&devicePermissions{Revision: 1})
			// Approval expiry is irrelevant when no approval is requested; task expiry still applies.
			c.ApprovalExpiresAt = time.Now().Add(-time.Second).Format(time.RFC3339Nano)
			e.dispatch(context.Background(), c)
			want := "succeeded"
			if nativeDesktopPermissions {
				want = "denied"
			}
			if event := waitTerminal(t, s); event.State != want || ui.requested.Load() != 0 {
				t.Fatalf("event=%+v prompts=%d", event, ui.requested.Load())
			}
		})
	}
}

func TestUnattendedOffRestoresApprovalAndCancelsRunningTask(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	ui := &testUI{}
	p := &testPlatform{block: true}
	e := NewEngine(s, ui, p)
	e.SetEnabled(true)
	e.SetUnattended(true)
	e.dispatch(context.Background(), command("shell.exec", map[string]any{"command": "arbitrary script"}))
	deadline := time.Now().Add(time.Second)
	for p.runs.Load() == 0 && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	if p.runs.Load() != 1 {
		t.Fatal("task never started")
	}
	e.SetUnattended(false)
	if event := waitTerminal(t, s); event.State != "interrupted" {
		t.Fatal(event)
	}
	if reason := e.approvalReason(context.Background(), command("shell.exec", map[string]any{"command": "arbitrary script"}), false); reason == "" {
		t.Fatal("approval not restored")
	}
}

func TestUnattendedDoesNotBypassValidationOrExpiredTask(t *testing.T) {
	for _, expired := range []bool{false, true} {
		s, _ := NewStore(t.TempDir())
		ui := &testUI{}
		p := &testPlatform{}
		e := NewEngine(s, ui, p)
		e.SetEnabled(true)
		e.SetUnattended(true)
		params := map[string]any{"command": "whoami"}
		if !expired {
			params["unattended"] = true
		}
		c := command("shell.exec", params)
		if expired {
			c.ExpiresAt = time.Now().Add(-time.Second).Format(time.RFC3339Nano)
		}
		e.dispatch(context.Background(), c)
		if event := waitTerminal(t, s); event.State != "denied" || ui.requested.Load() != 0 || p.runs.Load() != 0 {
			t.Fatalf("event=%+v prompts=%d runs=%d", event, ui.requested.Load(), p.runs.Load())
		}
	}
}

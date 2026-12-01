package client

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestControlDefaultsOffAndMainSwitchRevokesIt(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	e := NewEngine(store, &testUI{}, &testPlatform{})
	e.SetFullControl(true)
	if e.FullControl() {
		t.Fatal("control enabled without main switch")
	}
	e.SetEnabled(true)
	e.SetFullControl(true)
	if !e.FullControl() {
		t.Fatal("local opt-in missing")
	}
	reopened := NewEngine(store, &testUI{}, &testPlatform{})
	reopened.SetEnabled(true)
	if reopened.FullControl() {
		t.Fatal("full control persisted")
	}
	e.SetEnabled(false)
	e.SetEnabled(true)
	if e.FullControl() {
		t.Fatal("main switch did not revoke full control")
	}
}
func TestFullControlRiskRulesAndOrdinaryShell(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	e := NewEngine(store, &testUI{}, &testPlatform{})
	root := t.TempDir()
	for _, command := range []string{"Get-Date", "whoami", "Get-Process | Select-Object Name,Id", "Get-Content 'C:\\Users\\test\\.ssh\\id_rsa'", "Remove-Item 'document.txt'", "rM document.txt", "& ('Remove'+'-Item') x", "Get-Date; Remove-Item x", "Invoke-Expression 'Get-Date'", "python script.py", "Get-Content id_rsa", "Get-Content auth.json", "Get-Date `; whoami", "Get-Date $(whoami)", "Get-Content *", "ipconfig /release"} {
		want := command == "Get-Date" || command == "whoami"
		if ordinaryShell(command, root) != want {
			t.Errorf("command %q ordinary=%v", command, !want)
		}
	}
	for _, cmd := range []string{"Get-Process | Select-Object Name", "Get-ChildItem -LiteralPath '" + root + "'", "Write-Output 'hello world'", "Get-Location | Out-String"} {
		if !ordinaryShell(cmd, root) {
			t.Errorf("ordinary command required consent: %s", cmd)
		}
	}
	for _, tc := range []struct {
		action string
		params map[string]any
		prompt bool
	}{
		{"fs.write", map[string]any{"path": filepath.Join(root, "note.txt"), "content": "hello"}, false},
		{"fs.write", map[string]any{"path": filepath.Join(root, "run.ps1"), "content": "Get-Date"}, true},
		{"fs.write", map[string]any{"path": filepath.Join(root, "run.exe. "), "content": "test"}, true},
		{"fs.write", map[string]any{"path": filepath.Join(root, "PROGRA~1", "config.txt"), "content": "test"}, true},
		{"files.upload", map[string]any{"path": filepath.Join(root, "note.txt"), "transferId": testID}, false},
		{"fs.read", map[string]any{"path": filepath.Join(root, ".ssh", "id_ed25519")}, true},
		{"desktop.key", map[string]any{"keys": []string{"SHIFT", "DELETE"}}, true},
		{"desktop.key", map[string]any{"keys": []string{"CTRL", "D"}}, true},
		{"shell.exec", map[string]any{"command": "Get-Date"}, false},
		{"shell.exec", map[string]any{"command": "Remove-Item x"}, true},
	} {
		if reason := e.approvalReason(context.Background(), command(tc.action, tc.params), true); (reason != "") != tc.prompt {
			t.Errorf("action=%s reason=%q", tc.action, reason)
		}
	}
	path := filepath.Join(root, "note.txt")
	_ = os.WriteFile(path, []byte("keep"), 0600)
	if e.approvalReason(context.Background(), command("fs.write", map[string]any{"path": path, "content": ""}), true) == "" {
		t.Fatal("silent file clearing")
	}
}
func TestFullControlOrdinaryWriteRunsWithoutPromptAndDangerStillPrompts(t *testing.T) {
	for _, full := range []bool{false, true} {
		store, _ := NewStore(t.TempDir())
		ui := &testUI{}
		e := NewEngine(store, ui, &testPlatform{})
		e.SetEnabled(true)
		e.SetFullControl(full)
		path := filepath.Join(t.TempDir(), "note.txt")
		e.dispatch(context.Background(), command("fs.write", map[string]any{"path": path, "content": "hello"}))
		event := waitTerminal(t, store)
		if full {
			if event.State != "succeeded" || ui.requested.Load() != 0 {
				t.Fatal(event)
			}
		} else if event.State != "denied" || ui.requested.Load() != 1 {
			t.Fatal(event)
		}
	}
	store, _ := NewStore(t.TempDir())
	ui := &testUI{}
	e := NewEngine(store, ui, &testPlatform{})
	e.SetEnabled(true)
	e.SetFullControl(true)
	e.dispatch(context.Background(), command("shell.exec", map[string]any{"command": "Remove-Item document.txt"}))
	if event := waitTerminal(t, store); event.State != "denied" || ui.requested.Load() != 1 {
		t.Fatal(event)
	}
}
func TestApprovalDeadlineCountsElapsedTimeAndCannotBeExtended(t *testing.T) {
	now := time.Now()
	c := command("shell.exec", map[string]any{"command": "whoami"})
	c.ApprovalExpiresAt = now.Add(17 * time.Second).Format(time.RFC3339Nano)
	d, err := approvalDeadline(c, now)
	if err != nil || d.Sub(now) != 17*time.Second {
		t.Fatal(d, err)
	}
	c.ApprovalExpiresAt = now.Add(time.Hour).Format(time.RFC3339Nano)
	d, err = approvalDeadline(c, now)
	if err != nil || d.Sub(now) != time.Minute {
		t.Fatal(d, err)
	}
	c.ApprovalExpiresAt = now.Add(-time.Second).Format(time.RFC3339Nano)
	store, _ := NewStore(t.TempDir())
	ui := &testUI{}
	e := NewEngine(store, ui, &testPlatform{})
	store.Begin(c)
	if e.approve(context.Background(), c) || ui.requested.Load() != 0 {
		t.Fatal("late approval was displayed")
	}
	if event := waitTerminal(t, store); event.State != "cancelled" || !strings.Contains(event.Error, "1 分钟") {
		t.Fatal(event)
	}
}

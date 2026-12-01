package client

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"
)

type deadlineUI struct {
	testUI
	deadline time.Time
}

func (u *deadlineUI) Confirm(ctx context.Context, _ string) bool {
	u.deadline, _ = ctx.Deadline()
	return true
}

type lateApprovalUI struct{ testUI }

func (u *lateApprovalUI) Confirm(ctx context.Context, _ string) bool {
	<-ctx.Done()
	return true // Simulate a late click racing with the deadline timer.
}

func TestLateApprovalCannotExtendTheServerDeadline(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	e := NewEngine(s, &lateApprovalUI{}, &testPlatform{})
	c := command("shell.exec", map[string]any{"command": "Get-Date"})
	c.ApprovalExpiresAt = time.Now().Add(30 * time.Millisecond).Format(time.RFC3339Nano)
	s.Begin(c)
	if e.approve(context.Background(), c) {
		t.Fatal("late approval accepted")
	}
	if event := waitTerminal(t, s); event.State != "cancelled" {
		t.Fatal(event)
	}
}

func TestTaskLifetimeDependsOnFileTransfer(t *testing.T) {
	for _, tc := range []struct {
		name     string
		action   string
		lifetime time.Duration
		approval int32
	}{
		{"ordinary-too-long", "shell.exec", 31 * time.Minute, 0},
		{"upload-day", "files.upload", 24 * time.Hour, 1},
		{"download-day", "files.download", 24 * time.Hour, 1},
		{"upload-too-long", "files.upload", 25 * time.Hour, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, _ := NewStore(t.TempDir())
			ui := &testUI{}
			p := &testPlatform{}
			e := NewEngine(s, ui, p)
			e.SetEnabled(true)
			params := map[string]any{"command": "whoami"}
			if tc.action != "shell.exec" {
				params = map[string]any{"path": filepath.Join(t.TempDir(), "document.txt"), "transferId": testID}
			}
			c := command(tc.action, params)
			c.ExpiresAt = time.Now().Add(tc.lifetime).UTC().Format(time.RFC3339Nano)
			e.dispatch(context.Background(), c)
			if event := waitTerminal(t, s); event.State != "denied" || ui.requested.Load() != tc.approval || p.runs.Load() != 0 {
				t.Fatalf("event=%+v approvals=%d runs=%d", event, ui.requested.Load(), p.runs.Load())
			}
		})
	}
}

func TestLocalApprovalHasIndependentOneMinuteDeadline(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	ui := &deadlineUI{}
	e := NewEngine(s, ui, &testPlatform{})
	c := command("files.upload", map[string]any{"path": filepath.Join(t.TempDir(), "file"), "transferId": testID})
	s.Begin(c)
	ctx, cancel := context.WithTimeout(context.Background(), 24*time.Hour)
	defer cancel()
	start := time.Now()
	if !e.approve(ctx, c) {
		t.Fatal("approval rejected")
	}
	remaining := ui.deadline.Sub(start)
	if remaining < time.Minute-time.Second || remaining > time.Minute+time.Second {
		t.Fatalf("local approval deadline is %s", remaining)
	}
	// A late positive UI response must never authorize a cancelled task.
	cancel()
	if e.approve(ctx, c) {
		t.Fatal("cancelled approval accepted")
	}
	if event := waitTerminal(t, s); event.State != "cancelled" {
		t.Fatal(event)
	}
}

func TestApprovalJournalFailureDoesNotPromptOrAuthorize(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	ui := &testUI{}
	ui.approved.Store(true)
	e := NewEngine(s, ui, &testPlatform{})
	e.SetEnabled(true)
	c := command("shell.exec", map[string]any{"command": "whoami"})
	s.Begin(c)
	journal := filepath.Join(s.root, "journal.bin")
	if err := os.Remove(journal); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(journal, 0700); err != nil {
		t.Fatal(err)
	}
	if e.approve(context.Background(), c) || ui.requested.Load() != 0 || e.Enabled() {
		t.Fatal("journal failure allowed local approval")
	}
}

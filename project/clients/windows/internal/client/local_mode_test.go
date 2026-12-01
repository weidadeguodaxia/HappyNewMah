package client

import (
	"context"
	"path/filepath"
	"testing"
)

func TestInstalledWindowsStartupMatrix(t *testing.T) {
	s, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err = s.SaveCredentials(Credentials{Token: "test", DeviceID: testID}); err != nil {
		t.Fatal(err)
	}
	fresh := func() *Engine { return NewEngine(s, &testUI{}, &testPlatform{}) }
	x := fresh()
	for _, tc := range []struct {
		mode     int
		remember bool
		want     int
	}{
		{ModeStandard, false, ModeStandard}, {ModeOrdinary, false, ModeOrdinary},
		{ModeUnattended, false, ModeOrdinary}, {ModeUnattended, true, ModeUnattended},
		{ModeUnattended, false, ModeOrdinary}, {ModeUnattended, true, ModeUnattended},
		{ModeStandard, false, ModeStandard}, {ModeUnattended, true, ModeUnattended}, {ModeOff, false, ModeOff},
	} {
		if err = x.SelectLocalMode(tc.mode, tc.remember); err != nil || x.LocalMode() != tc.mode {
			t.Fatal(tc, err)
		}
		x.Close()
		x = fresh()
		if x.Enabled() {
			t.Fatal("portable launch inherited control")
		}
		x.RestoreLocalMode()
		if x.LocalMode() != tc.want || x.RememberedMode() != tc.want {
			t.Fatal(tc, x.LocalMode(), x.RememberedMode())
		}
	}
	if x.SelectLocalMode(ModeOrdinary, true) == nil || x.SelectLocalMode(99, false) == nil {
		t.Fatal("accepted invalid preference")
	}
	if err = x.SelectLocalMode(ModeUnattended, true); err != nil {
		t.Fatal(err)
	}
	x = fresh()
	if err = x.SelectPortableMode(ModeUnattended); err != nil || !x.Unattended() {
		t.Fatal(err)
	}
	x = fresh()
	x.RestoreLocalMode()
	if x.Enabled() {
		t.Fatal("portable selection granted startup access")
	}
}

func TestWindowsStartupMigrationAndBinding(t *testing.T) {
	s, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	start := func(c Credentials) *Engine {
		if err := s.SaveCredentials(c); err != nil {
			t.Fatal(err)
		}
		x := NewEngine(s, &testUI{}, &testPlatform{})
		x.RestoreLocalMode()
		return x
	}
	for _, tc := range []struct{ old, current, want int }{{0, 0, 0}, {1, 0, 1}, {2, 0, 2}, {3, 0, 0}, {99, 0, 0}, {2, 99, 0}} {
		x := start(Credentials{Token: "test", DeviceID: testID, RememberMode: tc.old, WindowsStartupMode: tc.current})
		if x.LocalMode() != tc.want {
			t.Fatal(tc, x.LocalMode())
		}
		if err = x.SelectLocalMode(ModeOff, false); err != nil {
			t.Fatal(err)
		}
		x = NewEngine(s, &testUI{}, &testPlatform{})
		x.RestoreLocalMode()
		if x.Enabled() {
			t.Fatal("stop did not clear legacy mode")
		}
	}
	for _, c := range []Credentials{{Token: "test", WindowsStartupMode: 3}, {DeviceID: testID, WindowsStartupMode: 3}, {Token: "new", DeviceID: "new-binding"}} {
		if start(c).Enabled() {
			t.Fatal("mode inherited without original binding")
		}
	}
	if err = s.ClearCredentials(); err != nil {
		t.Fatal(err)
	}
	x := NewEngine(s, &testUI{}, &testPlatform{})
	x.RestoreLocalMode()
	if x.Enabled() || x.SelectLocalMode(ModeUnattended, true) == nil {
		t.Fatal("unbound control")
	}
}

func TestRestoredWindowsApproval(t *testing.T) {
	s, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	for _, mode := range []int{ModeOrdinary, ModeUnattended} {
		if err = s.SaveCredentials(Credentials{Token: "test", DeviceID: testID, WindowsStartupMode: mode}); err != nil {
			t.Fatal(err)
		}
		ui := &testUI{}
		x := NewEngine(s, ui, &testPlatform{})
		x.RestoreLocalMode()
		if mode == ModeUnattended {
			if err = x.SelectLocalMode(mode, false); err != nil {
				t.Fatal(err)
			}
		} // Unchecking cannot grant unrestricted current-session access.
		for _, action := range []string{"shell.exec", "fs.write", "files.download", "files.upload", "desktop.click", "desktop.key", "desktop.type", "desktop.drag", "browser.open", "browser.click", "browser.type", "unknown"} {
			if x.approvalReason(context.Background(), command(action, map[string]any{}), x.FullControl()) == "" {
				t.Fatal(mode, action)
			}
		}
		for _, tc := range []struct {
			path   string
			prompt bool
		}{{"notes.txt", false}, {".ssh/id_ed25519", true}} {
			c := command("fs.read", map[string]any{"path": filepath.Join(t.TempDir(), tc.path)})
			if (x.approvalReason(context.Background(), c, x.FullControl()) != "") != tc.prompt {
				t.Fatal(mode, tc)
			}
		}
		if x.approvalReason(context.Background(), command("system.info", map[string]any{}), x.FullControl()) != "" {
			t.Fatal("read-only task unnecessarily blocked")
		}
		if mode == ModeUnattended {
			x.dispatch(context.Background(), command("shell.exec", map[string]any{"command": "Get-Date"}))
			if event := waitTerminal(t, s); event.State != "denied" || ui.requested.Load() != 1 {
				t.Fatal(event)
			}
		}
	}
}
func TestInstallIdleGate(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	e := NewEngine(s, &testUI{}, &testPlatform{})
	e.active = "task"
	if e.ReserveInstall() {
		t.Fatal("interrupted task")
	}
	e.active = ""
	if !e.ReserveInstall() || e.ReserveInstall() {
		t.Fatal("installation not exclusive")
	}
	e.CancelInstall()
	if !e.ReserveInstall() {
		t.Fatal("failed install blocked retry")
	}
}

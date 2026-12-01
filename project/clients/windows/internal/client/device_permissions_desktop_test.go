package client

import (
	"context"
	"testing"
)

func TestDesktopPermissionBoundaryModes(t *testing.T) {
	for _, tc := range []struct {
		p                   *devicePermissions
		unattended, bounded bool
	}{
		{nil, false, true}, {nil, true, true}, {&devicePermissions{}, false, false}, {&devicePermissions{}, true, true},
		{&devicePermissions{NoDeleteMove: true}, false, true}, {&devicePermissions{Protect: true}, false, true},
	} {
		for _, action := range []string{"shell.exec", "browser.open", "desktop.screenshot", "files.download", "files.upload", "browser.click", "browser.type"} {
			err := permissionAdmission(tc.p, command(action, map[string]any{}), tc.unattended)
			if (err != nil) != tc.bounded {
				t.Errorf("%s, bounded=%t: %v", action, tc.bounded, err)
			}
		}
		for _, action := range []string{"system.info", "permissions.browse", "browser.snapshot", "disk.diagnose"} {
			deny := tc.p == nil || tc.bounded && !ubuntuDesktop && (action == "browser.snapshot" || action == "disk.diagnose")
			if err := permissionAdmission(tc.p, command(action, map[string]any{}), tc.unattended); (err != nil) != deny {
				t.Errorf("%s, deny=%t: %v", action, deny, err)
			}
		}
	}
}
func TestDesktopEnteringUnattendedRevokesActiveWorkAndStreams(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	streamCtx, stop := context.WithCancel(context.Background())
	defer stop()
	stream := &networkStream{id: testID, ctx: streamCtx, cancel: stop}
	e := &Engine{active: testID, cancel: cancel, networkStreams: map[string]*networkStream{testID: stream}}
	e.enabled.Store(true)
	e.SetUnattended(true)
	if ctx.Err() == nil || streamCtx.Err() == nil || !stream.closed.Load() {
		t.Fatal("outstanding work survived mode change")
	}
}

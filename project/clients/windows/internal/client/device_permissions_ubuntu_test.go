//go:build linux && hnm_ubuntu

package client

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func wirePolicy(rev int) []byte {
	return []byte(fmt.Sprintf(`{"type":"permissions","policy":{"revision":%d,"noDeleteMove":true,"protect":false,"directories":[]}}`, rev))
}
func TestUbuntuPermissionsInvalidChange(t *testing.T) {
	e := &Engine{}
	if err := e.installPermissions(wirePolicy(2)); err != nil {
		t.Fatal(err)
	}
	for _, msg := range []string{string(wirePolicy(1)), `{"type":"permissions","policy":{"revision":3,"protect":false,"directories":[]}}`, `{"type":"permissions","policy":{"revision":2,"noDeleteMove":false,"protect":false,"directories":[]}}`, `{"type":"permissions","policy":{"revision":3,"noDeleteMove":false,"protect":true,"directories":[{"path":"/a/../b","access":"none"}]}}`} {
		if e.installPermissions([]byte(msg)) == nil {
			t.Fatal("accepted bad policy", msg)
		}
	}
	e.active = "busy"
	ch := make(chan struct{})
	e.cancel = func() { close(ch) }
	if e.installPermissions(wirePolicy(3)) == nil || e.permissions.Load().Revision != 2 {
		t.Fatal("unexpected active policy change")
	}
	select {
	case <-ch:
	default:
		t.Fatal("not cancelled")
	}
}

type diagnosticTestPlatform struct{ testPlatform }

func (p *diagnosticTestPlatform) DiskDiagnostics(context.Context) (any, error) {
	p.runs.Add(1)
	return map[string]bool{"readonly": true}, nil
}
func TestUbuntuPermissionsWire(t *testing.T) {
	// The production store uses a keyring. Inject a per-test cipher only; exercise
	// the actual encrypted journal, TLS websocket and command dispatch path.
	old := ubuntuCipher
	block, _ := aes.NewCipher(make([]byte, 32))
	ubuntuCipher, _ = cipher.NewGCMWithRandomNonce(block)
	defer func() { ubuntuCipher = old }()
	store, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	ui := &testUI{}
	p := &diagnosticTestPlatform{}
	e := NewEngine(store, ui, p)
	e.enabled.Store(true)
	e.unattended.Store(true)
	up := websocket.Upgrader{}
	done := make(chan error, 1)
	connections := 0
	serve := func(w http.ResponseWriter, r *http.Request) error {
		ws, err := up.Upgrade(w, r, nil)
		if err != nil {
			return err
		}
		defer ws.Close()
		ws.SetReadDeadline(time.Now().Add(5 * time.Second))
		var msg map[string]any
		if err = ws.ReadJSON(&msg); err != nil {
			return err
		}
		if msg["control"].(map[string]any)["permissionsRevision"] != float64(0) {
			return fmt.Errorf("not fresh hello")
		}
		connections++
		if err = ws.WriteJSON(map[string]any{"type": "welcome", "deviceId": testID}); err != nil {
			return err
		}
		sendTask := func(id int, action string, args any, want string) error {
			c := command(action, args)
			c.TaskID = fmt.Sprintf("11111111-1111-4111-8111-%012d", id)
			if err := ws.WriteJSON(c); err != nil {
				return err
			}
			for {
				msg = nil
				if err := ws.ReadJSON(&msg); err != nil {
					return err
				}
				if msg["taskId"] != c.TaskID || msg["state"] == "running" {
					continue
				}
				if msg["state"] != want {
					return fmt.Errorf("%s: %v", action, msg)
				}
				return nil
			}
		}
		if err = sendTask(connections*10, "disk.diagnose", map[string]any{}, "denied"); err != nil {
			return err
		}
		if connections == 2 {
			return nil
		}
		if err = ws.WriteMessage(websocket.TextMessage, wirePolicy(4)); err != nil {
			return err
		}
		msg = nil
		if err = ws.ReadJSON(&msg); err != nil {
			return err
		}
		if msg["type"] != "heartbeat" || msg["control"].(map[string]any)["permissionsRevision"] != float64(4) {
			return fmt.Errorf("bad ack: %v", msg)
		}
		if err = sendTask(11, "disk.diagnose", map[string]any{}, "succeeded"); err != nil {
			return err
		}
		if err = sendTask(12, "desktop.screenshot", map[string]any{}, "denied"); err != nil {
			return err
		}
		if err = sendTask(13, "browser.click", map[string]any{"selector": "go"}, "denied"); err != nil {
			return err
		}
		return nil
	}
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { done <- serve(w, r) }))
	defer server.Close()
	e.BaseURL = server.URL
	e.dialer.TLSClientConfig = server.Client().Transport.(*http.Transport).TLSClientConfig
	for i := 0; i < 2; i++ {
		ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
		_ = e.session(ctx, Credentials{DeviceID: testID, Token: "test-only"})
		cancel()
		if err := <-done; err != nil {
			t.Fatal(err)
		}
		if e.permissions.Load() != nil {
			t.Fatal("retained after disconnect")
		}
	}
	if ui.requested.Load() != 0 || p.runs.Load() != 1 {
		t.Fatal("unexpected approval/execution", ui.requested.Load(), p.runs.Load())
	}
}

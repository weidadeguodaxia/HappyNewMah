package client

import (
	"context"
	"github.com/gorilla/websocket"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestRealWelcomeUnknownAndTaskAck(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	platform := &testPlatform{}
	engine := NewEngine(store, &testUI{}, platform)
	engine.enabled.Store(true)
	completed := make(chan struct{})
	upgrader := websocket.Upgrader{}
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ws, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer ws.Close()
		var hello map[string]any
		if err = ws.ReadJSON(&hello); err != nil {
			return
		}
		ws.WriteJSON(map[string]any{"type": "welcome", "deviceId": testID, "unknownTaskIds": []string{testID}})
		var event Event
		if err = ws.ReadJSON(&event); err != nil {
			return
		}
		if event.TaskID != testID || event.State != "interrupted" || !event.Unseen {
			t.Error("incorrect unknown-task response")
		}
		ws.WriteJSON(map[string]any{"type": "task_ack", "taskId": testID, "state": "interrupted"})
		time.Sleep(40 * time.Millisecond)
		ws.WriteJSON(command("system.info", map[string]any{}))
		time.Sleep(40 * time.Millisecond)
		close(completed)
	}))
	defer server.Close()
	engine.BaseURL = server.URL
	engine.dialer.TLSClientConfig = server.Client().Transport.(*http.Transport).TLSClientConfig
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	go engine.session(ctx, Credentials{DeviceID: testID, Token: "token"})
	select {
	case <-completed:
	case <-ctx.Done():
		t.Fatal("reconciliation did not complete")
	}
	if platform.runs.Load() != 0 {
		t.Fatal("reconciled unseen task executed")
	}
	if len(store.Events()) != 0 {
		t.Fatal("task_ack was not durably recorded")
	}
}

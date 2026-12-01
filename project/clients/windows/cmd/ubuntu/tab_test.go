//go:build linux && hnm_ubuntu

package main

import (
	"context"
	"encoding/json"
	"net"
	"testing"
	"time"

	"happynewmah.local/windows-client/internal/client"
)

func TestTabGrantAndRevocation(t *testing.T) {
	b := &tabs{enabled: func() bool { return true }, changed: func() {}}
	p := ubuntu{tabs: b}
	request := client.Command{Action: "browser.snapshot", Params: json.RawMessage(`{}`)}
	if _, _, err := p.TabCommand(request); err == nil {
		t.Fatal("missing grant")
	}
	local, peer := net.Pipe()
	defer peer.Close()
	go b.serve(local)
	enc, dec := json.NewEncoder(peer), json.NewDecoder(peer)
	enc.Encode(map[string]string{"origin": "https://example.org"})
	var ready map[string]bool
	if err := dec.Decode(&ready); err != nil || !ready["ready"] {
		t.Fatal(ready, err)
	}
	deadline := time.Now().Add(time.Second)
	for !p.BrowserAuthorized() && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	origin, run, err := p.TabCommand(request)
	if err != nil || origin != "https://example.org" {
		t.Fatal(origin, err)
	}
	go func() {
		var msg struct {
			ID     uint64
			Action string
		}
		if dec.Decode(&msg) == nil && msg.Action == request.Action {
			enc.Encode(map[string]any{"id": msg.ID, "result": true})
		}
	}()
	res, err := run(context.Background())
	if err != nil || string(res.(json.RawMessage)) != "true" {
		t.Fatal(res, err)
	}
	b.stop()
	if _, err = run(context.Background()); err == nil || p.BrowserAuthorized() {
		t.Fatal("old approval survived revocation")
	}
}

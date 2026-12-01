//go:build linux && hnm_ubuntu

package main

import (
	"context"
	"encoding/json"
	"testing"
)

func TestDesktopRequiresLocalGrant(t *testing.T) {
	p := ubuntu{portal: &portal{}}
	if _, err := p.Screenshot(context.Background()); err == nil {
		t.Fatal("captured without local grant")
	}
	if _, err := p.Desktop(context.Background(), "desktop.type", json.RawMessage(`{"text":"test"}`)); err == nil {
		t.Fatal("typed without local grant")
	}
}

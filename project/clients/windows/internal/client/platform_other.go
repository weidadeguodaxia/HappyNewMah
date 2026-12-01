//go:build !windows && !darwin

package client

import (
	"context"
	"encoding/json"
	"errors"
	"os/exec"
)

type NativePlatform struct{}

func (NativePlatform) Info(context.Context) (any, error) {
	return map[string]any{"platform": "linux-protocol-test", "mock": true}, nil
}
func (NativePlatform) Shell(context.Context, string, string) (any, error) {
	return nil, errors.New("Windows action unavailable on protocol-test host")
}
func (NativePlatform) Screenshot(context.Context) ([]byte, error) {
	return nil, errors.New("Windows screenshot unavailable on protocol-test host")
}
func (NativePlatform) Desktop(context.Context, string, json.RawMessage) (any, error) {
	return nil, errors.New("Windows desktop unavailable on protocol-test host")
}
func desktopPointerSessionActive() bool { return false }
func startDesktopPointerSession() error {
	return errors.New("desktop session is unavailable on protocol-test host")
}
func stopDesktopPointerSession() {}
func hideProcess(*exec.Cmd)      {}

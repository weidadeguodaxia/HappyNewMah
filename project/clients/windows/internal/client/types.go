package client

import (
	"context"
	"encoding/json"
	"runtime"
)

const Endpoint = "https://c.device.hnm.151051.xyz:23989"
const UnicomEndpoint = "https://u.device.hnm.151051.xyz:23989"
const Version = "0.10.0"
const MacVersion = "0.8.12"
const UbuntuVersion = "0.5.0"
const MaxResultBytes = 48 * 1024

const nativeDesktopPermissions = ubuntuDesktop || runtime.GOOS == "windows" || runtime.GOOS == "darwin"

// The Linux protocol verifier is not a Windows client with filesystem enforcement.
func (e *Engine) wireVersion() string {
	if e.protocolTestOnly && !nativeDesktopPermissions {
		return "0.9.5"
	}
	return ClientVersion()
}

func ClientVersion() string {
	if ubuntuDesktop {
		return UbuntuVersion
	}
	if runtime.GOOS == "darwin" {
		return MacVersion
	}
	return Version
}

// Keep the historical module path so Windows builds and imports stay compatible.
func devicePlatform() string {
	if ubuntuDesktop {
		return "ubuntu"
	}
	if runtime.GOOS == "darwin" {
		return "macos"
	}
	return "windows"
}

type Credentials struct {
	DeviceID           string `json:"deviceId"`
	Token              string `json:"token"`
	Owner              string `json:"owner"`
	UbuntuStartupMode  int    `json:"ubuntuStartupMode,omitempty"`
	WindowsStartupMode int    `json:"windowsStartupMode,omitempty"`
	RememberMode       int    `json:"windowsRememberMode,omitempty"`
}
type Command struct {
	Type              string          `json:"type"`
	TaskID            string          `json:"taskId"`
	Action            string          `json:"action"`
	Params            json.RawMessage `json:"params"`
	ExpiresAt         string          `json:"expiresAt"`
	ApprovalExpiresAt string          `json:"approvalExpiresAt,omitempty"`
}
type Event struct {
	Type   string `json:"type"`
	TaskID string `json:"taskId"`
	State  string `json:"state"`
	Unseen bool   `json:"unseen,omitempty"`
	Result any    `json:"result,omitempty"`
	Error  string `json:"error,omitempty"`
}
type Entry struct {
	UpdatedAt int64  `json:"updatedAt"`
	Acked     bool   `json:"acked"`
	Hash      string `json:"hash"`
	Event     Event  `json:"event"`
}
type UI interface {
	Status(string)
	Binding(string)
	Confirm(context.Context, string) bool
}
type Platform interface {
	Info(context.Context) (any, error)
	Shell(context.Context, string, string) (any, error)
	Screenshot(context.Context) ([]byte, error)
	Desktop(context.Context, string, json.RawMessage) (any, error)
}

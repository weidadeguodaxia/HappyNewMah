package client

import (
	"context"
	_ "embed"
	"encoding/json"
	"os/exec"
	"time"
)

// These states describe system authorization, not the local remote-control switch.
type MacPermissions struct {
	Checked         bool   `json:"checked"`
	Checking        bool   `json:"checking"`
	Accessibility   string `json:"accessibility"`
	MouseControl    string `json:"mouseControl"`
	Automation      string `json:"automation"`
	ScreenRecording string `json:"screenRecording"`
	Message         string `json:"message"`
}

//go:embed permissions_darwin.js
var macPermissionsScript string

func unknownMacPermissions(message string) MacPermissions {
	return MacPermissions{Checked: true, Accessibility: "unknown", MouseControl: "unknown",
		Automation: "unknown", ScreenRecording: "unknown", Message: message}
}

func decodeMacPermissions(raw []byte) MacPermissions {
	result := unknownMacPermissions("")
	var states map[string]string
	if json.Unmarshal(raw, &states) != nil || states == nil {
		return unknownMacPermissions("无法读取系统权限状态，请打开对应设置核对后重新检测。")
	}
	for key, field := range map[string]*string{"accessibility": &result.Accessibility,
		"mouseControl": &result.MouseControl, "automation": &result.Automation, "screenRecording": &result.ScreenRecording} {
		if value := states[key]; value == "allowed" || value == "missing" || value == "unknown" {
			*field = value
		}
	}
	return result
}

// CheckMacPermissions runs under the same parent as desktop helpers. An empty
// request performs preflight checks only; prompting always requires a UI action.
func CheckMacPermissions(parent context.Context, request string) MacPermissions {
	timeout := 8 * time.Second
	switch request {
	case "":
	case "accessibility", "automation", "screenRecording":
		timeout = 90 * time.Second
	default:
		return unknownMacPermissions("未知权限项目，请重新检测。")
	}
	ctx, cancel := context.WithTimeout(parent, timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, "/usr/bin/osascript", "-l", "JavaScript", "-e", macPermissionsScript, request)
	cmd.WaitDelay = time.Second
	raw, err := cmd.Output()
	if ctx.Err() != nil {
		return unknownMacPermissions("权限检测或授权等待已结束，请处理系统提示后重新检测。")
	}
	if err != nil {
		return unknownMacPermissions("系统权限检查程序未能完成，请打开对应设置核对后重新检测。")
	}
	return decodeMacPermissions(raw)
}

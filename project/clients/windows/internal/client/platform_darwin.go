//go:build darwin

package client

import (
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"image"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"
)

type NativePlatform struct{}

type macPointerSession struct {
	cmd  *exec.Cmd
	dir  string
	done chan struct{}
}

var macPointerSessionMu sync.Mutex
var activeMacPointerSession *macPointerSession

func macPointerSessionActive() bool {
	macPointerSessionMu.Lock()
	defer macPointerSessionMu.Unlock()
	return activeMacPointerSession != nil
}

func startDesktopPointerSession() error {
	macPointerSessionMu.Lock()
	if activeMacPointerSession != nil {
		macPointerSessionMu.Unlock()
		return nil
	}
	dir, err := os.MkdirTemp("", "hnm-pointer-session-")
	if err != nil {
		macPointerSessionMu.Unlock()
		return err
	}
	path := filepath.Join(dir, "desktop.js")
	if err = os.WriteFile(path, []byte(macDesktopScript), 0600); err != nil {
		macPointerSessionMu.Unlock()
		_ = os.RemoveAll(dir)
		return err
	}
	ready := filepath.Join(dir, "ready")
	payload, _ := json.Marshal(map[string]any{"action": "_pointer.session", "readyPath": ready})
	cmd := exec.Command("/usr/bin/osascript", "-l", "JavaScript", path)
	cmd.Stdin = bytes.NewReader(payload)
	var diagnostic macOutput
	cmd.Stdout, cmd.Stderr = io.Discard, &diagnostic
	session := &macPointerSession{cmd: cmd, dir: dir, done: make(chan struct{})}
	activeMacPointerSession = session
	if err = cmd.Start(); err != nil {
		activeMacPointerSession = nil
		macPointerSessionMu.Unlock()
		_ = os.RemoveAll(dir)
		return errors.New("无法启动受控鼠标提示")
	}
	macPointerSessionMu.Unlock()
	go func() {
		_ = cmd.Wait()
		_ = os.RemoveAll(dir)
		macPointerSessionMu.Lock()
		if activeMacPointerSession == session {
			activeMacPointerSession = nil
		}
		macPointerSessionMu.Unlock()
		close(session.done)
	}()
	deadline := time.NewTimer(3 * time.Second)
	ticker := time.NewTicker(25 * time.Millisecond)
	defer deadline.Stop()
	defer ticker.Stop()
	for {
		if _, err = os.Stat(ready); err == nil {
			return nil
		}
		select {
		case <-session.done:
			return macPointerSessionError(diagnostic.buf.String())
		case <-deadline.C:
			stopDesktopPointerSession()
			return errors.New("启动受控鼠标提示超时")
		case <-ticker.C:
		}
	}
}

func stopDesktopPointerSession() {
	macPointerSessionMu.Lock()
	session := activeMacPointerSession
	activeMacPointerSession = nil
	if session != nil {
		_ = session.cmd.Process.Kill()
	}
	macPointerSessionMu.Unlock()
	if session != nil {
		<-session.done
	}
}

func desktopReady(ctx context.Context) bool {
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	raw, err := exec.CommandContext(ctx, "/usr/sbin/ioreg", "-n", "Root", "-d1").Output()
	if err != nil {
		return false
	}
	// Fail closed if macOS no longer exposes the console-session information.
	return macConsoleUnlocked(raw, os.Getuid())
}

func (NativePlatform) Info(ctx context.Context) (any, error) {
	name, _ := os.Hostname()
	share, _ := UbuntuShare()
	version, _ := exec.CommandContext(ctx, "/usr/bin/sw_vers", "-productVersion").Output()
	var screen any
	raw, err := exec.CommandContext(ctx, "/usr/bin/osascript", "-l", "JavaScript", "-e", `ObjC.import('AppKit'); var s=$.NSScreen.screens.objectAtIndex(0); JSON.stringify({width:s.frame.size.width,height:s.frame.size.height,scale:Number(s.backingScaleFactor)})`).Output()
	if err == nil {
		_ = json.Unmarshal(raw, &screen)
	}
	return map[string]any{"platform": "macos", "architecture": runtime.GOARCH, "hostname": name, "sharedDirectory": share,
		"clientVersion": ClientVersion(), "osVersion": strings.TrimSpace(string(version)),
		"user": os.Getenv("USER"), "desktopAccessible": desktopReady(ctx), "coordinateUnit": "main-screen points", "mainScreen": screen}, nil
}

type macOutput struct {
	mu        sync.Mutex
	buf       bytes.Buffer
	truncated bool
}

func (b *macOutput) Write(raw []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	n := len(raw)
	if remaining := 16384 - b.buf.Len(); len(raw) > remaining {
		raw = raw[:remaining]
		b.truncated = true
	}
	b.buf.Write(raw)
	return n, nil
}

func (NativePlatform) Shell(ctx context.Context, command, cwd string) (any, error) {
	cmd := exec.CommandContext(ctx, "/bin/zsh", "-f", "-c", command)
	cmd.Dir = cwd
	hideProcess(cmd)
	cmd.Cancel = func() error {
		if cmd.Process == nil {
			return nil
		}
		return closeOwnedWindowsTree(cmd.Process.Pid)
	}
	cmd.WaitDelay = time.Second
	var output macOutput
	cmd.Stdout, cmd.Stderr = &output, &output
	err := cmd.Run()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil && cmd.ProcessState == nil {
		return nil, errors.New("无法启动 macOS zsh")
	}
	code := cmd.ProcessState.ExitCode()
	return map[string]any{"exitCode": code, "output": output.buf.String(), "truncated": output.truncated}, nil
}

func (NativePlatform) Screenshot(ctx context.Context) ([]byte, error) {
	if !desktopReady(ctx) {
		return nil, errors.New("桌面已锁定或无法核验当前登录会话，请解锁 Mac 后重试")
	}
	dir, err := os.MkdirTemp("", "hnm-screenshot-")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(dir)
	path := filepath.Join(dir, "screen.png")
	if err = exec.CommandContext(ctx, "/usr/sbin/screencapture", "-x", "-m", "-t", "png", path).Run(); err != nil {
		return nil, errors.New("无法截屏，请在系统设置的隐私与安全性中允许屏幕录制，并重新启动客户端")
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, 32*1024*1024+1))
	if err != nil || len(raw) > 32*1024*1024 {
		return nil, errors.New("截图超过 32 MiB 上限")
	}
	if !bytes.HasPrefix(raw, []byte("\x89PNG\r\n\x1a\n")) {
		return nil, errors.New("系统未返回有效截图")
	}
	return raw, nil
}

//go:embed desktop_darwin.js
var macDesktopScript string

func (NativePlatform) Desktop(ctx context.Context, action string, params json.RawMessage) (any, error) {
	if action == "desktop.session.end" {
		stopDesktopPointerSession()
		return map[string]any{"completed": true}, nil
	}
	if !desktopReady(ctx) {
		return nil, errors.New("桌面已锁定或无法核验当前登录会话，请解锁 Mac 后重试")
	}
	dir, err := os.MkdirTemp("", "hnm-desktop-")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(dir)
	path := filepath.Join(dir, "desktop.js")
	if err = os.WriteFile(path, []byte(macDesktopScript), 0600); err != nil {
		return nil, err
	}
	run := func(parent context.Context, request any) ([]byte, error) {
		payload, err := json.Marshal(request)
		if err != nil {
			return nil, err
		}
		cmd := exec.CommandContext(parent, "/usr/bin/osascript", "-l", "JavaScript", path)
		cmd.Stdin = bytes.NewReader(payload)
		return cmd.Output()
	}
	request := map[string]any{"action": action, "params": params}
	if action == "desktop.session.start" {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if err := startDesktopPointerSession(); err != nil {
			return nil, err
		}
		if err := ctx.Err(); err != nil {
			stopDesktopPointerSession()
			return nil, err
		}
		return map[string]any{"completed": true}, nil
	}
	pressState := filepath.Join(dir, "mouse-pressed")
	if isPointerAction(action) {
		var p pointerParams
		if json.Unmarshal(params, &p) != nil {
			return nil, errors.New("鼠标参数无效")
		}
		raw, queryErr := run(ctx, map[string]any{"action": "_pointer.state"})
		var state struct{ X, Y, Width, Height int }
		if queryErr != nil || json.Unmarshal(raw, &state) != nil {
			return nil, errors.New("无法读取鼠标位置或主屏信息，请在客户端运行权限检查；若权限均已允许，请反馈此错误")
		}
		plan, planErr := planPointer(action, p, image.Pt(state.X, state.Y), image.Rect(0, 0, state.Width, state.Height))
		if planErr != nil {
			return nil, planErr
		}
		request["pointer"] = plan
		request["pressStatePath"] = pressState
		request["sessionOverlay"] = macPointerSessionActive()
	}
	_, err = run(ctx, request)
	if _, stateErr := os.Stat(pressState); stateErr == nil {
		// osascript can be killed before its JS finally runs. Release at the
		// current position with a fresh bounded context, never finish the drag.
		cleanup, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		_, releaseErr := run(cleanup, map[string]any{"action": "_pointer.release"})
		cancel()
		if releaseErr != nil {
			return nil, errors.New("操作中断且无法确认鼠标已释放，请在本机松开鼠标左键")
		}
	}
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errors.New("桌面操作被拒绝，请检查辅助功能、自动化权限和当前桌面；快捷键使用 CMD/CTRL/ALT/SHIFT")
	}
	return map[string]any{"completed": true}, nil
}

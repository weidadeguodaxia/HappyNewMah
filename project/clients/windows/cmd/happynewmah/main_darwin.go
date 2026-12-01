//go:build darwin

package main

import (
	"bufio"
	"context"
	"crypto/rand"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"sync"
	"syscall"
	"time"

	"happynewmah.local/windows-client/internal/client"
)

//go:embed window_darwin.js
var windowScript string

type macState struct {
	Status                 string                `json:"status"`
	Binding                string                `json:"binding"`
	Enabled                bool                  `json:"enabled"`
	Full                   bool                  `json:"full"`
	Unattended             bool                  `json:"unattended"`
	AutoUpdate             bool                  `json:"autoUpdate"`
	Update                 client.UpdateInfo     `json:"update"`
	ExitForUpdateRequested bool                  `json:"exitForUpdate"`
	Route                  string                `json:"route"`
	RouteMessage           string                `json:"routeMessage"`
	Approval               string                `json:"approval"`
	ApprovalID             string                `json:"approvalId"`
	UpdatedAt              int64                 `json:"updatedAt"`
	Permissions            client.MacPermissions `json:"permissions"`
}

type macUI struct {
	mu          sync.Mutex
	state       macState
	path        string
	engine      *client.Engine
	pending     chan bool
	approvalCtx context.Context
	writeErr    error
}

func (u *macUI) saveLocked() {
	u.state.UpdatedAt = time.Now().UnixMilli()
	raw, err := json.Marshal(u.state)
	if err == nil {
		err = os.WriteFile(u.path+".pending", raw, 0600)
	}
	if err == nil {
		err = os.Rename(u.path+".pending", u.path)
	}
	u.writeErr = err
	// A broken local UI must never leave remote control enabled.
	if err != nil && u.engine != nil {
		u.engine.SetEnabled(false)
		u.engine.SetNetworkEnabled(false)
	}
}
func (u *macUI) Status(value string) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.state.Status = value
	u.saveLocked()
}
func (u *macUI) Binding(value string) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.state.Binding = value
	u.saveLocked()
}
func (u *macUI) RouteInfo(value client.RouteInfo) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.state.RouteMessage = value.Message
	u.saveLocked()
}
func (u *macUI) UpdateInfo(value client.UpdateInfo) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.state.Update = value
	u.saveLocked()
}
func (u *macUI) ExitForUpdate() {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.state.ExitForUpdateRequested = true
	u.saveLocked()
}
func (u *macUI) refresh() {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.state.Enabled, u.state.Full = u.engine.Enabled(), u.engine.FullControl()
	u.state.AutoUpdate = u.engine.AutoUpdate()
	u.state.Unattended = u.engine.Unattended()
	u.state.Route = u.engine.RouteMode()
	u.saveLocked()
}
func (u *macUI) Confirm(ctx context.Context, value string) bool {
	id := make([]byte, 16)
	if _, err := rand.Read(id); err != nil {
		return false
	}
	answer := make(chan bool, 1)
	u.mu.Lock()
	if ctx.Err() != nil {
		u.mu.Unlock()
		return false
	}
	u.pending, u.approvalCtx = answer, ctx
	u.state.Approval, u.state.ApprovalID = value, hex.EncodeToString(id)
	u.saveLocked()
	failed := u.writeErr != nil
	u.mu.Unlock()
	allowed := false
	if !failed {
		select {
		case allowed = <-answer:
		case <-ctx.Done():
		}
	}
	u.mu.Lock()
	u.pending, u.approvalCtx = nil, nil
	u.state.Approval, u.state.ApprovalID = "", ""
	u.saveLocked()
	u.mu.Unlock()
	return allowed && ctx.Err() == nil && u.engine.Enabled()
}

func alert(message string) {
	// argv is data; never interpolate a message into AppleScript source.
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	_ = exec.CommandContext(ctx, "/usr/bin/osascript", "-e", `on run argv
display alert "HappyNewMah 电脑连接器" message (item 1 of argv)
end run`, message).Run()
}

func main() {
	if client.RunUpdateHelper(os.Args[1:]) {
		return
	}
	if err := runMac(); err != nil {
		alert(err.Error())
	}
}

func runMac() error {
	home, err := os.UserHomeDir()
	if err != nil {
		return err
	}
	root := filepath.Join(home, "Library", "Application Support", "HappyNewMah", "DeviceClient")
	if err = os.MkdirAll(root, 0700); err != nil {
		return err
	}
	lock, err := os.OpenFile(filepath.Join(root, "instance.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return errors.New("客户端已在运行，请使用已打开的窗口")
	}
	store, err := client.NewStore(root)
	if err != nil {
		return err
	}
	// Do not silently treat a damaged or inaccessible credential file as unbound.
	if _, err = store.Credentials(); err != nil && !os.IsNotExist(err) {
		return err
	}
	dir, err := os.MkdirTemp("", "happynewmah-ui-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(dir)
	ui := &macUI{path: filepath.Join(dir, "state.json"), state: macState{Status: "未绑定，请在 Web 的我的电脑中生成绑定码"}}
	engine := client.NewEngine(store, ui, client.NativePlatform{})
	ui.engine = engine
	if creds, err := store.Credentials(); err == nil {
		ui.state.Binding = creds.Owner
	}
	ui.refresh()
	if ui.writeErr != nil {
		return errors.New("无法写入本机界面状态，拒绝启动远程操作")
	}
	script := filepath.Join(dir, "window.js")
	if err = os.WriteFile(script, []byte(windowScript), 0600); err != nil {
		return err
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	cmd := exec.CommandContext(ctx, "/usr/bin/osascript", "-l", "JavaScript", script, ui.path, client.ClientVersion())
	output, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err = cmd.Start(); err != nil {
		return errors.New("无法打开 macOS 原生窗口")
	}
	go engine.Run(ctx)
	go func() {
		ticker := time.NewTicker(500 * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				ui.refresh()
			}
		}
	}()
	var operations sync.WaitGroup
	checkPermissions := func(request string) {
		ui.mu.Lock()
		if ui.state.Permissions.Checking {
			ui.mu.Unlock()
			return
		}
		ui.state.Permissions.Checking = true
		ui.saveLocked()
		ui.mu.Unlock()
		operations.Add(1)
		go func() {
			defer operations.Done()
			result := client.CheckMacPermissions(ctx, request)
			ui.mu.Lock()
			defer ui.mu.Unlock()
			ui.state.Permissions = result
			ui.saveLocked()
		}()
	}
	// Serialize local actions, while keeping approval and stop responsive during pairing.
	commands := make(chan struct{ Action, Value string }, 16)
	operations.Add(1)
	go func() {
		defer operations.Done()
		for {
			select {
			case <-ctx.Done():
				return
			case item := <-commands:
				var err error
				switch item.Action {
				case "pair":
					err = engine.Pair(ctx, item.Value)
				case "unbind":
					engine.Unbind()
				case "route":
					err = engine.SetRoute(item.Value)
				case "probe":
					err = engine.SetRoute(engine.RouteMode())
				}
				if err != nil {
					ui.Status(err.Error())
				}
				ui.refresh()
			}
		}
	}()
	scanner := bufio.NewScanner(output)
	scanner.Buffer(make([]byte, 4096), 16384)
	for scanner.Scan() {
		var item struct {
			Action, Value, ID string
			Enabled           bool
		}
		if json.Unmarshal(scanner.Bytes(), &item) != nil {
			continue
		}
		switch item.Action {
		case "enabled":
			engine.SetEnabled(item.Enabled)
		case "full":
			engine.SetFullControl(item.Enabled)
		case "unattended":
			engine.SetUnattended(item.Enabled)
		case "ready":
			if result := client.MarkUpdateHealthy(os.Args[1:]); result != "" {
				engine.UpdateStartupResult(result)
				ui.UpdateInfo(client.UpdateInfo{State: "idle", Message: result})
			}
			checkPermissions("")
		case "permissions.check":
			checkPermissions("")
		case "permissions.request":
			checkPermissions(item.Value)
		case "autoUpdate":
			if err := engine.SetAutoUpdate(item.Enabled); err != nil {
				ui.Status(err.Error())
			}
		case "update":
			go engine.PerformUpdate(ctx, false, "")
		case "checkUpdate":
			go engine.CheckUpdates(ctx)
		case "answer":
			ui.mu.Lock()
			if ui.pending != nil && item.ID == ui.state.ApprovalID {
				allowed := item.Enabled && ui.approvalCtx.Err() == nil && engine.Enabled()
				select {
				case ui.pending <- allowed:
				default:
				}
			}
			ui.mu.Unlock()
		case "pair", "unbind", "route", "probe":
			select {
			case commands <- struct{ Action, Value string }{item.Action, item.Value}:
			default:
				ui.Status("操作处理中，请稍后再试")
			}
		}
		ui.refresh()
	}
	err = cmd.Wait()
	interrupted := ctx.Err() != nil
	cancel()
	engine.SetEnabled(false)
	engine.SetNetworkEnabled(false)
	engine.Close()
	operations.Wait()
	if err != nil && !interrupted {
		return errors.New("macOS 窗口意外退出，请重新启动客户端")
	}
	return nil
}

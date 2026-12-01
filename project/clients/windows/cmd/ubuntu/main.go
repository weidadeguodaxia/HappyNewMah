//go:build linux && hnm_ubuntu

// The installed desktop UI owns stdin/stdout pipes; no listener or terminal shell.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"

	"happynewmah.local/windows-client/internal/client"
)

type ubuntu struct {
	client.NativePlatform
	portal *portal
	tabs   *tabs
}

func (ubuntu) Info(context.Context) (any, error) {
	name, _ := os.Hostname()
	distro := "Linux"
	if data, err := os.ReadFile("/etc/os-release"); err == nil {
		for _, line := range strings.Split(string(data), "\n") {
			if v, ok := strings.CutPrefix(line, "PRETTY_NAME="); ok {
				distro = strings.Trim(v, "\"")
				break
			}
		}
	}
	share, err := client.UbuntuShare()
	return map[string]any{"platform": "ubuntu", "os": distro, "hostname": name, "architecture": runtime.GOARCH, "sharedDirectory": share}, err
}

type ui struct {
	write   sync.Mutex
	seq     atomic.Uint64
	answers chan input
}
type input struct {
	Op, Code                 string
	Enabled, Allow, Remember bool
	Mode                     *int
	ID                       uint64
}

func (u *ui) emit(kind string, data any) {
	u.write.Lock()
	defer u.write.Unlock()
	_ = json.NewEncoder(os.Stdout).Encode(map[string]any{"type": kind, "value": data})
}
func (u *ui) Status(s string)      { u.emit("status", s) }
func (u *ui) Binding(owner string) { u.emit("binding", owner) }
func (u *ui) Confirm(ctx context.Context, msg string) bool {
	id := u.seq.Add(1)
	u.emit("confirm", map[string]any{"id": id, "message": msg})
	defer u.emit("dismiss", id)
	for {
		select {
		case <-ctx.Done():
			return false
		case a := <-u.answers:
			if a.ID == id {
				return a.Allow
			}
		}
	}
}
func run(u *ui) error {
	if os.Geteuid() == 0 {
		return errors.New("请用当前桌面用户启动，不要使用 sudo")
	}
	cfg, err := os.UserConfigDir()
	if err != nil {
		return err
	}
	root := filepath.Join(cfg, "happynewmah-ubuntu")
	if err = os.MkdirAll(root, 0700); err != nil {
		return err
	}
	lock, err := os.OpenFile(filepath.Join(root, "instance.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) != nil {
		return errors.New("连接器已在此账户中运行")
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if err = client.InitUbuntuStorage(ctx, root); err != nil {
		return err
	}
	store, err := client.NewStore(root)
	if err != nil {
		return err
	}
	creds, err := store.Credentials()
	if err != nil && !os.IsNotExist(err) {
		return errors.New("无法读取已绑定凭据，不会覆盖")
	}
	share, err := client.UbuntuShare()
	if err != nil {
		return err
	}
	if err = os.MkdirAll(share, 0700); err != nil {
		return err
	}
	if path, err := filepath.EvalSymlinks(share); err != nil || path != share {
		return errors.New("共享目录不能使用符号链接")
	}
	desktop := &portal{ui: u}
	web := &tabs{}
	e := client.NewEngine(store, u, ubuntu{portal: desktop, tabs: web})
	web.enabled = e.ConnectedAndEnabled
	web.changed = e.NotifyUbuntuDesktopChanged
	if listener, err := web.listen(os.Getenv("XDG_RUNTIME_DIR")); err == nil {
		defer listener.Close()
	} else {
		u.Status("网页控制不可用：请在本机桌面会话中启动连接器")
	}
	desktop.changed = e.NotifyUbuntuDesktopChanged
	e.RestoreUbuntuMode()
	modeState := func() { u.emit("mode", map[string]any{"mode": e.LocalMode(), "remember": e.UbuntuRemembered()}) }
	defer e.Close()
	u.emit("ready", share)
	u.Binding(creds.Owner)
	modeState()
	go e.Run(ctx)
	var busy atomic.Bool
	scanner := bufio.NewScanner(os.Stdin)
	for scanner.Scan() {
		var m input
		if json.Unmarshal(scanner.Bytes(), &m) != nil {
			continue
		}
		switch m.Op {
		case "mode":
			if !busy.Load() && m.Mode != nil {
				if err := e.SelectUbuntuMode(*m.Mode, m.Remember); err != nil {
					u.Status(err.Error())
				}
			}
			modeState()
		case "grantDesktop":
			if !busy.Load() && e.Enabled() {
				desktop.start()
				if !e.Enabled() {
					desktop.stop()
				}
			}
		case "stopDesktop":
			desktop.stop()
		case "answer":
			select {
			case u.answers <- m:
			default:
			}
		case "pair", "unbind":
			if busy.CompareAndSwap(false, true) {
				go func(m input) {
					defer func() { modeState(); busy.Store(false); u.emit("idle", true) }()
					if m.Op == "unbind" {
						e.Unbind()
					} else if err := e.Pair(ctx, m.Code); err != nil {
						u.Status(err.Error())
					}
				}(m)
			}
		}
	}
	cancel()
	return scanner.Err()
}
func main() {
	u := &ui{answers: make(chan input, 8)}
	if err := run(u); err != nil {
		u.emit("fatal", fmt.Sprint(err))
		os.Exit(1)
	}
}

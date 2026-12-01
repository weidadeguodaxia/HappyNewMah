//go:build linux && hnm_ubuntu

package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os/exec"
	"sync"
	"syscall"
	"time"
)

type reply struct {
	Ready, OK bool
	PNG       []byte
}
type grant struct {
	cancel  context.CancelFunc
	in      io.WriteCloser
	replies chan reply
	done    chan struct{}
	ready   bool
}
type portal struct {
	mu      sync.Mutex
	request sync.Mutex
	run     *grant
	ui      *ui
	changed func()
}

func (p *portal) start() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.run != nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Minute)
	cmd := exec.CommandContext(ctx, "/usr/bin/python3", "-I", "/usr/lib/happynewmah-device/portal.py")
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGKILL}
	in, e := cmd.StdinPipe()
	if e != nil {
		cancel()
		return
	}
	out, e := cmd.StdoutPipe()
	if e != nil {
		cancel()
		in.Close()
		return
	}
	g := &grant{cancel: cancel, in: in, replies: make(chan reply, 1), done: make(chan struct{})}
	if cmd.Start() != nil {
		cancel()
		in.Close()
		p.ui.Status("无法打开系统桌面授权")
		return
	}
	p.run = g
	p.ui.emit("desktop", "等待系统桌面授权…")
	go func() {
		s := bufio.NewScanner(out)
		s.Buffer(make([]byte, 4096), 17<<20)
		for s.Scan() {
			var r reply
			if json.Unmarshal(s.Bytes(), &r) != nil {
				break
			}
			if r.Ready {
				p.mu.Lock()
				if p.run == g {
					g.ready = true
					p.ui.emit("desktop", "桌面已授权（本次会话，最长 30 分钟）")
					go p.changed()
				}
				p.mu.Unlock()
				continue
			}
			select {
			case g.replies <- r:
			case <-ctx.Done():
			}
		}
		cancel()
		in.Close()
		cmd.Wait()
		close(g.done)
		p.mu.Lock()
		if p.run == g {
			p.run = nil
			p.ui.emit("desktop", "桌面未授权：会话已结束或系统未授予权限")
			go p.changed()
		}
		p.mu.Unlock()
	}()
}
func (p *portal) stop() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if g := p.run; g != nil {
		p.run = nil
		g.cancel()
		p.ui.emit("desktop", "桌面未授权")
		go p.changed()
	}
}
func (p *portal) call(ctx context.Context, action string, params json.RawMessage) (reply, error) {
	var r reply
	p.request.Lock()
	defer p.request.Unlock()
	p.mu.Lock()
	g := p.run
	ok := g != nil && g.ready
	p.mu.Unlock()
	if !ok {
		return r, errors.New("桌面未授权，请先在 Ubuntu 客户端授权本次桌面")
	}
	if e := ctx.Err(); e != nil {
		return r, e
	}
	if e := json.NewEncoder(g.in).Encode(map[string]any{"action": action, "params": params}); e != nil {
		return r, errors.New("桌面授权已结束")
	}
	timer := time.NewTimer(8 * time.Second)
	defer timer.Stop()
	select {
	case r = <-g.replies:
		if r.OK {
			return r, nil
		}
		return r, errors.New("桌面操作失败，请先截图并核对坐标，文字须为 1–256 个可打印字符")
	case <-g.done:
		return r, errors.New("系统桌面授权已结束")
	case <-ctx.Done():
		g.cancel()
		return r, ctx.Err()
	case <-timer.C:
		g.cancel()
		return r, errors.New("桌面操作超时，授权已停止")
	}
}
func (p ubuntu) Screenshot(ctx context.Context) ([]byte, error) {
	r, e := p.portal.call(ctx, "desktop.screenshot", json.RawMessage(`{}`))
	return r.PNG, e
}
func (p ubuntu) Desktop(ctx context.Context, action string, args json.RawMessage) (any, error) {
	_, e := p.portal.call(ctx, action, args)
	if e != nil {
		return nil, e
	}
	return map[string]bool{"performed": true}, nil
}
func (p ubuntu) DesktopAuthorized() bool {
	p.portal.mu.Lock()
	defer p.portal.mu.Unlock()
	return p.portal.run != nil && p.portal.run.ready
}
func (p ubuntu) BeginControlActivity(context.Context) func() { return func() {} }
func (p ubuntu) StopControlActivity()                        { p.tabs.stop(); p.portal.stop() }

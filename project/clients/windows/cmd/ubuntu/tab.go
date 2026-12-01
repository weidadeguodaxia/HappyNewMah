//go:build linux && hnm_ubuntu

package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"happynewmah.local/windows-client/internal/client"
)

type tabReply struct {
	ID     uint64          `json:"id"`
	Result json.RawMessage `json:"result"`
	Error  string          `json:"error"`
}
type tabGrant struct {
	net.Conn
	origin  string
	done    chan struct{}
	replies chan tabReply
	seq     atomic.Uint64
}
type tabs struct {
	mu      sync.Mutex
	active  *tabGrant
	enabled func() bool
	changed func()
}

func (t *tabs) listen(dir string) (net.Listener, error) {
	st, err := os.Lstat(dir)
	if err != nil || !filepath.IsAbs(dir) || !st.IsDir() || st.Mode().Perm()&0077 != 0 || st.Sys().(*syscall.Stat_t).Uid != uint32(os.Getuid()) {
		return nil, errors.New("当前桌面缺少私有运行目录")
	}
	path := filepath.Join(dir, "hnm-tab.sock")
	if st, err := os.Lstat(path); err == nil {
		if st.Mode()&os.ModeSocket == 0 {
			return nil, errors.New("网页连接路径不可用")
		}
		if err = os.Remove(path); err != nil {
			return nil, err
		}
	}
	ln, err := net.Listen("unix", path)
	if err != nil {
		return nil, err
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go t.serve(c)
		}
	}()
	return ln, nil
}
func (t *tabs) serve(c net.Conn) {
	defer c.Close()
	sc := bufio.NewScanner(c)
	sc.Buffer(make([]byte, 4096), 65536)
	c.SetReadDeadline(time.Now().Add(3 * time.Second))
	var h struct{ Origin string }
	if !sc.Scan() || json.Unmarshal(sc.Bytes(), &h) != nil {
		return
	}
	u, err := url.Parse(h.Origin)
	if err != nil || len(h.Origin) > 512 || (u.Scheme != "https" && u.Scheme != "http") || u.Hostname() == "" || u.User != nil || u.Path != "" || u.RawQuery != "" || u.Fragment != "" {
		return
	}
	g := &tabGrant{Conn: c, origin: h.Origin, done: make(chan struct{}), replies: make(chan tabReply)}
	t.mu.Lock()
	if !t.enabled() || t.active != nil {
		t.mu.Unlock()
		return
	}
	c.SetDeadline(time.Now().Add(30 * time.Minute))
	if err = json.NewEncoder(c).Encode(map[string]bool{"ready": true}); err != nil {
		t.mu.Unlock()
		return
	}
	t.active = g
	t.mu.Unlock()
	t.changed()
	defer func() {
		t.mu.Lock()
		if t.active == g {
			t.active = nil
		}
		close(g.done)
		t.mu.Unlock()
		t.changed()
	}()
	for sc.Scan() {
		var r tabReply
		if json.Unmarshal(sc.Bytes(), &r) != nil || r.ID == 0 || r.ID != g.seq.Load() || (len(r.Result) == 0) == (r.Error == "") {
			return
		}
		select {
		case g.replies <- r:
		case <-time.After(time.Second):
			return
		}
	}
}
func (t *tabs) stop() {
	if t == nil {
		return
	}
	t.mu.Lock()
	if t.active != nil {
		t.active.Close()
		t.active = nil
	}
	t.mu.Unlock()
}
func (t *tabs) current() *tabGrant       { t.mu.Lock(); defer t.mu.Unlock(); return t.active }
func (p ubuntu) BrowserAuthorized() bool { return p.tabs != nil && p.tabs.current() != nil }
func (p ubuntu) TabCommand(c client.Command) (string, func(context.Context) (any, error), error) {
	g := p.tabs.current()
	if g == nil {
		return "", nil, errors.New("请点击目标网页的 HappyNewMah 扩展图标授权当前标签页")
	}
	return g.origin, func(ctx context.Context) (any, error) {
		if p.tabs.current() != g || ctx.Err() != nil {
			return nil, errors.New("网页授权已变化，请重新发起操作")
		}
		id := g.seq.Add(1)
		err := json.NewEncoder(g.Conn).Encode(map[string]any{"id": id, "action": c.Action, "params": c.Params})
		if err != nil {
			g.Close()
			return nil, errors.New("网页连接已断开")
		}
		select {
		case <-ctx.Done():
			g.Close()
		case <-time.After(10 * time.Second):
			g.Close()
		case <-g.done:
		case r := <-g.replies:
			if r.ID == id {
				if r.Error != "" {
					return nil, errors.New(r.Error)
				}
				return r.Result, nil
			}
		}
		return nil, errors.New("网页操作结果未确认，请检查页面；不要自动重试")
	}, nil
}

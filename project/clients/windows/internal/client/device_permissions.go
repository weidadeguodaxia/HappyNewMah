package client

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"path"
	"reflect"
	"runtime"
	"strings"
	"unicode"
)

type permissionDirectory struct {
	Path   string `json:"path"`
	Access string `json:"access"`
}
type devicePermissions struct {
	NoDeleteMove bool                  `json:"noDeleteMove"`
	Protect      bool                  `json:"protect"`
	Directories  []permissionDirectory `json:"directories"`
	Revision     int                   `json:"revision"`
}

// Every connection negotiates from zero. A malformed/older policy never counts
// as an ACK. The read loop serializes policy changes with task admission.
func (e *Engine) installPermissions(raw json.RawMessage) error {
	var msg struct {
		Type   string `json:"type"`
		Policy struct {
			NoDeleteMove *bool                 `json:"noDeleteMove"`
			Protect      *bool                 `json:"protect"`
			Directories  []permissionDirectory `json:"directories"`
			Revision     int                   `json:"revision"`
		} `json:"policy"`
	}
	bad := errors.New("权限策略无效，暂停操作")
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if !nativeDesktopPermissions || dec.Decode(&msg) != nil || msg.Type != "permissions" || msg.Policy.NoDeleteMove == nil || msg.Policy.Protect == nil || msg.Policy.Directories == nil || len(msg.Policy.Directories) > 128 || msg.Policy.Revision < 1 || int64(msg.Policy.Revision) > 9007199254740991 {
		return bad
	}
	p := &devicePermissions{*msg.Policy.NoDeleteMove, *msg.Policy.Protect, msg.Policy.Directories, msg.Policy.Revision}
	seen := map[string]bool{}
	for _, r := range p.Directories {
		key := r.Path
		valid := path.IsAbs(r.Path) && path.Clean(r.Path) == r.Path
		if runtime.GOOS == "windows" {
			valid = validWindowsPermissionRule(r.Path)
			key = strings.ToLower(key)
		}
		if !valid || len(r.Path) > 2048 || strings.IndexFunc(r.Path, unicode.IsControl) >= 0 || seen[key] || (r.Access != "readonly" && r.Access != "none") {
			return bad
		}
		seen[key] = true
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	old := e.permissions.Load()
	if old != nil && reflect.DeepEqual(old, p) {
		return nil
	}
	if old != nil && p.Revision <= old.Revision {
		return bad
	}
	if e.active != "" {
		if e.cancel != nil {
			e.cancel()
		}
		return errors.New("正在停止旧权限下的任务，重连后重新同步")
	}
	// Revoke the old grant and finish closing its streams before publishing a
	// revision that a concurrent heartbeat could acknowledge.
	if boundedPermissions(p, e.Unattended()) {
		e.networkPolicyChanging.Store(true)
		defer e.networkPolicyChanging.Store(false)
		e.closeNetworkStreams()
	}
	e.permissions.Store(p)
	return nil
}
func boundedPermissions(p *devicePermissions, unattended bool) bool {
	return p != nil && (p.NoDeleteMove || p.Protect || unattended)
}
func permissionFileAction(action string) bool {
	return strings.HasPrefix(action, "fs.") || strings.HasPrefix(action, "files.")
}
func permissionAdmission(p *devicePermissions, c Command, unattended bool) error {
	if p == nil {
		return errors.New("客户端尚未同步本次连接的权限，拒绝执行")
	}
	if !boundedPermissions(p, unattended) {
		return nil
	}
	switch c.Action {
	case "permissions.browse", "system.info":
		return nil
	case "disk.diagnose", "browser.snapshot":
		if !ubuntuDesktop {
			break
		}
		return nil
	}
	if permissionFileAction(c.Action) {
		var args map[string]any
		if json.Unmarshal(c.Params, &args) == nil {
			if c.Action == "fs.write" {
				path, _ := args["path"].(string)
				text, _ := args["content"].(string)
				_, err := permissionCreate(context.Background(), p, path, text, true)
				return err
			}
			return checkPermissionFile(p, c.Action, args)
		}
	}
	return errors.New("无法验证此操作符合电脑权限边界，已拒绝；不会请求本机代为放行")
}

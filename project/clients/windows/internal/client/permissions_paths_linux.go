//go:build linux && hnm_ubuntu && (amd64 || arm64)

package client

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

// ext filesystems only. Reject casefold on every directory traversed (also
// on the paths to active deny rules), not merely on the final directory.
func permissionExactDir(d *os.File) bool {
	var flags uint64
	return permissionDirFlags(d, &flags) == nil && permissionExactFlags(flags)
}
func permissionExactFlags(flags uint64) bool { return flags&0x40000000 == 0 } // FS_CASEFOLD_FL
func permissionExt(m permissionMount) bool {
	return m.kind == "ext4" || m.kind == "ext3" || m.kind == "ext2"
}
func (t *permissionMounts) exactDir(path string, mountBelow string) (*os.File, error) {
	if !permissionPathValid(path) {
		return nil, errPermissionPath
	}
	// Start at /, not just the final mountpoint: a casefold or aliased
	// ancestor of a policy path would make bytewise prefix checks invalid.
	root, err := t.at("/")
	if err != nil || !t.usable(root) || !permissionExt(root) {
		return nil, errPermissionPath
	}
	d, err := root.pin()
	if err != nil {
		return nil, err
	}
	if !permissionExactDir(d) {
		d.Close()
		return nil, errPermissionPath
	}
	current := "/"
	for component := range strings.SplitSeq(strings.TrimPrefix(path, "/"), "/") {
		if component == "" {
			break
		}
		current = filepath.Join(current, component)
		var next *os.File
		if m, ok := t.byPath[current]; ok {
			if !t.usable(m) || !permissionExt(m) || (mountBelow != "" && permissionWithin(current, mountBelow)) {
				d.Close()
				return nil, errPermissionPath
			}
			next, err = m.pin()
		} else {
			next, err = permissionOpen(d, component, permissionOPath|syscall.O_DIRECTORY)
		}
		d.Close()
		if err != nil {
			return nil, err
		}
		d = next
		if !permissionNamed(d, current) || !permissionExactDir(d) {
			d.Close()
			return nil, errPermissionPath
		}
	}
	return d, nil
}

type permissionTarget struct {
	f      *os.File
	path   string
	denied []string
}

func permissionDenied(path string, denied []string) bool {
	for _, root := range denied {
		if permissionWithin(path, root) {
			return true
		}
	}
	return false
}
func permissionInfo(f *os.File, path string) (os.FileInfo, error) {
	info, err := f.Stat()
	if err != nil || !permissionNamed(f, path) {
		return nil, errPermissionPath
	}
	if info.IsDir() {
		if !permissionExactDir(f) {
			return nil, errPermissionPath
		}
		return info, nil
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.Mode().IsRegular() || st.Nlink != 1 {
		return nil, errPermissionPath
	}
	return info, nil
}
func openPermissionTarget(p *devicePermissions, action, path string) (*permissionTarget, error) {
	if p == nil || (action != "fs.read" && action != "fs.list") {
		return nil, errors.New("受限文件操作仅支持读取文本和列目录")
	}
	share, err := UbuntuShare()
	if err != nil || len(path) > 1024 || !permissionPathValid(path) || !permissionWithin(path, share) {
		return nil, errPermissionPath
	}
	t, err := permissionMountTable()
	if err != nil {
		return nil, err
	}
	mount, err := t.at(share)
	if err != nil {
		return nil, err
	}
	var denied []string
	if p.Protect {
		for _, rule := range p.Directories {
			if !permissionPathValid(rule.Path) || (rule.Access != "readonly" && rule.Access != "none") {
				return nil, errPermissionPath
			}
			if rule.Access == "readonly" {
				continue
			}
			if permissionWithin(path, rule.Path) {
				return nil, errPermissionPath
			}
			// A reverse bind or a symlink on a rule path can otherwise hide its
			// relationship to the requested path. Unclassifiable rules fail closed.
			r, err := t.exactDir(rule.Path, "")
			if err != nil {
				return nil, errPermissionPath
			}
			r.Close()
			for _, m := range t.rows {
				if m.dev == mount.dev && m.id != mount.id && permissionWithin(m.path, rule.Path) {
					return nil, errPermissionPath
				}
			}
			denied = append(denied, rule.Path)
		}
	}
	dir := path
	if action == "fs.read" {
		if path == share {
			return nil, errPermissionPath
		}
		dir = filepath.Dir(path)
	}
	f, err := t.exactDir(dir, share)
	if err != nil {
		return nil, err
	}
	if action == "fs.read" {
		child, err := permissionOpen(f, filepath.Base(path), permissionOPath)
		f.Close()
		if err != nil {
			return nil, err
		}
		f = child
	}
	info, err := permissionInfo(f, path)
	if err != nil || info.IsDir() != (action == "fs.list") {
		f.Close()
		return nil, errPermissionPath
	}
	return &permissionTarget{f, path, denied}, nil
}

// Admission only. Never follow a successful check with the path-based executor.
func checkPermissionFile(p *devicePermissions, action string, payload map[string]any) error {
	path, _ := payload["path"].(string)
	h, err := openPermissionTarget(p, action, path)
	if err == nil {
		h.f.Close()
	}
	return err
}
func executePermissionFile(ctx context.Context, p *devicePermissions, c Command) (any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	var args struct {
		Path     string
		MaxBytes json.RawMessage
	}
	if err := json.Unmarshal(c.Params, &args); err != nil {
		return nil, errPermissionPath
	}
	limit := 16384
	if args.MaxBytes != nil && (json.Unmarshal(args.MaxBytes, &limit) != nil || string(args.MaxBytes) == "null" || limit < 1 || limit > 32768) {
		return nil, errors.New("读取上限须为1至32768字节")
	}
	h, err := openPermissionTarget(p, c.Action, args.Path)
	if err != nil {
		return nil, err
	}
	defer h.f.Close()
	return h.execute(ctx, c.Action, limit)
}
func (h *permissionTarget) execute(ctx context.Context, action string, limit int) (any, error) {
	// Convert the already inspected O_PATH descriptor into a readable one. Never
	// open an unchecked device/FIFO, or re-open the caller-supplied pathname.
	f, err := os.Open(permissionProcFD(h.f))
	if err != nil {
		return nil, errPermissionPath
	}
	defer f.Close()
	if _, err = permissionInfo(f, h.path); err != nil {
		return nil, err
	}
	var result map[string]any
	if action == "fs.read" {
		b, err := io.ReadAll(io.LimitReader(f, int64(limit)+1))
		if err != nil {
			return nil, errPermissionPath
		}
		truncated := len(b) > limit
		if truncated {
			b = b[:limit]
		}
		if bytes.IndexByte(b, 0) >= 0 {
			return nil, errors.New("不是普通文本文件")
		}
		result = map[string]any{"content": strings.ToValidUTF8(string(b), "�"), "truncated": truncated}
		// JSON escaping can expand even a valid 32 KiB input past the wire limit.
		if raw, _ := json.Marshal(result); len(raw) > 48<<10 {
			return nil, errors.New("文本编码后超过结果上限，请减小 maxBytes")
		}
	} else {
		result, err = h.list(ctx, f)
		if err != nil {
			return nil, err
		}
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if _, err = permissionInfo(f, h.path); err != nil {
		return nil, err
	}
	return result, nil
}
func (h *permissionTarget) list(ctx context.Context, f *os.File) (map[string]any, error) {
	names, err := permissionNames(f)
	if err != nil {
		return nil, err
	}
	out := newPermissionEntries()
	for i, name := range names {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if i == permissionScan {
			out.truncated = true
			break
		}
		path := filepath.Join(h.path, name)
		if !permissionPathValid(path) || len(path) > 1024 || permissionDenied(path, h.denied) {
			continue
		}
		child, err := permissionOpen(f, name, permissionOPath)
		if err != nil {
			continue
		}
		info, err := permissionInfo(child, path)
		child.Close()
		if err != nil {
			continue
		}
		if !out.add(map[string]any{"name": name, "directory": info.IsDir(), "size": info.Size(), "modifiedAt": info.ModTime().UTC().Format(time.RFC3339)}) {
			break
		}
	}
	return out.result("entries"), nil
}

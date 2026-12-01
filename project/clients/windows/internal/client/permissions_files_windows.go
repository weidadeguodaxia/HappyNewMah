package client

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"
	"unsafe"
)

func winWithin(path, root string) bool {
	return path == root || strings.HasPrefix(path, strings.TrimSuffix(root, `\`)+`\`)
}

type winBoundary struct {
	winWalk
	blocked map[winID]bool
}

// Every effective restriction must map to a real, unaliased directory. Hold
// its chain through completion, including restrictions outside the share.
func (b *winBoundary) prepare(p *devicePermissions, path string, write bool) error {
	home, err := os.UserHomeDir()
	if err != nil || !validWindowsPermissionRule(home) || p == nil || !validWindowsPermissionRule(path) || len(path) > 1024 {
		return winPermissionDenied
	}
	share := filepath.Join(home, "HappyNewMah-Share")
	if !winWithin(path, share) {
		return winPermissionDenied
	}
	if write && !winPlainTextName(share, path) {
		return winPermissionDenied
	}
	b.blocked = make(map[winID]bool)
	if !p.Protect {
		return nil
	}
	if len(p.Directories) > 128 {
		return winPermissionDenied
	}
	for _, r := range p.Directories {
		if !validWindowsPermissionRule(r.Path) || (r.Access != "readonly" && r.Access != "none") {
			return winPermissionDenied
		}
		if r.Access == "readonly" && !write {
			continue
		}
		if winWithin(path, r.Path) {
			return winPermissionDenied
		}
		d, err := b.dir(r.Path)
		if err != nil {
			return winPermissionDenied
		}
		b.blocked[d.id] = true
	}
	return nil
}
func (b *winBoundary) allowedDir(path string) (*winPin, error) {
	d, err := b.dir(path)
	if err != nil {
		return nil, err
	}
	for s := path; ; s = filepath.Dir(s) {
		if b.blocked[b.dirs[s].id] {
			return nil, winPermissionDenied
		}
		if len(s) == 3 {
			break
		}
	}
	return d, nil
}
func (b *winBoundary) target(p *devicePermissions, action, path string) (*winPin, error) {
	if action != "fs.list" && action != "fs.read" {
		return nil, winPermissionDenied
	}
	if err := b.prepare(p, path, false); err != nil {
		return nil, err
	}
	if action == "fs.list" {
		return b.allowedDir(path)
	}
	home, _ := os.UserHomeDir()
	if path == filepath.Join(home, "HappyNewMah-Share") {
		return nil, winPermissionDenied
	}
	d, err := b.allowedDir(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	return d.child(filepath.Base(path), winNonDirectory)
}
func checkPermissionFile(p *devicePermissions, action string, args map[string]any) error {
	path, _ := args["path"].(string)
	var b winBoundary
	defer b.close()
	f, err := b.target(p, action, path)
	if err != nil {
		return err
	}
	if action == "fs.read" {
		defer f.f.Close()
	}
	return b.verify()
}
func executePermissionFile(ctx context.Context, p *devicePermissions, c Command) (any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	var a struct {
		Path     string
		MaxBytes json.RawMessage
	}
	if json.Unmarshal(c.Params, &a) != nil {
		return nil, winPermissionDenied
	}
	limit := 16384
	if a.MaxBytes != nil && (json.Unmarshal(a.MaxBytes, &limit) != nil || string(a.MaxBytes) == "null" || limit < 1 || limit > 32768) {
		return nil, errors.New("读取上限须为 1 至 32768 字节")
	}
	var b winBoundary
	defer b.close()
	f, err := b.target(p, c.Action, a.Path)
	if err != nil {
		return nil, err
	}
	var result map[string]any
	if c.Action == "fs.read" {
		defer f.f.Close()
		raw, err := io.ReadAll(io.LimitReader(f.f, int64(limit+1)))
		if err != nil || bytes.IndexByte(raw, 0) >= 0 {
			return nil, winPermissionDenied
		}
		truncated := len(raw) > limit
		if truncated {
			raw = raw[:limit]
		}
		result = map[string]any{"content": strings.ToValidUTF8(string(raw), "�"), "truncated": truncated}
		if enc, _ := json.Marshal(result); len(enc) > 48<<10 {
			return nil, errors.New("文本编码后超过结果上限，请减小 maxBytes")
		}
		if _, err = f.inspect(); err != nil {
			return nil, err
		}
	} else {
		result, err = winList(ctx, f, b.blocked, false)
		if err != nil {
			return nil, err
		}
	}
	if err = b.verify(); err != nil {
		return nil, err
	}
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

// Enumerate the pinned directory handle, then open and validate each returned
// child relative to it. No FindFirstFile(path), path-based stat or shell APIs.
func winList(ctx context.Context, d *winPin, blocked map[winID]bool, picker bool) (map[string]any, error) {
	const scan = 200
	names, err := d.f.Readdirnames(scan + 1)
	if err != nil && err != io.EOF {
		return nil, winPermissionDenied
	}
	truncated := len(names) > scan
	if truncated {
		names = names[:scan]
	}
	rows := []map[string]any{}
	used := 0
	kind := uint32(0)
	key := "entries"
	if picker {
		kind = winDirectory
		key = "directories"
	}
	for _, name := range names {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		path := strings.TrimSuffix(d.path, `\`) + `\` + name
		if !validWindowsPermissionRule(path) || !picker && len(path) > 1024 {
			continue
		}
		child, err := d.child(name, kind)
		if err != nil {
			continue
		}
		info, err := child.inspect()
		child.f.Close()
		if err != nil || blocked[child.id] {
			continue
		}
		row := map[string]any{"name": name}
		if picker {
			row["path"] = path
		} else {
			row["size"] = uint64(info.FileSizeHigh)<<32 | uint64(info.FileSizeLow)
			row["directory"] = child.dir
			row["modifiedAt"] = time.Unix(0, info.LastWriteTime.Nanoseconds()).UTC().Format(time.RFC3339)
		}
		enc, _ := json.Marshal(row)
		used += len(enc) + 1
		if used > 40<<10 {
			truncated = true
			break
		}
		rows = append(rows, row)
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i]["name"].(string) < rows[j]["name"].(string) })
	return map[string]any{key: rows, "truncated": truncated}, nil
}

// Called by the authenticated owner-only permissions.browse dispatch, not a
// file capability. The caller owns authentication; no local listener is added.
func browsePermissionDirectories(path string) (map[string]any, error) {
	var w winWalk
	defer w.close()
	if path != "" {
		d, err := w.dir(path)
		if err != nil {
			return nil, err
		}
		res, err := winList(context.Background(), d, nil, true)
		if err != nil {
			return nil, err
		}
		if err = w.verify(); err != nil {
			return nil, err
		}
		return res, nil
	}
	mask, _, _ := winDriveMask.Call()
	rows := []map[string]any{}
	for i := 0; i < 26; i++ {
		if mask&(1<<i) == 0 {
			continue
		}
		root := string(rune('A'+i)) + `:\`
		if _, err := w.dir(root); err == nil {
			rows = append(rows, map[string]any{"name": root, "path": root})
		}
	}
	if len(rows) == 0 || w.verify() != nil {
		return nil, winPermissionDenied
	}
	return map[string]any{"directories": rows, "truncated": false}, nil
}

// Pure lexical subset of the sensitive-path policy; don't EvalSymlinks on a
// candidate path. Relative dot components and sensitive names cannot be created.
func winPlainTextName(share, path string) bool {
	if !strings.HasSuffix(path, ".txt") || !winWithin(path, share) || path == share {
		return false
	}
	for s := range strings.SplitSeq(strings.TrimPrefix(path, share+`\`), `\`) {
		if strings.HasPrefix(s, ".") {
			return false
		}
	}
	fold := strings.ToLower(path)
	for _, dir := range []string{`\library\application support\`, `\library\cookies\`, `\library\safari\`, `\library\containers\`, `\library\group containers\`} {
		if strings.Contains(fold, dir) {
			return false
		}
	}
	for s := range strings.SplitSeq(fold, `\`) {
		switch s {
		case ".ssh", ".aws", ".azure", ".gnupg", ".codex", ".config", "appdata", "credentials", ".docker", ".kube", "keyrings", "keychains", ".env":
			return false
		}
	}
	base := strings.ToLower(filepath.Base(path))
	for _, word := range []string{"password", "credential", "secret", "token"} {
		if strings.Contains(base, word) {
			return false
		}
	}
	return true
}
func winDisposition(f *os.File, pending byte) error {
	ok, _, _ := winSetHandleInfo.Call(f.Fd(), 4, uintptr(unsafe.Pointer(&pending)), 1)
	if ok == 0 {
		return winPermissionDenied
	}
	return nil // FileDispositionInfo
}
func permissionCreate(ctx context.Context, p *devicePermissions, path, content string, preflight bool) (any, error) {
	if !utf8.ValidString(content) || len(content) > 16384 || strings.IndexByte(content, 0) >= 0 {
		return nil, errors.New("仅支持不超过 16 KiB 的纯文本")
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	var b winBoundary
	defer b.close()
	if err := b.prepare(p, path, true); err != nil {
		return nil, err
	}
	d, err := b.allowedDir(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	name := filepath.Base(path)
	if err = b.verify(); err != nil {
		return nil, err
	}
	if preflight {
		f, err := winOpenAt(d.f, name, 0, syscall.FILE_SHARE_READ, winOpen, 0)
		if f != nil {
			f.Close()
		}
		if !errors.Is(err, os.ErrNotExist) {
			return nil, winPermissionDenied
		}
		return nil, nil
	}
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	// FlushFileBuffers (os.File.Sync) requires GENERIC_WRITE, not just FILE_WRITE_DATA.
	f, err := winOpenAt(d.f, name, syscall.GENERIC_WRITE|winDelete, 0, winCreate, winNonDirectory)
	if err != nil {
		return nil, winPermissionDenied
	}
	// Exclusive handle; arm deletion before writing any bytes. Only disarm once
	// the complete data is flushed and policy still validates. Never unlink by name.
	committed := false
	defer func() {
		if !committed {
			_ = winDisposition(f, 1)
			_ = f.Close()
		}
	}()
	child := d.childPin(f, name)
	if _, err = child.inspect(); err != nil || !d.exactEntry(name, child) || child.dir {
		return nil, winPermissionDenied
	}
	if err = winDisposition(f, 1); err != nil {
		return nil, err
	}
	if _, err = io.WriteString(f, content); err != nil {
		return nil, winPermissionDenied
	}
	if err = f.Sync(); err != nil {
		return nil, winPermissionDenied
	}
	if err = b.verify(); err != nil {
		return nil, err
	}
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	if err = winDisposition(f, 0); err != nil {
		return nil, err
	}
	if _, err = child.inspect(); err != nil {
		return nil, err
	}
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	committed = true
	if err = f.Close(); err != nil {
		return nil, winPermissionDenied
	}
	return map[string]any{"bytesWritten": len(content)}, nil
}

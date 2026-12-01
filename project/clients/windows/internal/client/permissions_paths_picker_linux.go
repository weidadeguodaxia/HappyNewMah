//go:build linux && hnm_ubuntu && (amd64 || arm64)

package client

import (
	"cmp"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
)

const permissionScan = 200

// Leave room for the result wrapper below the manager's 48 KiB wire limit.
const permissionEntryBytes = 40 << 10

type permissionEntries struct {
	entries   []map[string]any
	used      int
	truncated bool
}

func newPermissionEntries() *permissionEntries {
	return &permissionEntries{entries: []map[string]any{}}
}
func (e *permissionEntries) add(entry map[string]any) bool {
	raw, err := json.Marshal(entry)
	if err != nil || e.used+len(raw)+1 > permissionEntryBytes {
		e.truncated = true
		return false
	}
	e.used += len(raw) + 1
	e.entries = append(e.entries, entry)
	return true
}
func (e *permissionEntries) result(key string) map[string]any {
	slices.SortFunc(e.entries, func(a, b map[string]any) int { return cmp.Compare(a["name"].(string), b["name"].(string)) })
	return map[string]any{key: e.entries, "truncated": e.truncated}
}
func permissionNames(f *os.File) ([]string, error) {
	names, err := f.Readdirnames(permissionScan + 1)
	if err != nil && err != io.EOF {
		return nil, errPermissionPath
	}
	return names, nil
}

// Owner-only picker, NOT a file access grant. Browses directory names only.
// An empty path lists actual, currently mounted and reachable local volumes.
func browsePermissionDirectories(path string) (map[string]any, error) {
	t, err := permissionMountTable()
	if err != nil {
		return nil, err
	}
	out := newPermissionEntries()
	if path == "" {
		checked := 0
		for _, m := range t.rows {
			if !t.usable(m) {
				continue
			}
			if checked == permissionScan {
				out.truncated = true
				break
			}
			checked++
			best, err := t.at(m.path)
			if err != nil || best.id != m.id {
				continue
			}
			d, err := m.openDir(m.path)
			if err != nil {
				continue
			}
			d.Close()
			if !out.add(map[string]any{"name": m.path, "path": m.path}) {
				break
			}
		}
		if len(out.entries) == 0 {
			return nil, errors.New("没有可浏览的已挂载本地文件系统")
		}
		return out.result("directories"), nil
	}
	if !permissionPathValid(path) {
		return nil, errPermissionPath
	}
	m, err := t.at(path)
	if err != nil || !t.usable(m) {
		return nil, errors.New("目录不在受支持的已挂载本地文件系统中")
	}
	d, err := m.openDir(path)
	if err != nil {
		return nil, err
	}
	defer d.Close()
	f, err := permissionOpen(d, ".", syscall.O_RDONLY|syscall.O_DIRECTORY)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	names, err := permissionNames(f)
	if err != nil {
		return nil, err
	}
	for i, name := range names {
		if i == permissionScan {
			out.truncated = true
			break
		}
		childPath := filepath.Join(path, name)
		if strings.TrimSpace(name) == "" || !permissionPathValid(childPath) {
			continue
		}
		child, err := permissionOpen(d, name, permissionOPath|syscall.O_DIRECTORY)
		if err != nil {
			continue
		}
		ok := permissionNamed(child, childPath)
		child.Close()
		if ok && !out.add(map[string]any{"name": name, "path": childPath}) {
			break
		}
	}
	if !permissionNamed(d, path) {
		return nil, errPermissionPath
	}
	return out.result("directories"), nil
}

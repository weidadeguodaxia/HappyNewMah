package client

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

func checkPermissionFile(p *devicePermissions, action string, args map[string]any) error {
	if action != "fs.list" && action != "fs.read" {
		return errMacPath
	}
	path, _ := args["path"].(string)
	s, err := macScopeFor(p, nil)
	if err != nil {
		return err
	}
	defer s.close()
	n, err := s.target(path, action == "fs.list")
	if err != nil {
		return err
	}
	defer n.close()
	if !s.valid() {
		return errMacPath
	}
	return nil
}
func executePermissionFile(ctx context.Context, p *devicePermissions, c Command) (any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if c.Action != "fs.read" && c.Action != "fs.list" {
		return nil, errMacPath
	}
	var a struct {
		Path     string
		MaxBytes json.RawMessage
	}
	if json.Unmarshal(c.Params, &a) != nil {
		return nil, errMacPath
	}
	limit := 16384
	if a.MaxBytes != nil && (bytes.Equal(a.MaxBytes, []byte("null")) || json.Unmarshal(a.MaxBytes, &limit) != nil || limit < 1 || limit > 32768) {
		return nil, errMacPath
	}
	watch, err := newMacWatch()
	if err != nil {
		return nil, err
	}
	defer watch.close()
	s, err := macScopeFor(p, watch)
	if err != nil {
		return nil, err
	}
	defer s.close()
	dir := c.Action == "fs.list"
	n, err := s.target(a.Path, dir)
	if err != nil {
		return nil, err
	}
	defer n.close()
	if !s.valid() {
		return nil, errMacPath
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	var result map[string]any
	if dir {
		if !watch.listing(n) {
			return nil, errMacPath
		}
		out := macRows{}
		var entries []macListed
		err = out.scan(ctx, n, func(name string) map[string]any {
			path := filepath.Join(a.Path, name)
			if !macPathOK(path) || len(path) > 1024 {
				return nil
			}
			st, err := macStatAt(n.f, name)
			if err != nil {
				return nil
			}
			childDir := st.Mode&syscall.S_IFMT == syscall.S_IFDIR
			child, err := macChild(n, name, childDir)
			if err != nil {
				return nil
			}
			defer child.close()
			if !s.prove(child, path, childDir) {
				return nil
			}
			info, err := child.f.Stat()
			if err != nil {
				return nil
			}
			entries = append(entries, macListed{path, macIdentity(child.st), child.fs.Fsid, childDir})
			return map[string]any{"name": name, "directory": childDir, "size": info.Size(), "modifiedAt": info.ModTime().UTC().Format(time.RFC3339)}
		})
		if err != nil {
			return nil, err
		}
		if !s.reviewList(ctx, entries) {
			return nil, errMacPath
		}
		result = out.result("entries")
	} else {
		b, err := io.ReadAll(io.LimitReader(n.f, int64(limit)+1))
		if err != nil {
			return nil, errMacPath
		}
		truncated := len(b) > limit
		if truncated {
			b = b[:limit]
		}
		if bytes.IndexByte(b, 0) >= 0 {
			return nil, errors.New("不是普通文本文件")
		}
		result = map[string]any{"content": strings.ToValidUTF8(string(b), "�"), "truncated": truncated}
		if raw, _ := json.Marshal(result); len(raw) > 48<<10 {
			return nil, errors.New("文本编码后超过结果上限，请减小 maxBytes")
		}
	}
	if !s.prove(n, a.Path, dir) || !s.valid() {
		return nil, errMacPath
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if !watch.unchanged() {
		return nil, errMacPath
	}
	return result, nil
}

// A directory fd prevents substitution, not relocation. Darwin has no
// atomic check-policy-ancestry-and-create operation. Even an exclusive
// create followed by a failed check could leave a file in a protected tree.
func permissionCreate(context.Context, *devicePermissions, string, string, bool) (any, error) {
	return nil, errors.New("macOS 受限模式不允许新建或写入文件")
}

type macListed struct {
	path string
	id   macID
	fs   syscall.Fsid
	dir  bool
}

// The watch pins each original vnode. Re-open by the requested name and
// repeat the full proof, including effective read access and FinderInfo.
func (s *macScope) reviewList(ctx context.Context, entries []macListed) bool {
	for _, entry := range entries {
		if ctx.Err() != nil {
			return false
		}
		n, err := s.target(entry.path, entry.dir)
		if err != nil {
			return false
		}
		ok := macIdentity(n.st) == entry.id && n.fs.Fsid == entry.fs
		n.close()
		if !ok {
			return false
		}
	}
	return true
}

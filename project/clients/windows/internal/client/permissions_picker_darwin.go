package client

import (
	"cmp"
	"context"
	"encoding/json"
	"io"
	"path/filepath"
	"slices"
	"syscall"
)

const macScanLimit = 200

type macRows struct {
	rows      []map[string]any
	bytes     int
	truncated bool
}

func (o *macRows) add(row map[string]any) bool {
	if row == nil {
		return true
	}
	b, err := json.Marshal(row)
	if err != nil || o.bytes+len(b)+1 > 40<<10 {
		o.truncated = true
		return false
	}
	o.rows = append(o.rows, row)
	o.bytes += len(b) + 1
	return true
}
func (o *macRows) result(key string) map[string]any {
	if o.rows == nil {
		o.rows = []map[string]any{}
	}
	slices.SortFunc(o.rows, func(a, b map[string]any) int { return cmp.Compare(a["name"].(string), b["name"].(string)) })
	return map[string]any{key: o.rows, "truncated": o.truncated}
}
func (o *macRows) scan(ctx context.Context, d *macNode, row func(string) map[string]any) error {
	names, err := d.f.Readdirnames(macScanLimit + 1)
	if err != nil && err != io.EOF {
		return errMacPath
	}
	for i, name := range names {
		if err := ctx.Err(); err != nil {
			return err
		}
		if i == macScanLimit {
			o.truncated = true
			break
		}
		if !o.add(row(name)) {
			break
		}
	}
	return nil
}

func macMountTable() ([]syscall.Statfs_t, error) {
	count, err := syscall.Getfsstat(nil, macNoWait)
	if err != nil || count < 1 || count > 4096 {
		return nil, errMacPath
	}
	table := make([]syscall.Statfs_t, count+1)
	count, err = syscall.Getfsstat(table, macNoWait)
	if err != nil || count < 1 || count >= len(table) {
		return nil, errMacPath
	}
	return table[:count], nil
}

// For the owner-only permissions.browse dispatcher, never a scope grant.
// Enumerate the kernel's mounted volumes, not /Volumes directory names.
func browsePermissionDirectories(path string) (map[string]any, error) {
	out := macRows{}
	var pins []macPin
	defer func() {
		for _, pin := range pins {
			pin.node.close()
		}
	}()
	finish := func() (map[string]any, error) {
		for _, pin := range pins {
			if !pin.valid(nil) {
				return nil, errMacPath
			}
		}
		return out.result("directories"), nil
	}
	if path == "" {
		table, err := macMountTable()
		if err != nil {
			return nil, err
		}
		for _, fs := range table {
			if !macDisk(&fs) {
				continue
			}
			p := macCString(fs.Mntonname[:])
			n, err := macWalk(p, true, nil)
			if err != nil {
				continue
			}
			ok := n.fs.Fsid == fs.Fsid && n.fs.Mntonname == fs.Mntonname && n.fs.Mntfromname == fs.Mntfromname
			if !ok {
				n.close()
				continue
			}
			pins = append(pins, macPin{p, n})

			if len(out.rows) == macScanLimit {
				out.truncated = true
				break
			}
			if !out.add(map[string]any{"name": p, "path": p}) {
				break
			}
		}
		if len(out.rows) == 0 {
			return nil, errMacPath
		}
		return finish()
	}
	d, err := macWalk(path, true, nil)
	if err != nil {
		return nil, err
	}
	defer d.close()
	err = out.scan(context.Background(), d, func(name string) map[string]any {
		p := filepath.Join(path, name)
		if !macPathOK(p) {
			return nil
		}
		n, err := macChild(d, name, true)
		if err != nil {
			return nil
		}
		if !(macPin{p, n}).valid(nil) {
			n.close()
			return nil
		}
		pins = append(pins, macPin{p, n})
		return map[string]any{"name": name, "path": p}
	})
	if err != nil || !(macPin{path, d}).valid(nil) {
		return nil, errMacPath
	}
	return finish()
}

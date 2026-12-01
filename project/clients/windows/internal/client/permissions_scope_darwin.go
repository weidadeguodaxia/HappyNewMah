package client

import (
	"path/filepath"
	"syscall"
)

type macPin struct {
	path string
	node *macNode
}
type macScope struct {
	share   macPin
	rules   []macPin
	blocked map[macID]bool
	watch   *macWatch
}

func (s *macScope) close() {
	s.share.node.close()
	for _, r := range s.rules {
		r.node.close()
	}
}
func macScopeFor(p *devicePermissions, watch *macWatch) (*macScope, error) {
	path, err := UbuntuShare()
	if err != nil || p == nil || len(p.Directories) > 128 {
		return nil, errMacPath
	}
	var parentFS syscall.Fsid
	var lastFS syscall.Fsid
	root, err := macWalk(path, true, func(n *macNode) bool {
		parentFS, lastFS = lastFS, n.fs.Fsid
		return watch.observe(n)
	})
	if err != nil {
		return nil, err
	}
	// No mounted replacement for the share, nor an HFS directory-hardlink
	// volume for file operations. Picker eligibility is intentionally broader.
	if parentFS != lastFS || macCString(root.fs.Fstypename[:]) != "apfs" || root.st.Flags&macFirmlink != 0 {
		root.close()
		return nil, errMacPath
	}
	s := &macScope{share: macPin{path, root}, blocked: map[macID]bool{}, watch: watch}
	if !p.Protect {
		return s, nil
	}
	for _, r := range p.Directories {
		if r.Access != "none" && r.Access != "readonly" {
			s.close()
			return nil, errMacPath
		}
		n, err := macWalk(r.Path, true, watch.observe)
		if err != nil {
			s.close()
			return nil, errMacPath
		}
		s.rules = append(s.rules, macPin{r.Path, n})
		if r.Access == "none" {
			s.blocked[macIdentity(n.st)] = true
		}
	}
	return s, nil
}
func (pin macPin) valid(visit macVisit) bool {
	n, err := macWalk(pin.path, true, visit)
	if err != nil {
		return false
	}
	defer n.close()
	return macSame(n, pin.node)
}

// Reject duplicate/replaced presentations of the share's volume. A protected
// subtree containing a local overlay/bind mount might project the same files
// with different IDs. If its position cannot be proved disjoint, do not serve.
func (s *macScope) mountsOK(table []syscall.Statfs_t) bool {
	share := &s.share.node.fs
	matches := 0
	for i := range table {
		m := &table[i]
		if m.Fsid == share.Fsid || macCString(m.Mntfromname[:]) == macCString(share.Mntfromname[:]) {
			if m.Fsid != share.Fsid || macCString(m.Mntfromname[:]) != macCString(share.Mntfromname[:]) || macCString(m.Mntonname[:]) != macCString(share.Mntonname[:]) || !macDisk(m) {
				return false
			}
			matches++
			continue
		}
		if len(s.blocked) == 0 || m.Flags&macLocal == 0 || macDisk(m) || macCString(m.Fstypename[:]) == "devfs" {
			continue
		}
		mp := macCString(m.Mntonname[:])
		if !macPathOK(mp) || mp == "/" {
			return false
		}
		allow := func(n *macNode) bool { return !s.blocked[macIdentity(n.st)] && s.watch.observe(n) }
		parent, err := macWalk(filepath.Dir(mp), true, allow)
		if err != nil {
			return false
		}
		ok := true
		for _, cmd := range []uintptr{syscall.F_GETPATH, macPhysicalPath} {
			path, err := macFDPath(parent.f, cmd)
			if err != nil {
				ok = false
				break
			}
			n, err := macWalk(path, true, allow)
			if err != nil {
				ok = false
				break
			}
			ok = macSame(parent, n)
			n.close()
			if !ok {
				break
			}
		}
		parent.close()
		if !ok {
			return false
		}
	}
	return matches == 1
}
func (s *macScope) valid() bool {
	table, err := macMountTable()
	if err != nil || !s.mountsOK(table) || !s.share.valid(s.watch.observe) {
		return false
	}
	for _, pin := range s.rules {
		if !pin.valid(s.watch.observe) {
			return false
		}
	}
	return true
}
func (s *macScope) walk(path string, dir bool) (*macNode, error) {
	if !macPathOK(path) {
		return nil, errMacPath
	}
	// Do not open a caller-selected file at all until its parent passed scope.
	if !dir {
		parent, err := s.walk(filepath.Dir(path), true)
		if err != nil {
			return nil, err
		}
		defer parent.close()
		n, err := macChild(parent, filepath.Base(path), false)
		if err != nil {
			return nil, err
		}
		if n.fs.Fsid != s.share.node.fs.Fsid || n.st.Flags&macFirmlink != 0 || !s.watch.observe(n) {
			n.close()
			return nil, errMacPath
		}
		return n, nil
	}
	inside := false
	n, err := macWalk(path, dir, func(n *macNode) bool {
		if s.blocked[macIdentity(n.st)] || !s.watch.observe(n) {
			return false
		}
		if inside && (n.fs.Fsid != s.share.node.fs.Fsid || n.st.Flags&macFirmlink != 0) {
			return false
		}
		if macSame(n, s.share.node) {
			inside = true
		}
		return true
	})
	if err == nil && !inside {
		n.close()
		return nil, errMacPath
	}
	return n, err
}

// Validate both namespace views. E.g. a deny on /System/Volumes/Data
// applies even when the request came in as /Users/... and vice versa.
// Open all paths no-follow and compare vnodes, not kernel pathname strings.
func (s *macScope) target(path string, dir bool) (*macNode, error) {
	if len(path) > 1024 {
		return nil, errMacPath
	}
	n, err := s.walk(path, dir)
	if err != nil {
		return nil, err
	}
	if !s.prove(n, path, dir) {
		n.close()
		return nil, errMacPath
	}
	return n, nil
}
func (s *macScope) prove(n *macNode, path string, dir bool) bool {
	seen := map[string]bool{path: true}
	for _, cmd := range []uintptr{syscall.F_GETPATH, macPhysicalPath} {
		p, err := macFDPath(n.f, cmd)
		if err != nil {
			return false
		}
		if seen[p] {
			continue
		}
		seen[p] = true
		m, err := s.walk(p, dir)
		if err != nil {
			return false
		}
		ok := macSame(n, m)
		m.close()
		if !ok {
			return false
		}
	}
	m, err := s.walk(path, dir)
	if err != nil {
		return false
	}
	defer m.close()
	return macSame(n, m)
}

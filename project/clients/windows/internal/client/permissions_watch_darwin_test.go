package client

import (
	"os"
	"path/filepath"
	"testing"
)

// Mutate after the scan deterministically. Even the first row must still pass.
func TestMacPermissionListedEntryReview(t *testing.T) {
	for _, kind := range []string{"replace", "hardlink", "finder-alias", "revoke-read"} {
		t.Run(kind, func(t *testing.T) {
			if kind == "revoke-read" && os.Geteuid() == 0 {
				t.Skip("requires unprivileged user")
			}
			s := macFixture(t)
			file := filepath.Join(s, "first")
			macMust(t, os.WriteFile(file, []byte("text"), 0600))
			w, err := newMacWatch()
			macMust(t, err)
			defer w.close()
			scope, err := macScopeFor(&devicePermissions{}, w)
			macMust(t, err)
			defer scope.close()
			n, err := scope.target(file, false)
			macMust(t, err)
			defer n.close()
			entries := []macListed{{file, macIdentity(n.st), n.fs.Fsid, false}}
			if !scope.reviewList(t.Context(), entries) {
				t.Fatal("original row failed")
			}
			switch kind {
			case "replace":
				macMust(t, os.Rename(file, file+"-moved"))
				macMust(t, os.WriteFile(file, []byte("replacement"), 0600))
			case "hardlink":
				macMust(t, os.Link(file, file+"-link"))
			case "finder-alias":
				macFinderAlias(t, file)
			case "revoke-read":
				macMust(t, os.Chmod(file, 0))
			}
			if scope.reviewList(t.Context(), entries) {
				t.Fatal("returned stale row")
			}
			if w.unchanged() {
				t.Fatal("missed change after row was checked")
			}
		})
	}
}
func TestMacPermissionMovedAncestor(t *testing.T) {
	s := macFixture(t)
	parent := filepath.Join(s, "parent")
	blocked := filepath.Join(s, "protected")
	macMust(t, os.Mkdir(parent, 0700))
	macMust(t, os.Mkdir(blocked, 0700))
	path := filepath.Join(parent, "note")
	macMust(t, os.WriteFile(path, []byte("sample"), 0600))
	p := &devicePermissions{Protect: true, Directories: []permissionDirectory{{blocked, "none"}}}
	w, err := newMacWatch()
	macMust(t, err)
	defer w.close()
	scope, err := macScopeFor(p, w)
	macMust(t, err)
	defer scope.close()
	file, err := scope.target(path, false)
	macMust(t, err)
	defer file.close()
	moved := filepath.Join(blocked, "parent")
	macMust(t, os.Rename(parent, moved))
	if scope.prove(file, path, false) {
		t.Fatal("retained access after move")
	}
	macMust(t, os.Rename(moved, parent))
	if w.unchanged() {
		t.Fatal("missed move-and-restore of ancestor")
	}
	macMust(t, os.Rename(blocked, blocked+"-old"))
	macMust(t, os.Mkdir(blocked, 0700))
	if scope.valid() {
		t.Fatal("replaced rule root remained valid")
	}
}

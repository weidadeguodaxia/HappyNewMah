package client

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"syscall"
	"testing"
)

func TestMacPermissionPicker(t *testing.T) {
	s := macFixture(t)
	parent := filepath.Dir(s)
	dir := filepath.Join(parent, "not-shared")
	macMust(t, os.Mkdir(dir, 0700))
	macMust(t, os.Symlink(s, filepath.Join(parent, "link")))
	macMust(t, os.WriteFile(filepath.Join(parent, "file"), nil, 0600))
	r, err := browsePermissionDirectories("")
	macMust(t, err)
	names := macNames(r, "directories")
	if !slices.Contains(names, "/") {
		t.Fatal("boot volume missing", names)
	}
	for _, path := range names {
		var fs syscall.Statfs_t
		macMust(t, syscall.Statfs(path, &fs))
		if !macDisk(&fs) || macCString(fs.Mntonname[:]) != path {
			t.Fatal("not an actual local mount", path)
		}
	}
	r, err = browsePermissionDirectories(parent)
	macMust(t, err)
	if names = macNames(r, "directories"); !slices.Equal(names, []string{"HappyNewMah-Share", "not-shared"}) {
		t.Fatal(names)
	}
	macDeny(t, &devicePermissions{}, "fs.list", dir)
	for _, bad := range []string{"/dev", parent + "/link", parent + "/file", parent + "/../", parent + "//bad", parent + "/absent"} {
		if r, err := browsePermissionDirectories(bad); err == nil || r != nil {
			t.Fatal(bad, r, err)
		}
	}
	for i := 0; i < macScanLimit+1; i++ {
		macMust(t, os.Mkdir(filepath.Join(s, fmt.Sprintf("d%03d", i)), 0700))
	}
	r, err = browsePermissionDirectories(s)
	macMust(t, err)
	if len(macNames(r, "directories")) > macScanLimit || r["truncated"] != true {
		t.Fatal("unbounded picker")
	}
}
func TestMacPermissionDiskEligibility(t *testing.T) {
	cstr := func(dst []int8, s string) {
		for i, ch := range []byte(s) {
			dst[i] = int8(ch)
		}
	}
	for _, tc := range []struct {
		flags            uint32
		fs, source, path string
		want             bool
	}{{macLocal, "apfs", "/dev/disk3s2s1", "/", true}, {macLocal, "exfat", "/dev/disk4s1", "/Volumes/USB", true}, {0, "apfs", "/dev/disk1", "/", false}, {macLocal, "smbfs", "//host/share", "/Volumes/share", false}, {macLocal, "devfs", "devfs", "/dev", false}, {macLocal, "apfs", "/dev/diskFake", "/", false}, {macLocal, "apfs", "/dev/disk1", "relative", false}} {
		var fs syscall.Statfs_t
		fs.Flags = tc.flags
		cstr(fs.Fstypename[:], tc.fs)
		cstr(fs.Mntfromname[:], tc.source)
		cstr(fs.Mntonname[:], tc.path)
		if macDisk(&fs) != tc.want {
			t.Fatal(tc)
		}
	}
}

// No mounts or elevated privileges are needed to reject conflicting kernel
// records or an opaque local projection under an existing deny directory.
func TestMacPermissionAmbiguousMounts(t *testing.T) {
	share := macFixture(t)
	deny := filepath.Join(share, "deny")
	macMust(t, os.Mkdir(deny, 0700))
	s, err := macScopeFor(&devicePermissions{Protect: true, Directories: []permissionDirectory{{deny, "none"}}}, nil)
	macMust(t, err)
	defer s.close()
	vol := s.share.node.fs
	if !s.mountsOK([]syscall.Statfs_t{vol}) {
		t.Fatal("unique share mount rejected")
	}
	another := vol
	another.Fsid.Val[0]++
	if s.mountsOK([]syscall.Statfs_t{vol, another}) || s.mountsOK([]syscall.Statfs_t{vol, vol}) || s.mountsOK(nil) {
		t.Fatal("missing/ambiguous share mount accepted")
	}
	opaque := syscall.Statfs_t{Flags: macLocal, Fsid: another.Fsid}
	for i, b := range []byte(filepath.Join(deny, "projection")) {
		opaque.Mntonname[i] = int8(b)
	}
	if s.mountsOK([]syscall.Statfs_t{vol, opaque}) {
		t.Fatal("unresolved reverse projection accepted")
	}
}

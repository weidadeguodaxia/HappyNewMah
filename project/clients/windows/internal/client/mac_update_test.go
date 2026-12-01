//go:build !windows

package client

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/binary"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func macTestPlist(version string) []byte {
	return []byte(`<?xml version="1.0"?><plist version="1.0"><dict><key>CFBundleIdentifier</key><string>xyz.hnm.happynewmah.device-client</string><key>CFBundleExecutable</key><string>HappyNewMah</string><key>CFBundleShortVersionString</key><string>` + version + `</string><key>CFBundleVersion</key><string>` + version + `</string></dict></plist>`)
}
func macTestMachO() []byte {
	raw := make([]byte, 32)
	for i, value := range []uint32{0xfeedfacf, 0x100000c, 0, 2, 0, 0, 0, 0} {
		binary.LittleEndian.PutUint32(raw[i*4:], value)
	}
	return raw
}
func macTestZip(t *testing.T, extra string, mode os.FileMode) string {
	t.Helper()
	var data bytes.Buffer
	archive := zip.NewWriter(&data)
	files := []struct {
		name string
		data []byte
		mode os.FileMode
	}{
		{"HappyNewMah.app/Contents/Info.plist", macTestPlist("9.0.0"), 0600},
		{"HappyNewMah.app/Contents/MacOS/HappyNewMah", macTestMachO(), 0700},
	}
	if extra != "" {
		files = append(files, struct {
			name string
			data []byte
			mode os.FileMode
		}{extra, []byte("unexpected"), mode})
	}
	for _, file := range files {
		header := &zip.FileHeader{Name: file.name, Method: zip.Deflate}
		header.SetMode(file.mode)
		writer, err := archive.CreateHeader(header)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = writer.Write(file.data); err != nil {
			t.Fatal(err)
		}
	}
	if err := archive.Close(); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(t.TempDir(), "candidate.zip")
	if err := os.WriteFile(file, data.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
	return file
}

func TestMacReleaseSignatureIsBoundToPlatformAndArchitecture(t *testing.T) {
	sign, value := testSignedRelease(t)
	value.Platform = "macos"
	value.Arch = "arm64"
	value.Path = strings.TrimSuffix(value.Path, ".exe") + ".zip"
	if _, err := verifyReleaseForPlatform(sign(value), "arm64", "macos"); err != nil {
		t.Fatal(err)
	}
	if _, err := verifyReleaseForPlatform(sign(value), "arm64", "windows"); err == nil {
		t.Fatal("Mac ZIP accepted by Windows updater")
	}
	if _, err := verifyReleaseForPlatform(sign(value), "amd64", "macos"); err == nil {
		t.Fatal("wrong Mac architecture accepted")
	}
	value.Path = strings.TrimSuffix(value.Path, ".zip") + ".exe"
	if _, err := verifyReleaseForPlatform(sign(value), "arm64", "macos"); err == nil {
		t.Fatal("wrong package type accepted")
	}
}
func TestMacBundleExtractionChecksIdentityAndRejectsUnsafeEntries(t *testing.T) {
	app, err := extractMacUpdate(macTestZip(t, "", 0), t.TempDir(), Release{Version: "9.0.0"})
	if err != nil {
		t.Fatal(err)
	}
	if err = validateMacBundle(app, "9.0.1"); err == nil {
		t.Fatal("wrong bundle version accepted")
	}
	for _, tc := range []struct {
		name string
		mode os.FileMode
	}{
		{"../escape", 0600}, {"HappyNewMah.app/../../escape", 0600},
		{"Other.app/file", 0600}, {"HappyNewMah.app/link", os.ModeSymlink | 0700},
		{"HappyNewMah.app/Contents/Info.plist", 0600}, {"HappyNewMah.app/a\\b", 0600},
	} {
		if _, err := extractMacUpdate(macTestZip(t, tc.name, tc.mode), t.TempDir(), Release{Version: "9.0.0"}); err == nil {
			t.Fatalf("unsafe entry accepted: %s", tc.name)
		}
	}
	if err = os.WriteFile(filepath.Join(app, "Contents", "MacOS", "HappyNewMah"), []byte("not a binary"), 0700); err != nil {
		t.Fatal(err)
	}
	if err = validateMacBundle(app, "9.0.0"); err == nil {
		t.Fatal("non-Mach-O executable accepted")
	}
}
func TestMacUpdatePathRejectsLinksAndLooseExecutables(t *testing.T) {
	root := t.TempDir()
	app := filepath.Join(root, "HappyNewMah.app")
	executable := filepath.Join(app, "Contents", "MacOS", "HappyNewMah")
	if err := os.MkdirAll(filepath.Dir(executable), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(executable, []byte("old"), 0700); err != nil {
		t.Fatal(err)
	}
	if got, err := macAppRoot(executable); err != nil || got != app {
		t.Fatal(got, err)
	}
	if _, err := macAppRoot(filepath.Join(root, "HappyNewMah")); err == nil {
		t.Fatal("loose executable accepted")
	}
	link := filepath.Join(root, "link.app")
	if err := os.Symlink(app, link); err != nil {
		t.Fatal(err)
	}
	if macSafePath(filepath.Join(link, "Contents", "MacOS", "HappyNewMah")) == nil {
		t.Fatal("linked app accepted")
	}
}

func TestMacBundleInstallAndStartupFailureRestore(t *testing.T) {
	for _, scenario := range []string{"healthy", "launch-fails", "exits", "times-out", "wrong-health", "replace-fails"} {
		t.Run(scenario, func(t *testing.T) {
			root := t.TempDir()
			target := filepath.Join(root, "HappyNewMah.app")
			work := filepath.Join(root, ".hnm-update-test")
			candidate := filepath.Join(work, "candidate.app")
			for _, app := range []string{target, candidate} {
				if err := os.MkdirAll(filepath.Join(app, "Contents", "MacOS"), 0700); err != nil {
					t.Fatal(err)
				}
			}
			old := filepath.Join(target, "Contents", "MacOS", "HappyNewMah")
			next := filepath.Join(candidate, "Contents", "MacOS", "HappyNewMah")
			_ = os.WriteFile(old, []byte("old executable"), 0700)
			_ = os.WriteFile(next, []byte("new executable"), 0700)
			data := filepath.Join(root, "user-data")
			_ = os.WriteFile(data, []byte("credentials/journal preserved"), 0600)
			if scenario == "replace-fails" {
				candidate = filepath.Join(work, "missing.app")
			}
			var calls int
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			launch := func(executable string, args ...string) (*exec.Cmd, error) {
				calls++
				if scenario == "launch-fails" && calls == 1 {
					return nil, os.ErrPermission
				}
				script := "exit 0"
				if calls == 1 && scenario != "exits" && scenario != "replace-fails" {
					script = "sleep 2"
				}
				command := exec.CommandContext(ctx, "/bin/sh", "-c", script)
				if err := command.Start(); err != nil {
					return nil, err
				}
				if calls == 1 && scenario == "healthy" {
					_ = os.WriteFile(filepath.Join(work, "healthy"), []byte("nonce"), 0600)
				}
				if calls == 1 && scenario == "wrong-health" {
					_ = os.WriteFile(filepath.Join(work, "healthy"), []byte("wrong"), 0600)
				}
				if len(args) > 0 && args[0] == "--hnm-update-result" {
					go command.Wait()
				}
				return command, nil
			}
			err := applyMacBundle(work, target, candidate, "9.0.0", "nonce", launch, func(c *exec.Cmd) { _ = c.Process.Kill() }, 250*time.Millisecond)
			if scenario != "replace-fails" && err != nil {
				t.Fatal(err)
			}
			raw, _ := os.ReadFile(filepath.Join(target, "Contents", "MacOS", "HappyNewMah"))
			if scenario == "healthy" {
				if string(raw) != "new executable" {
					t.Fatal("new bundle not installed")
				}
				if backup, _ := os.ReadFile(filepath.Join(work, "previous.app", "Contents", "MacOS", "HappyNewMah")); string(backup) != "old executable" {
					t.Fatal("old bundle not retained")
				}
			} else if string(raw) != "old executable" || calls < 1 {
				t.Fatalf("old bundle not restored: %s calls=%d", raw, calls)
			}
			if raw, _ := os.ReadFile(data); string(raw) != "credentials/journal preserved" {
				t.Fatal("user data changed")
			}
		})
	}
}

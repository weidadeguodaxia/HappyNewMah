//go:build windows

package client

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

func updateWorkRoot(path string) string { return filepath.Dir(path) }
func updateCandidateName() string       { return "candidate.exe" }

// Check every ancestor: junctions and symlinks cannot redirect executable replacement.
func safeUpdatePath(path string) error {
	if !filepath.IsAbs(path) {
		return errors.New("更新路径无效")
	}
	for p := filepath.Clean(path); ; p = filepath.Dir(p) {
		name, err := syscall.UTF16PtrFromString(p)
		if err != nil {
			return errors.New("更新路径无效")
		}
		attributes, err := syscall.GetFileAttributes(name)
		if err != nil || attributes&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
			return errors.New("更新路径不可访问或包含链接，请移到普通用户目录后重试")
		}
		if filepath.Dir(p) == p {
			break
		}
	}
	return nil
}
func copyExecutable(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0700)
	if err != nil {
		return err
	}
	_, err = io.Copy(out, in)
	if err == nil {
		err = out.Sync()
	}
	closeErr := out.Close()
	if err == nil {
		err = closeErr
	}
	return err
}
func writePlan(path string, value any) error {
	raw, err := json.Marshal(value)
	if err != nil {
		return err
	}
	return os.WriteFile(path, raw, 0600)
}
func startUpdateHelper(ctx context.Context, work, target string, envelope UpdateEnvelope, previous string) error {
	helper := filepath.Join(work, "helper.exe")
	if err := copyExecutable(target, helper); err != nil {
		return errors.New("无法准备更新助手")
	}
	nonce := make([]byte, 24)
	if _, err := rand.Read(nonce); err != nil {
		return err
	}
	plan := updatePlan{Target: target, PID: uint32(os.Getpid()), Nonce: hex.EncodeToString(nonce), Release: envelope, PreviousVersion: previous}
	if err := writePlan(filepath.Join(work, "plan.json"), plan); err != nil {
		return err
	}
	command := exec.Command(helper, "--hnm-apply-update", work)
	command.SysProcAttr = &syscall.SysProcAttr{CreationFlags: 0x08000000, HideWindow: true}
	if err := command.Start(); err != nil {
		return errors.New("Windows 拒绝启动更新助手")
	}
	ready := filepath.Join(work, "ready")
	for i := 0; i < 100; i++ {
		if raw, err := os.ReadFile(ready); err == nil && string(raw) == plan.Nonce {
			_ = command.Process.Release()
			return nil
		}
		select {
		case <-ctx.Done():
			_ = command.Process.Kill()
			_ = command.Wait()
			return errors.New("更新已取消")
		case <-time.After(100 * time.Millisecond):
		}
	}
	_ = command.Process.Kill()
	_ = command.Wait()
	return errors.New("更新助手未就绪，保留当前版本")
}

// RunUpdateHelper is called before the UI mutex. It only accepts a signed newer
// release and a sibling work directory; no shell commands, arbitrary URLs or elevation.
func RunUpdateHelper(args []string) bool {
	if len(args) < 1 || args[0] != "--hnm-apply-update" {
		return false
	}
	if len(args) != 2 {
		return true
	}
	work := filepath.Clean(args[1])
	self, err := os.Executable()
	if err != nil || !strings.EqualFold(self, filepath.Join(work, "helper.exe")) {
		return true
	}
	raw, err := os.ReadFile(filepath.Join(work, "plan.json"))
	if err != nil || len(raw) > 16384 {
		return true
	}
	var plan updatePlan
	if json.Unmarshal(raw, &plan) != nil || len(plan.Nonce) != 48 || plan.PID == 0 {
		return true
	}
	value, err := VerifyRelease(plan.Release, runtime.GOARCH)
	if err != nil || plan.PreviousVersion != Version || !NewerVersion(value.Version, Version) || filepath.Clean(filepath.Dir(work)) != filepath.Clean(filepath.Dir(plan.Target)) || !strings.HasPrefix(filepath.Base(work), ".hnm-update-") {
		return true
	}
	if safeUpdatePath(plan.Target) != nil || safeUpdatePath(work) != nil {
		return true
	}
	candidate := filepath.Join(work, "candidate.exe")
	backup := filepath.Join(work, "previous.exe")
	if verifyPackage(candidate, value) != nil {
		return true
	}
	// Hold the process object, rather than repeatedly checking a reusable PID.
	parent, err := syscall.OpenProcess(0x00100000|0x1000, false, plan.PID)
	if err != nil {
		return true
	}
	defer syscall.CloseHandle(parent)
	query := kernel32.NewProc("QueryFullProcessImageNameW")
	buffer := make([]uint16, 32768)
	size := uint32(len(buffer))
	r, _, _ := query.Call(uintptr(parent), 0, uintptr(unsafe.Pointer(&buffer[0])), uintptr(unsafe.Pointer(&size)))
	if r == 0 || !strings.EqualFold(syscall.UTF16ToString(buffer[:size]), plan.Target) {
		return true
	}
	if os.WriteFile(filepath.Join(work, "ready"), []byte(plan.Nonce), 0600) != nil {
		return true
	}
	if status, err := syscall.WaitForSingleObject(parent, 30000); err != nil || status != 0 {
		return true
	}
	commit, err := os.ReadFile(filepath.Join(work, "commit"))
	if err != nil || string(commit) != plan.Nonce {
		launchClient(plan.Target)
		return true
	}
	if safeUpdatePath(plan.Target) != nil || verifyPackage(candidate, value) != nil {
		recordUpdateResult(work, "更新文件复核失败，保留当前版本")
		launchClient(plan.Target, "--hnm-update-result", work)
		return true
	}
	if err = os.Rename(plan.Target, backup); err != nil {
		recordUpdateResult(work, "客户端文件被占用，更新失败；保留当前版本")
		launchClient(plan.Target, "--hnm-update-result", work)
		return true
	}
	if err = os.Rename(candidate, plan.Target); err != nil {
		restoreUpdate(work, plan, backup, nil)
		return true
	}
	_ = os.Remove(filepath.Join(work, "healthy"))
	command := exec.Command(plan.Target, "--hnm-update-health", work, plan.Nonce)
	command.Dir = filepath.Dir(plan.Target)
	if err = command.Start(); err != nil {
		restoreUpdate(work, plan, backup, nil)
		return true
	}
	for i := 0; i < 300; i++ {
		if health, err := os.ReadFile(filepath.Join(work, "healthy")); err == nil && string(health) == plan.Nonce {
			recordUpdateResult(work, "客户端已更新至 "+value.Version)
			_ = command.Process.Release()
			// Keep previous.exe for recovery; no data files are touched.
			_ = os.Remove(filepath.Join(work, "ready"))
			return true
		}
		time.Sleep(100 * time.Millisecond)
	}
	restoreUpdate(work, plan, backup, command)
	return true
}
func recordUpdateResult(work, message string) {
	_ = os.WriteFile(filepath.Join(work, "result.txt"), []byte(message), 0600)
}
func launchClient(path string, args ...string) {
	command := exec.Command(path, args...)
	command.Dir = filepath.Dir(path)
	if command.Start() == nil {
		_ = command.Process.Release()
	}
}
func restoreUpdate(work string, plan updatePlan, backup string, command *exec.Cmd) {
	if command != nil {
		_ = command.Process.Kill()
		_ = command.Wait()
	}
	// A scanner may briefly hold the file. Retry only replacement, never execution.
	var err error
	for i := 0; i < 50; i++ {
		err = replaceFile(backup, plan.Target)
		if err == nil {
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	if err != nil {
		recordUpdateResult(work, "更新失败且恢复被 Windows 阻止，旧程序保留在 previous.exe，请手动恢复")
		return
	}
	recordUpdateResult(work, "新版启动失败，已恢复旧版本")
	launchClient(plan.Target, "--hnm-update-result", work)
}

// MarkUpdateHealthy is invoked only after data and the actual UI initialize.
func MarkUpdateHealthy(args []string) string {
	if len(args) < 2 || (args[0] != "--hnm-update-health" && args[0] != "--hnm-update-result") {
		return ""
	}
	work := filepath.Clean(args[1])
	self, err := os.Executable()
	if err != nil || filepath.Dir(work) != filepath.Dir(self) || !strings.HasPrefix(filepath.Base(work), ".hnm-update-") || safeUpdatePath(work) != nil {
		return ""
	}
	raw, err := os.ReadFile(filepath.Join(work, "plan.json"))
	var plan updatePlan
	if err != nil || json.Unmarshal(raw, &plan) != nil || !strings.EqualFold(plan.Target, self) {
		return ""
	}
	if args[0] == "--hnm-update-health" && len(args) == 3 && len(args[2]) == 48 && args[2] == plan.Nonce {
		value, verifyErr := VerifyRelease(plan.Release, runtime.GOARCH)
		if verifyErr != nil || value.Version != Version {
			return "更新后的版本与发布清单不一致"
		}
		if err = os.WriteFile(filepath.Join(work, "healthy"), []byte(plan.Nonce), 0600); err != nil {
			return "无法确认更新启动，请联系管理员"
		}
		return "客户端已更新至 " + Version
	}
	if args[0] == "--hnm-update-result" {
		result, _ := os.ReadFile(filepath.Join(work, "result.txt"))
		if len(result) < 512 {
			return string(result)
		}
	}
	return ""
}

//go:build darwin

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
	"strconv"
	"strings"
	"syscall"
	"time"
)

func safeUpdatePath(executable string) error {
	if _, err := macAppRoot(executable); err != nil {
		return err
	}
	return macSafePath(executable)
}
func updateWorkRoot(executable string) string {
	app, _ := macAppRoot(executable)
	return filepath.Dir(app)
}
func updateCandidateName() string { return "candidate.zip" }

func copyMacExecutable(source, target string) error {
	input, err := os.Open(source)
	if err != nil {
		return err
	}
	defer input.Close()
	output, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0700)
	if err != nil {
		return err
	}
	_, err = io.Copy(output, input)
	syncErr := output.Sync()
	closeErr := output.Close()
	if err != nil {
		return err
	}
	if syncErr != nil {
		return syncErr
	}
	return closeErr
}
func startUpdateHelper(ctx context.Context, work, executable string, envelope UpdateEnvelope, previous string) error {
	app, err := macAppRoot(executable)
	if err != nil {
		return err
	}
	nonce := make([]byte, 24)
	if _, err = rand.Read(nonce); err != nil {
		return err
	}
	plan := macUpdatePlan{Target: app, PID: os.Getpid(), Nonce: hex.EncodeToString(nonce), PreviousVersion: previous, Release: envelope}
	if err = writeMacPlan(work, plan); err != nil {
		return err
	}
	helper := filepath.Join(work, "helper")
	if err = copyMacExecutable(executable, helper); err != nil {
		return err
	}
	command := exec.Command(helper, "--hnm-apply-update", work)
	command.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err = command.Start(); err != nil {
		return errors.New("macOS 拒绝启动更新助手，保留当前版本")
	}
	for i := 0; i < 100; i++ {
		if raw, err := os.ReadFile(filepath.Join(work, "ready")); err == nil && string(raw) == plan.Nonce {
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
	return errors.New("更新助手未就绪，请确认应用目录可写，保留当前版本")
}

func launchMacClient(executable string, args ...string) (*exec.Cmd, error) {
	command := exec.Command(executable, args...)
	command.Dir = filepath.Dir(executable)
	command.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	err := command.Start()
	return command, err
}
func stopMacClient(command *exec.Cmd) { _ = syscall.Kill(-command.Process.Pid, syscall.SIGKILL) }

// Register NOTE_EXIT before reporting ready: a reusable PID is never used as
// proof that the original application has exited.
func RunUpdateHelper(args []string) bool {
	if len(args) == 0 || args[0] != "--hnm-apply-update" {
		return false
	}
	if len(args) != 2 {
		return true
	}
	work := filepath.Clean(args[1])
	self, err := os.Executable()
	if err != nil || self != filepath.Join(work, "helper") || macSafePath(self) != nil || !strings.HasPrefix(filepath.Base(work), ".hnm-update-") {
		return true
	}
	raw, err := os.ReadFile(filepath.Join(work, "plan.json"))
	var plan macUpdatePlan
	if err != nil || len(raw) > 16384 || json.Unmarshal(raw, &plan) != nil || plan.PID <= 1 || len(plan.Nonce) != 48 {
		return true
	}
	if _, err = hex.DecodeString(plan.Nonce); err != nil {
		return true
	}
	value, err := VerifyRelease(plan.Release, runtime.GOARCH)
	executable := filepath.Join(plan.Target, "Contents", "MacOS", "HappyNewMah")
	app, appErr := macAppRoot(executable)
	if err != nil || appErr != nil || app != plan.Target || filepath.Dir(work) != filepath.Dir(app) || plan.PreviousVersion != ClientVersion() || !NewerVersion(value.Version, ClientVersion()) || safeUpdatePath(executable) != nil {
		return true
	}
	if validateMacBundle(app, plan.PreviousVersion) != nil || verifyPackage(filepath.Join(work, "candidate.zip"), value) != nil {
		return true
	}
	candidate, err := extractMacUpdate(filepath.Join(work, "candidate.zip"), work, value)
	if err != nil {
		recordMacUpdateResult(work, err.Error())
		return true
	}
	parent, err := exec.Command("/bin/ps", "-ww", "-p", strconv.Itoa(plan.PID), "-o", "comm=").Output()
	if err != nil || strings.TrimSpace(string(parent)) != executable {
		return true
	}
	queue, err := syscall.Kqueue()
	if err != nil {
		return true
	}
	defer syscall.Close(queue)
	syscall.CloseOnExec(queue)
	watch := syscall.Kevent_t{Ident: uint64(plan.PID), Filter: syscall.EVFILT_PROC, Flags: syscall.EV_ADD | syscall.EV_ENABLE | syscall.EV_ONESHOT, Fflags: syscall.NOTE_EXIT}
	if _, err = syscall.Kevent(queue, []syscall.Kevent_t{watch}, nil, nil); err != nil {
		return true
	}
	if os.WriteFile(filepath.Join(work, "ready"), []byte(plan.Nonce), 0600) != nil {
		return true
	}
	events := make([]syscall.Kevent_t, 1)
	deadline := syscall.NsecToTimespec((30 * time.Second).Nanoseconds())
	n, err := syscall.Kevent(queue, nil, events, &deadline)
	if err != nil || n != 1 || events[0].Fflags&syscall.NOTE_EXIT == 0 {
		return true
	}
	commit, err := os.ReadFile(filepath.Join(work, "commit"))
	if err != nil || string(commit) != plan.Nonce {
		_, _ = launchMacClient(executable)
		return true
	}
	if macSafePath(app) != nil || verifyPackage(filepath.Join(work, "candidate.zip"), value) != nil || validateMacBundle(candidate, value.Version) != nil {
		recordMacUpdateResult(work, "更新复核失败，保留当前版本")
		_, _ = launchMacClient(executable, "--hnm-update-result", work)
		return true
	}
	if err = applyMacBundle(work, app, candidate, value.Version, plan.Nonce, launchMacClient, stopMacClient, 30*time.Second); err != nil {
		recordMacUpdateResult(work, "更新失败，恢复材料保留在 previous.app；请核对应用后重试："+err.Error())
	}
	return true
}

// The Go process marks healthy only after JXA reports a real initialized window.
func MarkUpdateHealthy(args []string) string {
	if len(args) < 2 || (args[0] != "--hnm-update-health" && args[0] != "--hnm-update-result") {
		return ""
	}
	executable, err := os.Executable()
	if err != nil {
		return ""
	}
	app, err := macAppRoot(executable)
	if err != nil {
		return ""
	}
	work := filepath.Clean(args[1])
	if filepath.Dir(work) != filepath.Dir(app) || !strings.HasPrefix(filepath.Base(work), ".hnm-update-") || macSafePath(work) != nil {
		return ""
	}
	raw, err := os.ReadFile(filepath.Join(work, "plan.json"))
	var plan macUpdatePlan
	if err != nil || len(raw) > 16384 || json.Unmarshal(raw, &plan) != nil || plan.Target != app {
		return ""
	}
	if args[0] == "--hnm-update-health" && len(args) == 3 && len(args[2]) == 48 && args[2] == plan.Nonce {
		value, err := VerifyRelease(plan.Release, runtime.GOARCH)
		if err != nil || value.Version != ClientVersion() || validateMacBundle(app, ClientVersion()) != nil {
			return "更新后的版本与发布清单不一致"
		}
		if os.WriteFile(filepath.Join(work, "healthy"), []byte(plan.Nonce), 0600) != nil {
			return "无法确认更新启动，请检查目录权限"
		}
		return "客户端已更新至 " + ClientVersion()
	}
	if args[0] == "--hnm-update-result" {
		result, _ := os.ReadFile(filepath.Join(work, "result.txt"))
		if len(result) < 1024 {
			return string(result)
		}
	}
	return ""
}

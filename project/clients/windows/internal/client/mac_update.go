//go:build !windows

package client

import (
	"archive/zip"
	"debug/macho"
	"encoding/json"
	"encoding/xml"
	"errors"
	"io"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strings"
	"time"
)

type macUpdatePlan struct {
	Target          string         `json:"target"`
	PID             int            `json:"pid"`
	Nonce           string         `json:"nonce"`
	PreviousVersion string         `json:"previousVersion"`
	Release         UpdateEnvelope `json:"release"`
}

func macAppRoot(executable string) (string, error) {
	app := filepath.Dir(filepath.Dir(filepath.Dir(executable)))
	if !filepath.IsAbs(executable) || filepath.Ext(app) != ".app" || executable != filepath.Join(app, "Contents", "MacOS", "HappyNewMah") {
		return "", errors.New("请将完整 HappyNewMah.app 放入当前用户可写目录后更新")
	}
	return app, nil
}

func macSafePath(value string) error {
	if !filepath.IsAbs(value) {
		return errors.New("更新路径必须是绝对路径")
	}
	for p := filepath.Clean(value); ; p = filepath.Dir(p) {
		info, err := os.Lstat(p)
		if err != nil || info.Mode()&os.ModeSymlink != 0 {
			return errors.New("更新路径不可访问或包含链接，请将应用移到普通目录")
		}
		if filepath.Dir(p) == p {
			break
		}
	}
	return nil
}

// Only a single regular app bundle is accepted. No links, traversal, duplicate
// entries, devices or unbounded decompression may reach the installed app.
func extractMacUpdate(packagePath, work string, release Release) (string, error) {
	archive, err := zip.OpenReader(packagePath)
	if err != nil {
		return "", errors.New("macOS 更新包不是有效 ZIP")
	}
	defer archive.Close()
	if len(archive.File) == 0 || len(archive.File) > 512 {
		return "", errors.New("macOS 更新包文件数量无效")
	}
	stage := filepath.Join(work, "unpacked")
	if err = os.Mkdir(stage, 0700); err != nil {
		return "", err
	}
	seen := map[string]bool{}
	var total uint64
	for _, file := range archive.File {
		name := strings.TrimSuffix(file.Name, "/")
		if name == "" || path.Clean(name) != name || strings.ContainsAny(name, "\\:\x00") || (name != "HappyNewMah.app" && !strings.HasPrefix(name, "HappyNewMah.app/")) || seen[name] || (!file.Mode().IsDir() && !file.Mode().IsRegular()) {
			return "", errors.New("macOS 更新包包含不安全的文件路径或类型")
		}
		seen[name] = true
		if file.UncompressedSize64 > 256*1024*1024-total {
			return "", errors.New("macOS 更新包解压大小超限")
		}
		total += file.UncompressedSize64
		target := filepath.Join(stage, filepath.FromSlash(name))
		if file.Mode().IsDir() {
			if err = os.MkdirAll(target, 0700); err != nil {
				return "", err
			}
			continue
		}
		if err = os.MkdirAll(filepath.Dir(target), 0700); err != nil {
			return "", err
		}
		input, err := file.Open()
		if err != nil {
			return "", err
		}
		output, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600|file.Mode().Perm()&0111)
		if err != nil {
			input.Close()
			return "", err
		}
		n, copyErr := io.Copy(output, io.LimitReader(input, int64(file.UncompressedSize64)+1))
		syncErr := output.Sync()
		closeErr := output.Close()
		input.Close()
		if copyErr != nil || syncErr != nil || closeErr != nil || uint64(n) != file.UncompressedSize64 {
			return "", errors.New("macOS 更新包解压校验失败")
		}
	}
	app := filepath.Join(stage, "HappyNewMah.app")
	if err = validateMacBundle(app, release.Version); err != nil {
		return "", err
	}
	return app, nil
}

func validateMacBundle(app, version string) error {
	raw, err := os.ReadFile(filepath.Join(app, "Contents", "Info.plist"))
	if err != nil || len(raw) > 65536 {
		return errors.New("macOS 应用信息缺失或过大")
	}
	var document struct {
		Dict struct {
			Items []struct {
				XMLName xml.Name
				Text    string `xml:",chardata"`
			} `xml:",any"`
		} `xml:"dict"`
	}
	if xml.Unmarshal(raw, &document) != nil {
		return errors.New("macOS 应用信息无效")
	}
	values := map[string]string{}
	for i, item := range document.Dict.Items {
		if item.XMLName.Local == "key" && i+1 < len(document.Dict.Items) && document.Dict.Items[i+1].XMLName.Local == "string" {
			if _, exists := values[item.Text]; exists {
				return errors.New("macOS 应用信息包含重复字段")
			}
			values[item.Text] = document.Dict.Items[i+1].Text
		}
	}
	if values["CFBundleIdentifier"] != "xyz.hnm.happynewmah.device-client" || values["CFBundleExecutable"] != "HappyNewMah" || values["CFBundleShortVersionString"] != version || values["CFBundleVersion"] != version {
		return errors.New("macOS 应用身份或版本与签名清单不一致")
	}
	executable := filepath.Join(app, "Contents", "MacOS", "HappyNewMah")
	info, err := os.Lstat(executable)
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0100 == 0 {
		return errors.New("macOS 应用主程序类型或权限无效")
	}
	binary, err := macho.Open(executable)
	if err != nil {
		return errors.New("macOS 应用主程序不是 Mach-O")
	}
	defer binary.Close()
	if binary.Cpu != macho.CpuArm64 || binary.Type != macho.TypeExec {
		return errors.New("macOS 更新包架构无效")
	}
	return nil
}

func writeMacPlan(work string, plan macUpdatePlan) error {
	raw, err := json.Marshal(plan)
	if err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(work, "plan.json"), raw, 0600)
}
func recordMacUpdateResult(work, message string) {
	_ = os.WriteFile(filepath.Join(work, "result.txt"), []byte(message), 0600)
}

type macLauncher func(string, ...string) (*exec.Cmd, error)

// Installation touches only the bundle. User credentials and the task journal
// remain in Application Support. Failed starts restore and launch the old app.
func applyMacBundle(work, target, candidate, version, nonce string, launch macLauncher, stop func(*exec.Cmd), timeout time.Duration) error {
	backup := filepath.Join(work, "previous.app")
	if err := os.Rename(target, backup); err != nil {
		return err
	}
	rollback := func(command *exec.Cmd) error {
		if command != nil {
			stop(command)
		}
		if _, err := os.Lstat(target); err == nil {
			if err = os.Rename(target, filepath.Join(work, "failed.app")); err != nil {
				return err
			}
		}
		if err := os.Rename(backup, target); err != nil {
			return err
		}
		recordMacUpdateResult(work, "新版启动失败，已恢复旧版本")
		_, err := launch(filepath.Join(target, "Contents", "MacOS", "HappyNewMah"), "--hnm-update-result", work)
		return err
	}
	if err := os.Rename(candidate, target); err != nil {
		if restoreErr := rollback(nil); restoreErr != nil {
			return restoreErr
		}
		return err
	}
	command, err := launch(filepath.Join(target, "Contents", "MacOS", "HappyNewMah"), "--hnm-update-health", work, nonce)
	if err != nil {
		return rollback(nil)
	}
	done := make(chan error, 1)
	go func() { done <- command.Wait() }()
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	ticker := time.NewTicker(100 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-done:
			return rollback(nil)
		case <-timer.C:
			stop(command)
			<-done
			return rollback(nil)
		case <-ticker.C:
			raw, err := os.ReadFile(filepath.Join(work, "healthy"))
			if err == nil && string(raw) == nonce {
				recordMacUpdateResult(work, "客户端已更新至 "+version)
				return nil
			}
		}
	}
}

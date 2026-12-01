package client

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	_ "embed"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"time"
)

//go:embed release-public-key.txt
var releasePublicKey string

type UpdateEnvelope struct {
	Payload   string `json:"payload"`
	Signature string `json:"signature"`
}
type Release struct {
	Format   string `json:"format"`
	Version  string `json:"version"`
	Platform string `json:"platform"`
	Arch     string `json:"arch"`
	Size     int64  `json:"size"`
	SHA256   string `json:"sha256"`
	Path     string `json:"path"`
}
type UpdateInfo struct {
	State     string `json:"state"`
	Message   string `json:"message"`
	Version   string `json:"version"`
	Available bool   `json:"available"`
}
type UpdateRequest struct {
	RequestID string `json:"requestId"`
	Version   string `json:"version"`
	ExpiresAt string `json:"expiresAt"`
}
type updateSettings struct {
	AutoUpdate  bool   `json:"autoUpdate"`
	LastRequest string `json:"lastRequest"`
}
type updateUI interface {
	UpdateInfo(UpdateInfo)
	ExitForUpdate()
}

func (s *Store) UpdateSettings() (updateSettings, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var value updateSettings
	raw, err := s.read("updates.bin")
	if errors.Is(err, os.ErrNotExist) {
		return value, nil
	}
	if err != nil {
		return value, err
	}
	err = json.Unmarshal(raw, &value)
	return value, err
}
func (s *Store) saveUpdateSettings(value updateSettings) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	raw, err := json.Marshal(value)
	if err != nil {
		return err
	}
	return s.write("updates.bin", raw)
}

var releaseVersion = regexp.MustCompile(`^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$`)

func NewerVersion(next, current string) bool {
	if !releaseVersion.MatchString(next) || !releaseVersion.MatchString(current) {
		return false
	}
	a, b := strings.Split(next, "."), strings.Split(current, ".")
	for i := range a {
		x, _ := strconv.Atoi(a[i])
		y, _ := strconv.Atoi(b[i])
		if x != y {
			return x > y
		}
	}
	return false
}
func VerifyRelease(envelope UpdateEnvelope, arch string) (Release, error) {
	return verifyReleaseForPlatform(envelope, arch, devicePlatform())
}

func verifyReleaseForPlatform(envelope UpdateEnvelope, arch, platform string) (Release, error) {
	var value Release
	key, err := base64.StdEncoding.DecodeString(strings.TrimSpace(releasePublicKey))
	if err != nil || len(key) != ed25519.PublicKeySize {
		return value, errors.New("发布公钥无效")
	}
	payload, err := base64.StdEncoding.DecodeString(envelope.Payload)
	if err != nil || len(payload) > 4096 {
		return value, errors.New("更新清单无效")
	}
	sig, err := base64.StdEncoding.DecodeString(envelope.Signature)
	if err != nil || !ed25519.Verify(key, payload, sig) {
		return value, errors.New("更新包发布签名验证失败，已停止更新")
	}
	extension := ".exe"
	if platform == "macos" {
		extension = ".zip"
	}
	if (platform != "windows" && platform != "macos") || (platform == "macos" && arch != "arm64") {
		return Release{}, errors.New("不支持的更新平台或架构")
	}
	if json.Unmarshal(payload, &value) != nil || value.Format != "HNM-CLIENT-UPDATE-1" || value.Platform != platform || value.Arch != arch || !releaseVersion.MatchString(value.Version) || value.Size < 1024 || value.Size > 128*1024*1024 || !regexp.MustCompile(`^[a-f0-9]{64}$`).MatchString(value.SHA256) || value.Path != "/device/releases/"+value.SHA256+extension {
		return Release{}, errors.New("更新清单内容无效")
	}
	return value, nil
}
func verifyPackage(path string, value Release) error {
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() || info.Size() != value.Size {
		return errors.New("更新文件大小或类型不匹配")
	}
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	h := sha256.New()
	_, err = io.Copy(h, f)
	if err != nil || hex.EncodeToString(h.Sum(nil)) != value.SHA256 {
		return errors.New("更新文件校验失败，保留当前版本")
	}
	return nil
}
func (e *Engine) AutoUpdate() bool { return e.autoUpdate.Load() }
func (e *Engine) SetAutoUpdate(value bool) error {
	e.updateMu.Lock()
	defer e.updateMu.Unlock()
	settings, err := e.Store.UpdateSettings()
	if err != nil {
		return errors.New("无法读取自动更新设置")
	}
	settings.AutoUpdate = value
	if err = e.Store.saveUpdateSettings(settings); err != nil {
		return errors.New("无法保存自动更新设置")
	}
	e.autoUpdate.Store(value)
	if !value {
		e.mu.Lock()
		if e.updateRemote && e.updateCancel != nil {
			e.updateCancel()
		}
		e.mu.Unlock()
	}
	go func() { _ = e.sendHeartbeat() }()
	return nil
}
func (e *Engine) updaterStatus() map[string]any {
	e.updateMu.Lock()
	defer e.updateMu.Unlock()
	return map[string]any{"protocol": 1, "autoUpdate": e.AutoUpdate(), "arch": runtime.GOARCH, "state": e.updateInfo.State, "message": e.updateInfo.Message}
}
func (e *Engine) heartbeat() map[string]any {
	value := map[string]any{"type": "heartbeat", "enabled": e.Enabled(), "running": e.running(), "control": e.controlStatus(), "network": e.networkStatus()}
	if ubuntuDesktop {
		delete(value, "network")
	} else {
		value["updater"] = e.updaterStatus()
	}
	return value
}
func (e *Engine) publishUpdate(info UpdateInfo) {
	e.updateMu.Lock()
	if e.startupUpdateError != "" && (info.State == "available" || info.State == "up_to_date") {
		info.Message = e.startupUpdateError + "；" + info.Message
		info.State = "failed"
	}
	e.updateInfo = info
	e.updateMu.Unlock()
	if ui, ok := e.UI.(updateUI); ok {
		ui.UpdateInfo(info)
	}
	_ = e.sendHeartbeat()
}

// Preserve rollback feedback across the first automatic version check.
func (e *Engine) UpdateStartupResult(message string) {
	if strings.HasPrefix(message, "客户端已更新至 ") {
		return
	}
	e.updateMu.Lock()
	e.startupUpdateError = message
	e.updateMu.Unlock()
}
func (e *Engine) fetchRelease(ctx context.Context) (UpdateEnvelope, Release, error) {
	var envelope UpdateEnvelope
	// Credentials are never sent to a URL supplied by the server or a command.
	if !trustedEndpoint(e.endpoint()) {
		return envelope, Release{}, errors.New("更新入口与内置地址不一致")
	}
	req, err := http.NewRequestWithContext(ctx, "GET", e.endpoint()+"/device/update/"+runtime.GOARCH, nil)
	if err != nil {
		return envelope, Release{}, err
	}
	req.Header.Set("Authorization", "Bearer "+e.credentials().Token)
	response, err := e.HTTP.Do(req)
	if err != nil {
		return envelope, Release{}, errors.New("无法检查更新，请检查网络或稍后重试")
	}
	defer response.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(response.Body, 16385))
	if err != nil || response.StatusCode != 200 || len(raw) > 16384 || json.Unmarshal(raw, &envelope) != nil {
		return envelope, Release{}, errors.New("新版信息暂不可用，稍后自动重试")
	}
	value, err := VerifyRelease(envelope, runtime.GOARCH)
	return envelope, value, err
}
func (e *Engine) watchUpdates(ctx context.Context) {
	e.CheckUpdates(ctx)
	ticker := time.NewTicker(10 * time.Minute)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			e.CheckUpdates(ctx)
		}
	}
}
func (e *Engine) CheckUpdates(ctx context.Context) {
	if e.credentials().Token == "" {
		e.publishUpdate(UpdateInfo{State: "idle", Message: "绑定后自动检查更新"})
		return
	}
	e.mu.Lock()
	if e.updating {
		e.mu.Unlock()
		return
	}
	e.mu.Unlock()
	_, value, err := e.fetchRelease(ctx)
	e.mu.Lock()
	busy := e.updating
	e.mu.Unlock()
	if busy {
		return
	}
	if err != nil {
		e.publishUpdate(UpdateInfo{State: "failed", Message: err.Error()})
		return
	}
	if NewerVersion(value.Version, ClientVersion()) {
		e.publishUpdate(UpdateInfo{State: "available", Message: "新版发布建议更新", Version: value.Version, Available: true})
	} else {
		e.publishUpdate(UpdateInfo{State: "up_to_date", Message: "已是最新版本", Version: ClientVersion()})
	}
}
func (e *Engine) RemoteUpdate(ctx context.Context, request UpdateRequest) {
	expires, err := time.Parse(time.RFC3339Nano, request.ExpiresAt)
	if err != nil || !expires.After(time.Now()) || expires.After(time.Now().Add(3*time.Minute)) || !uuidPattern.MatchString(request.RequestID) || !NewerVersion(request.Version, ClientVersion()) {
		return
	}
	if !e.AutoUpdate() {
		e.publishUpdate(UpdateInfo{State: "denied", Message: "未开启允许自动更新"})
		return
	}
	e.updateMu.Lock()
	settings, err := e.Store.UpdateSettings()
	if err != nil || settings.LastRequest == request.RequestID {
		e.updateMu.Unlock()
		return
	}
	settings.LastRequest = request.RequestID
	err = e.Store.saveUpdateSettings(settings)
	e.updateMu.Unlock()
	if err != nil {
		return
	}
	e.PerformUpdate(ctx, true, request.Version)
}
func (e *Engine) PerformUpdate(parent context.Context, remote bool, target string) {
	if remote && !e.AutoUpdate() {
		return
	}
	if e.credentials().Token == "" {
		e.publishUpdate(UpdateInfo{State: "failed", Message: "请先绑定电脑后再检查更新"})
		return
	}
	e.mu.Lock()
	if e.updating {
		e.mu.Unlock()
		return
	}
	if e.active != "" {
		e.mu.Unlock()
		e.publishUpdate(UpdateInfo{State: "busy", Message: "请等待当前操作结束后再更新", Available: true})
		return
	}
	ctx, cancel := context.WithTimeout(parent, 10*time.Minute)
	e.updating = true
	e.updateCancel = cancel
	e.updateRemote = remote
	e.mu.Unlock()
	started := false
	defer func() {
		cancel()
		e.mu.Lock()
		if !started {
			e.updating = false
		}
		e.updateCancel = nil
		e.mu.Unlock()
	}()
	e.updateMu.Lock()
	e.startupUpdateError = ""
	e.updateMu.Unlock()
	e.publishUpdate(UpdateInfo{State: "checking", Message: "正在检查新版…"})
	envelope, value, err := e.fetchRelease(ctx)
	if err == nil && !NewerVersion(value.Version, ClientVersion()) {
		e.publishUpdate(UpdateInfo{State: "up_to_date", Message: "已是最新版本", Version: ClientVersion()})
		return
	}
	if err == nil && target != "" && target != value.Version {
		err = errors.New("发布版本已经变化，请重新下发更新")
	}
	if err == nil {
		e.publishUpdate(UpdateInfo{State: "downloading", Message: "正在下载更新，请稍候…", Version: value.Version})
		err = e.prepareUpdate(ctx, envelope, value, remote)
		started = err == nil
	}
	if err != nil {
		e.publishUpdate(UpdateInfo{State: "failed", Message: err.Error(), Version: value.Version, Available: true})
	}
}
func (e *Engine) prepareUpdate(ctx context.Context, envelope UpdateEnvelope, value Release, remote bool) error {
	executable, err := os.Executable()
	if err != nil {
		return errors.New("无法定位当前客户端")
	}
	if err = safeUpdatePath(executable); err != nil {
		return err
	}
	work, err := os.MkdirTemp(updateWorkRoot(executable), ".hnm-update-")
	if err != nil {
		return errors.New("客户端目录不可写，请将程序移到当前用户可写目录后重试")
	}
	keep := false
	defer func() {
		if !keep {
			os.RemoveAll(work)
		}
	}()
	candidate := filepath.Join(work, updateCandidateName())
	req, err := http.NewRequestWithContext(ctx, "GET", e.endpoint()+value.Path, nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+e.credentials().Token)
	// HTTP connection and read deadlines are separate from the small metadata timeout.
	httpClient := *e.HTTP
	httpClient.Timeout = 10 * time.Minute
	response, err := httpClient.Do(req)
	if err != nil {
		return errors.New("更新下载中断，请重试")
	}
	defer response.Body.Close()
	if response.StatusCode != 200 {
		return errors.New("更新下载失败，请稍后重试")
	}
	f, err := os.OpenFile(candidate, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0700)
	if err != nil {
		return errors.New("无法保存更新文件")
	}
	n, copyErr := io.Copy(f, io.LimitReader(response.Body, value.Size+1))
	syncErr := f.Sync()
	closeErr := f.Close()
	if copyErr != nil || syncErr != nil || closeErr != nil || n != value.Size {
		return errors.New("更新下载不完整，请重试")
	}
	if err = verifyPackage(candidate, value); err != nil {
		return err
	}
	if ctx.Err() != nil || (remote && !e.AutoUpdate()) || e.credentials().Token == "" {
		return errors.New("更新已取消，保留当前版本")
	}
	if err = startUpdateHelper(ctx, work, executable, envelope, ClientVersion()); err != nil {
		return fmt.Errorf("无法启动更新：%s", err)
	}
	keep = true
	e.updateMu.Lock()
	if ctx.Err() != nil || (remote && !e.AutoUpdate()) {
		e.updateMu.Unlock()
		return errors.New("更新已取消，保留当前版本")
	}
	raw, readErr := os.ReadFile(filepath.Join(work, "ready"))
	if readErr == nil {
		readErr = os.WriteFile(filepath.Join(work, "commit"), raw, 0600)
	}
	e.updateMu.Unlock()
	if readErr != nil {
		return errors.New("无法确认更新，保留当前版本")
	}
	e.publishUpdate(UpdateInfo{State: "restarting", Message: "正在更新并重新启动…", Version: value.Version})
	if ui, ok := e.UI.(updateUI); ok {
		ui.ExitForUpdate()
		return nil
	}
	return errors.New("此客户端没有更新界面")
}

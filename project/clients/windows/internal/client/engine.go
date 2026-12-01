package client

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
)

var uuidPattern = regexp.MustCompile(`^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$`)
var actions = map[string]bool{"permissions.browse": nativeDesktopPermissions, "disk.diagnose": ubuntuDesktop, "system.info": true, "fs.list": true, "fs.read": true, "fs.write": true, "shell.exec": true, "browser.open": true, "browser.snapshot": true, "browser.click": true, "browser.type": true, "desktop.session.start": true, "desktop.session.end": true, "desktop.screenshot": true, "desktop.move": true, "desktop.drag": true, "desktop.click": true, "desktop.type": true, "desktop.key": true, "files.upload": true, "files.download": true}

type Engine struct {
	dialer                websocket.Dialer
	permissions           atomic.Pointer[devicePermissions]
	protocolTestOnly      bool
	protocolTestNetwork   bool
	runCtx                context.Context
	resumable             bool
	Store                 *Store
	UI                    UI
	Platform              Platform
	BaseURL               string
	HTTP                  *http.Client
	enabled               atomic.Bool
	fullControl           atomic.Bool
	restoredLocalControl  atomic.Bool
	unattended            atomic.Bool
	mu                    sync.Mutex
	creds                 Credentials
	connection            *websocket.Conn
	ready                 bool
	writer                sync.Mutex
	active                string
	cancel                context.CancelFunc
	sessionCancel         context.CancelFunc
	browser               *Browser
	updating              bool
	updateCancel          context.CancelFunc
	updateRemote          bool
	updateMu              sync.Mutex
	updateInfo            UpdateInfo
	startupUpdateError    string
	autoUpdate            atomic.Bool
	networkEnabled        atomic.Bool
	networkPolicyChanging atomic.Bool
	networkMu             sync.Mutex
	networkStreams        map[string]*networkStream
	routeMu               sync.Mutex
	routeMode             string
	routeEndpoint         string
	routeSwitching        bool
	routeFailed           string
	routeFailedAt         time.Time
	routeEpoch            uint64
	routePrepared         uint64
}

func NewEngine(store *Store, ui UI, p Platform) *Engine {
	e := &Engine{Store: store, UI: ui, Platform: p, BaseURL: Endpoint, HTTP: &http.Client{Timeout: 30 * time.Second}}
	e.HTTP.CheckRedirect = func(_ *http.Request, _ []*http.Request) error { return errors.New("不允许跨地址重定向") }
	e.creds, _ = store.Credentials()
	e.networkEnabled.Store(e.creds.Token != "" && !ubuntuDesktop)
	e.loadRoute()
	settings, _ := store.UpdateSettings()
	e.autoUpdate.Store(settings.AutoUpdate)
	e.updateInfo = UpdateInfo{State: "idle", Message: "绑定后自动检查更新"}
	e.browser = &Browser{Root: store.root}
	e.dialer = websocket.Dialer{Proxy: http.ProxyFromEnvironment, HandshakeTimeout: 15 * time.Second}
	return e
}
func (e *Engine) Enabled() bool { return e.enabled.Load() }
func (e *Engine) SetEnabled(value bool) {
	e.enabled.Store(value)
	if !value {
		stopDesktopPointerSession()
		e.fullControl.Store(false)
		e.unattended.Store(false)
		e.mu.Lock()
		if e.cancel != nil {
			e.cancel()
		}
		e.mu.Unlock()
		e.stopControlActivity()
	}
	go func() {
		_ = e.sendHeartbeat()
	}()
}
func (e *Engine) running() []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.active != "" {
		return []string{e.active}
	}
	return []string{}
}
func (e *Engine) credentials() Credentials { e.mu.Lock(); defer e.mu.Unlock(); return e.creds }
func (e *Engine) Pair(ctx context.Context, code string) error {
	if strings.TrimSpace(code) == "" {
		return errors.New("请填写 Web 上生成的绑定码")
	}
	if e.credentials().Token != "" {
		return errors.New("请先解除现有绑定")
	}
	if err := e.Store.PreparePairing(); err != nil {
		return fmt.Errorf("无法初始化设备任务记录：%w", err)
	}
	if err := e.selectRoute(ctx); err != nil {
		return err
	}
	name, _ := os.Hostname()
	body, _ := json.Marshal(map[string]any{"code": strings.NewReplacer(" ", "", "-", "").Replace(strings.TrimSpace(code)), "name": name, "platform": devicePlatform(), "clientVersion": e.wireVersion()})
	request, err := http.NewRequestWithContext(ctx, "POST", e.endpoint()+"/device/pair", strings.NewReader(string(body)))
	if err != nil {
		return err
	}
	request.Header.Set("Content-Type", "application/json")
	response, err := e.HTTP.Do(request)
	if err != nil {
		return errors.New("无法连接服务端，请检查网络和系统时间")
	}
	defer response.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(response.Body, 16385))
	if err != nil || len(raw) > 16384 {
		return errors.New("服务端响应异常")
	}
	if response.StatusCode != 200 {
		return errors.New("绑定失败，绑定码可能已过期或已使用，请在 Web 重新生成")
	}
	var value struct {
		DeviceID string `json:"deviceId"`
		Token    string `json:"token"`
		Owner    struct {
			DisplayName string `json:"displayName"`
		} `json:"owner"`
		Endpoint string `json:"endpoint"`
	}
	if json.Unmarshal(raw, &value) != nil || !uuidPattern.MatchString(value.DeviceID) || len(value.Token) < 32 || len(value.Token) > 512 {
		return errors.New("绑定响应缺少有效设备凭据")
	}
	if value.Endpoint != "" && !e.acceptsEndpoint(strings.TrimRight(value.Endpoint, "/")) {
		return errors.New("服务端返回了不同的设备入口，拒绝保存")
	}
	if err = e.Store.ResetJournal(); err != nil {
		return fmt.Errorf("无法初始化设备任务记录：%w", err)
	}
	creds := Credentials{DeviceID: value.DeviceID, Token: value.Token, Owner: value.Owner.DisplayName}
	if err = e.Store.SaveCredentials(creds); err != nil {
		return fmt.Errorf("无法安全保存绑定凭据：%w", err)
	}
	e.mu.Lock()
	e.creds = creds
	e.mu.Unlock()
	e.SetNetworkEnabled(!ubuntuDesktop)
	_ = e.SetAutoUpdate(false)
	e.UI.Binding(creds.Owner)
	e.UI.Status("绑定成功，正在连接；允许操作默认关闭")
	if !ubuntuDesktop {
		go e.CheckUpdates(ctx)
	}
	return nil
}
func (e *Engine) Unbind() {
	e.SetNetworkEnabled(false)
	_ = e.SetAutoUpdate(false)
	e.mu.Lock()
	if e.updateCancel != nil {
		e.updateCancel()
	}
	e.mu.Unlock()
	e.SetEnabled(false)
	e.browser.Close()
	creds := e.credentials()
	confirmed := false
	if creds.Token != "" {
		ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
		request, _ := http.NewRequestWithContext(ctx, "DELETE", e.endpoint()+"/device/self", nil)
		request.Header.Set("Authorization", "Bearer "+creds.Token)
		response, err := e.HTTP.Do(request)
		if err == nil {
			confirmed = response.StatusCode == 200 || response.StatusCode == 401
			response.Body.Close()
		}
		cancel()
	}
	e.mu.Lock()
	if e.sessionCancel != nil {
		e.sessionCancel()
	}
	if e.connection != nil {
		e.connection.Close()
	}
	e.creds = Credentials{}
	e.mu.Unlock()
	e.SetEnabled(false)
	if err := e.Store.ClearCredentials(); err != nil {
		e.UI.Status("无法清除本机凭据，请在 Web 撤销设备")
		return
	}
	_ = e.Store.ResetJournal()
	e.UI.Binding("")
	if confirmed {
		e.UI.Status("已解除绑定并撤销设备授权")
	} else {
		e.UI.Status("已删除本机绑定；服务端撤销未确认，请在 Web 撤销设备")
	}
}

type heartbeatRequest struct{}

func (e *Engine) sendHeartbeat() error { return e.send(heartbeatRequest{}) }

func (e *Engine) send(message any) error {
	e.writer.Lock()
	defer e.writer.Unlock()
	e.mu.Lock()
	connection := e.connection
	_, heartbeat := message.(heartbeatRequest)
	if heartbeat && !e.ready {
		e.mu.Unlock()
		return nil
	}
	e.mu.Unlock()
	if connection == nil {
		return errors.New("连接不可用")
	}
	// Snapshot under writer serialization: a delayed heartbeat must not ACK an
	// older revision after the newer one, or leak old connection state on reconnect.
	if heartbeat {
		message = e.heartbeat()
	}
	connection.SetWriteDeadline(time.Now().Add(10 * time.Second))
	return connection.WriteJSON(message)
}
func (e *Engine) Run(ctx context.Context) {
	e.mu.Lock()
	e.runCtx = ctx
	e.mu.Unlock()
	updatesStarted := false
	backoff := time.Second
	for ctx.Err() == nil {
		creds := e.credentials()
		if creds.Token == "" {
			select {
			case <-ctx.Done():
				return
			case <-time.After(time.Second):
				continue
			}
		}
		e.UI.Binding(creds.Owner)
		e.UI.Status("正在连接")
		err := e.selectRoute(ctx)
		selected := e.endpoint()
		e.mu.Lock()
		generation := e.routeEpoch
		e.mu.Unlock()
		if err == nil {
			if !ubuntuDesktop && !updatesStarted {
				go e.watchUpdates(ctx)
				updatesStarted = true
			}
			err = e.session(ctx, creds)
		}
		if err != nil {
			e.mu.Lock()
			if !e.routeSwitching && e.routeEpoch == generation {
				e.routeFailed, e.routeFailedAt = selected, time.Now()
			}
			e.mu.Unlock()
		}
		if ctx.Err() != nil {
			return
		}
		if e.credentials().Token == "" {
			backoff = time.Second
			continue
		}
		if err != nil {
			e.UI.Status("连接中断，正在自动重连；不会重放操作")
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(backoff):
		}
		if backoff < 30*time.Second {
			backoff *= 2
		}
		if backoff > 30*time.Second {
			backoff = 30 * time.Second
		}
	}
}
func (e *Engine) session(parent context.Context, creds Credentials) error {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	url := strings.Replace(e.endpoint(), "https://", "wss://", 1) + "/device/connect"
	dialer := e.dialer
	header := http.Header{}
	header.Set("Authorization", "Bearer "+creds.Token)
	connection, response, err := dialer.DialContext(ctx, url, header)
	if err != nil {
		if response != nil && response.Body != nil {
			response.Body.Close()
		}
		if response != nil && (response.StatusCode == 401 || response.StatusCode == 403) {
			_ = e.SetAutoUpdate(false)
			e.SetNetworkEnabled(false)
			e.SetEnabled(false)
			e.mu.Lock()
			e.creds = Credentials{}
			e.mu.Unlock()
			e.SetEnabled(false)
			_ = e.Store.ClearCredentials()
			e.UI.Binding("")
			e.UI.Status("设备授权已失效，请重新绑定")
		}
		return err
	}
	if ubuntuDesktop {
		connection.SetReadLimit(2 << 20)
	} else {
		connection.SetReadLimit(65536)
	}
	e.mu.Lock()
	if e.BaseURL == Endpoint && e.routePrepared != e.routeEpoch {
		e.mu.Unlock()
		connection.Close()
		return errors.New("线路设置已变化，正在重新连接")
	}
	e.permissions.Store(nil)
	e.connection = connection
	e.sessionCancel = cancel
	e.mu.Unlock()
	defer func() {
		cancel()
		e.mu.Lock()
		if e.connection == connection {
			e.permissions.Store(nil)
			e.ready = false
		}
		e.mu.Unlock()
		stopDesktopPointerSession()
		e.stopControlActivity()
		e.closeNetworkStreams()
		connection.Close()
		e.mu.Lock()
		if e.connection == connection {
			e.connection = nil
			e.ready = false
			e.sessionCancel = nil
		}
		if e.cancel != nil && !e.resumable {
			e.cancel()
		}
		e.mu.Unlock()
	}()
	hostname, _ := os.Hostname()
	hello := e.heartbeat()
	hello["type"], hello["protocol"], hello["name"] = "hello", 1, hostname
	hello["platform"], hello["clientVersion"] = devicePlatform(), e.wireVersion()
	if err = e.send(hello); err != nil {
		return err
	}
	connection.SetReadDeadline(time.Now().Add(20 * time.Second))
	var welcome struct {
		Type           string   `json:"type"`
		DeviceID       string   `json:"deviceId"`
		UnknownTaskIDs []string `json:"unknownTaskIds"`
	}
	if err = connection.ReadJSON(&welcome); err != nil {
		return err
	}
	if welcome.Type != "welcome" || welcome.DeviceID != creds.DeviceID || len(welcome.UnknownTaskIDs) > 64 {
		return errors.New("协议握手失败")
	}
	e.mu.Lock()
	e.ready = true
	e.routeSwitching = false
	e.mu.Unlock()
	e.publishRoute("已连接")
	e.UI.Status("已连接")
	reconciled := map[string]bool{}
	for _, id := range welcome.UnknownTaskIDs {
		event, err := e.Store.Reconcile(id)
		if err != nil {
			return err
		}
		if err = e.send(event); err != nil {
			return err
		}
		reconciled[id] = true
	}
	for _, event := range e.Store.Events() {
		if reconciled[event.TaskID] {
			continue
		}
		if err = e.send(event); err != nil {
			return err
		}
	}
	go func() {
		ticker := time.NewTicker(20 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if e.sendHeartbeat() != nil {
					cancel()
					connection.Close()
					return
				}
			}
		}
	}()
	go func() { <-ctx.Done(); connection.Close() }()
	for {
		connection.SetReadDeadline(time.Now().Add(65 * time.Second))
		var raw json.RawMessage
		if err = connection.ReadJSON(&raw); err != nil {
			return err
		}
		var kind struct {
			Type   string `json:"type"`
			TaskID string `json:"taskId"`
			State  string `json:"state"`
		}
		if json.Unmarshal(raw, &kind) != nil {
			return errors.New("消息格式错误")
		}
		switch kind.Type {
		case "proxy.open", "proxy.data", "proxy.ack", "proxy.eof", "proxy.close":
			if err = e.handleNetwork(ctx, raw); err != nil {
				return err
			}
		case "client_update":
			if ubuntuDesktop {
				continue
			}
			var request UpdateRequest
			if json.Unmarshal(raw, &request) != nil {
				return errors.New("更新指令无效")
			}
			go e.RemoteUpdate(ctx, request)
		case "permissions":
			if err = e.installPermissions(raw); err != nil {
				return err
			}
			if err = e.sendHeartbeat(); err != nil {
				return err
			}
		case "heartbeat_ack":
			continue
		case "task_ack":
			if err = e.Store.Acknowledge(kind.TaskID, kind.State); err != nil {
				return err
			}
			continue
		case "command":
			var command Command
			if json.Unmarshal(raw, &command) != nil {
				return errors.New("任务格式错误")
			}
			e.dispatch(ctx, command)
		case "cancel":
			e.mu.Lock()
			if kind.TaskID == e.active && e.cancel != nil {
				e.cancel()
			}
			e.mu.Unlock()
		case "revoked":
			e.SetEnabled(false)
			e.Unbind()
			return errors.New("设备已撤销")
		default:
			return errors.New("不支持的控制消息")
		}
	}
}
func (e *Engine) dispatch(session context.Context, c Command) {
	if !uuidPattern.MatchString(c.TaskID) || !actions[c.Action] || len(c.Params) > 16384 || (e.protocolTestOnly && c.Action != "system.info") {
		_ = e.send(Event{Type: "task", TaskID: c.TaskID, State: "denied", Error: "任务动作、编号或参数无效"})
		return
	}
	entry, isNew, err := e.Store.Begin(c)
	if err != nil {
		_ = e.send(Event{Type: "task", TaskID: c.TaskID, State: "denied", Error: "本机无法安全记录任务，拒绝执行"})
		return
	}
	if !isNew {
		if entry.Acked {
			return
		}
		_ = e.send(entry.Event)
		return
	}
	expire, err := time.Parse(time.RFC3339Nano, c.ExpiresAt)
	resumable := c.Action == "files.upload" || c.Action == "files.download"
	maxLifetime := 30 * time.Minute
	if resumable {
		maxLifetime = 24*time.Hour + 5*time.Minute
	}
	now := time.Now()
	if err != nil || !expire.After(now) || expire.After(now.Add(maxLifetime)) {
		e.finish(c, "denied", nil, "任务有效期无效或已过期")
		return
	}
	e.mu.Lock()
	if e.active != "" || e.updating || e.routeSwitching || !e.Enabled() {
		e.mu.Unlock()
		e.finish(c, "denied", nil, "电脑未允许操作或正在执行其他任务")
		return
	}
	base := session
	if resumable && !nativeDesktopPermissions && e.runCtx != nil {
		base = e.runCtx
	}
	ctx, cancel := context.WithDeadline(base, expire)
	e.active = c.TaskID
	e.resumable = resumable && !nativeDesktopPermissions
	e.cancel = cancel
	p := e.permissions.Load()
	unattended, fullControl := e.Unattended(), e.FullControl()
	e.mu.Unlock()
	go func() {
		defer func() {
			cancel()
			e.mu.Lock()
			if e.active == c.TaskID {
				e.active = ""
				e.resumable = false
				e.cancel = nil
			}
			e.mu.Unlock()
		}()
		bounded := nativeDesktopPermissions && boundedPermissions(p, unattended)
		if nativeDesktopPermissions {
			if err := permissionAdmission(p, c, unattended); err != nil {
				e.finish(c, "denied", nil, err.Error())
				return
			}
		}
		if ubuntuDesktop {
			if err := ubuntuScope(c); err != nil {
				e.finish(c, "denied", nil, err.Error())
				return
			}
		}
		if err := Validate(c); err != nil {
			e.finish(c, "denied", nil, err.Error())
			return
		}
		reason := e.approvalReason(ctx, c, fullControl)
		var tabOp func(context.Context) (any, error)
		if ubuntuDesktop && strings.HasPrefix(c.Action, "browser.") {
			tab, ok := e.Platform.(interface {
				TabCommand(Command) (string, func(context.Context) (any, error), error)
			})
			if !ok {
				e.finish(c, "denied", nil, "网页控制不可用")
				return
			}
			origin, op, err := tab.TabCommand(c)
			if err != nil {
				e.finish(c, "denied", nil, err.Error())
				return
			}
			tabOp = op
			if reason != "" {
				reason += "：" + origin
			}
		}
		if reason != "" && !e.approveReason(ctx, c, reason) {
			return
		}
		if reason == "" && ((unattended && !e.Unattended()) || (fullControl && !e.FullControl())) && Sensitive(c) {
			e.finish(c, "cancelled", nil, "免确认模式已关闭，请重新发起操作")
			return
		}
		if ctx.Err() != nil || !e.Enabled() {
			e.finish(c, "cancelled", nil, "操作已取消")
			return
		}
		if !e.report(Event{Type: "task", TaskID: c.TaskID, State: "running"}) {
			e.finish(c, "interrupted", nil, "无法安全记录执行状态")
			return
		}
		var result any
		var runErr error
		if bounded && c.Action == "fs.write" {
			var args struct{ Path, Content string }
			_ = json.Unmarshal(c.Params, &args)
			result, runErr = permissionCreate(ctx, p, args.Path, args.Content, false)
		} else if bounded && permissionFileAction(c.Action) {
			result, runErr = executePermissionFile(ctx, p, c)
		} else if tabOp != nil {
			result, runErr = tabOp(ctx)
		} else {
			result, runErr = e.execute(ctx, c)
		}
		if runErr != nil {
			state := "failed"
			if ctx.Err() != nil {
				state = "interrupted"
			}
			e.finish(c, state, nil, runErr.Error())
			return
		}
		encoded, err := json.Marshal(result)
		if err != nil || len(encoded) > MaxResultBytes {
			e.finish(c, "failed", nil, "结果超过上限，请改用文件传输")
			return
		}
		e.finish(c, "succeeded", result, "")
	}()
}
func (e *Engine) approve(ctx context.Context, c Command) bool {
	return e.approveReason(ctx, c, "此操作需要本机授权")
}
func approvalDeadline(c Command, now time.Time) (time.Time, error) {
	deadline := now.Add(time.Minute)
	if c.ApprovalExpiresAt != "" {
		value, err := time.Parse(time.RFC3339Nano, c.ApprovalExpiresAt)
		if err != nil {
			return time.Time{}, errors.New("授权截止时间无效")
		}
		if value.Before(deadline) {
			deadline = value
		}
	}
	return deadline, nil
}
func (e *Engine) approveReason(ctx context.Context, c Command, reason string) bool {
	deadline, err := approvalDeadline(c, time.Now())
	if err != nil || !deadline.After(time.Now()) {
		e.finish(c, "cancelled", nil, "从请求发起起 1 分钟内未获授权，已取消")
		return false
	}
	if !e.report(Event{Type: "task", TaskID: c.TaskID, State: "awaiting_approval"}) {
		return false
	}
	preview, _ := json.MarshalIndent(map[string]any{"操作": c.Action, "参数": json.RawMessage(c.Params), "授权原因": reason, "截止时间": deadline.Local().Format("15:04:05")}, "", "  ")
	if len(preview) > 8192 {
		e.finish(c, "denied", nil, "操作内容太长，无法完整展示授权，请拆分")
		return false
	}
	approvalCtx, cancel := context.WithDeadline(ctx, deadline)
	approved := e.UI.Confirm(approvalCtx, string(preview))
	approvalErr := approvalCtx.Err()
	cancel()
	if !approved || approvalErr != nil || !time.Now().Before(deadline) {
		state := "denied"
		if approvalErr != nil {
			state = "cancelled"
		}
		message := "用户未授权本次操作"
		if errors.Is(approvalErr, context.DeadlineExceeded) {
			message = "从请求发起起 1 分钟内未获授权，已取消"
		}
		e.finish(c, state, nil, message)
		return false
	}
	return true
}
func (e *Engine) report(event Event) bool {
	if err := e.Store.Update(event); err != nil {
		e.UI.Status("本地任务记录写入失败，已禁止后续操作")
		e.enabled.Store(false)
		e.fullControl.Store(false)
		e.unattended.Store(false)
		return false
	}
	_ = e.send(event)
	return true
}
func (e *Engine) finish(c Command, state string, result any, message string) {
	if len(message) > 2048 {
		message = message[:2048]
	}
	e.report(Event{Type: "task", TaskID: c.TaskID, State: state, Result: result, Error: message})
}
func (e *Engine) execute(ctx context.Context, c Command) (any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if p, ok := e.Platform.(controlActivityPlatform); ok && showsControlActivity(c.Action) {
		defer p.BeginControlActivity(ctx)()
	}
	var p map[string]json.RawMessage
	_ = json.Unmarshal(c.Params, &p)
	str := func(key string) string { var value string; _ = json.Unmarshal(p[key], &value); return value }
	switch c.Action {
	case "permissions.browse":
		return browsePermissionDirectories(str("path"))
	case "disk.diagnose":
		if p, ok := e.Platform.(diskDiagnosticsPlatform); ok && ubuntuDesktop {
			return p.DiskDiagnostics(ctx)
		}
		return nil, errors.New("客户端不支持磁盘诊断")
	case "system.info":
		return e.Platform.Info(ctx)
	case "fs.list":
		return listFiles(ctx, str("path"))
	case "fs.read":
		limit := 16384
		_ = json.Unmarshal(p["maxBytes"], &limit)
		return readFile(ctx, str("path"), limit)
	case "fs.write":
		return writeFile(ctx, str("path"), str("content"))
	case "shell.exec":
		timeout := 120
		_ = json.Unmarshal(p["timeoutSeconds"], &timeout)
		child, cancel := context.WithTimeout(ctx, time.Duration(timeout)*time.Second)
		defer cancel()
		return e.Platform.Shell(child, str("command"), str("cwd"))
	case "browser.open", "browser.snapshot", "browser.click", "browser.type":
		return e.browser.Execute(ctx, c.Action, c.Params)
	case "desktop.screenshot":
		data, err := e.Platform.Screenshot(ctx)
		if err != nil {
			return nil, err
		}
		return e.uploadBytes(ctx, "screenshot.png", data, "")
	case "desktop.session.start", "desktop.session.end", "desktop.move", "desktop.click", "desktop.drag", "desktop.type", "desktop.key":
		return e.Platform.Desktop(ctx, c.Action, c.Params)
	case "files.upload":
		return e.uploadFile(ctx, str("path"), str("transferId"))
	case "files.download":
		return e.downloadFile(ctx, str("path"), str("transferId"))
	}
	return nil, fmt.Errorf("不支持的操作")
}

// RestrictProtocolTest is for the separate Linux-only verifier, never the Windows UI.
func (e *Engine) RestrictProtocolTest() { e.protocolTestOnly = true }

// EnableProtocolTestNetwork allows the separate verifier to exercise real public
// network streams while all computer actions remain mocked or denied.
func (e *Engine) EnableProtocolTestNetwork() { e.protocolTestNetwork = true }

func (e *Engine) Close() {
	e.SetNetworkEnabled(false)
	e.SetEnabled(false)
	e.browser.Close()
	e.mu.Lock()
	if e.sessionCancel != nil {
		e.sessionCancel()
	}
	if e.connection != nil {
		e.connection.Close()
	}
	e.mu.Unlock()
}

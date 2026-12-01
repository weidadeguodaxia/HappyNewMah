package client

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"unicode"
)

func (e *Engine) FullControl() bool { return e.fullControl.Load() && e.Enabled() }

// Only the local UI calls this method. It is deliberately not a remote command
// and never writes a startup preference.
func (e *Engine) SetFullControl(value bool) {
	if !e.Enabled() {
		value = false
	}
	e.fullControl.Store(value)
	if !value {
		e.mu.Lock()
		if e.cancel != nil {
			e.cancel()
		}
		e.mu.Unlock()
	}
	go func() { _ = e.sendHeartbeat() }()
}

// Unattended is selected locally. Only the installed Windows/Ubuntu UI can restore it.
func (e *Engine) Unattended() bool { return e.unattended.Load() && e.Enabled() }

func (e *Engine) SetUnattended(value bool) {
	if !e.Enabled() {
		value = false
	}
	e.mu.Lock()
	changed := e.unattended.Swap(value) != value
	if changed || !value {
		if e.cancel != nil {
			e.cancel()
		}
	}
	e.mu.Unlock()
	if value {
		e.closeNetworkStreams()
	}
	go func() { _ = e.sendHeartbeat() }()
}

type diskDiagnosticsPlatform interface {
	DiskDiagnostics(context.Context) (any, error)
}

func (e *Engine) controlStatus() map[string]any {
	v := map[string]any{"protocol": 1, "fullControl": e.FullControl(), "unattended": e.Unattended(), "approvalSeconds": 60}
	if nativeDesktopPermissions {
		rev := 0
		if p := e.permissions.Load(); p != nil {
			rev = p.Revision
		}
		v["permissionsRevision"] = rev
	}
	if p, ok := e.Platform.(interface{ DesktopAuthorized() bool }); ok && ubuntuDesktop {
		v["desktopAuthorized"] = e.Enabled() && p.DesktopAuthorized()
	}
	if p, ok := e.Platform.(interface{ BrowserAuthorized() bool }); ok && ubuntuDesktop {
		v["browserAuthorized"] = e.Enabled() && p.BrowserAuthorized()
	}
	if _, ok := e.Platform.(diskDiagnosticsPlatform); ok && ubuntuDesktop {
		v["diskDiagnostics"] = true
	}
	return v
}

var dangerousWords = regexp.MustCompile(`(?i)(删除|移除|清空|销毁|格式化|卸载|禁用.*防|关闭.*防|恢复出厂|永久|凭据|密码|密钥|转账|付款|支付|确认购买|delete|remove|erase|purge|destroy|format|uninstall|disable.?defen|credential|password|private.?key|checkout|pay.?now|transfer.?fund)`)

func dangerousLabel(value string) bool { return dangerousWords.MatchString(value) }
func protectedPath(path string) bool {
	p := strings.ToLower(strings.ReplaceAll(path, `\`, "/"))
	for _, part := range strings.Split(p, "/") {
		if part != "" && (strings.TrimRight(part, " .") != part || strings.Contains(part, "~")) {
			return true // Ambiguous Win32 names/short aliases cannot be safely classified.
		}
	}
	if sensitivePath(path) {
		return true
	}
	if runtime.GOOS == "darwin" {
		if strings.Contains(p+"/", "/library/") || strings.Contains(p+"/", "/applications/") {
			return true
		}
		switch filepath.Base(p) {
		case ".zshrc", ".zprofile", ".zshenv", ".bashrc", ".bash_profile", ".profile":
			return true
		}
		for _, base := range []string{"/system", "/library", "/applications", "/usr", "/bin", "/sbin", "/etc", "/private", "/dev", "/volumes"} {
			if p == base || strings.HasPrefix(p, base+"/") {
				return true
			}
		}
	}
	for _, part := range []string{"/windows/", "/program files/", "/program files (x86)/", "/programdata/", "/start menu/", "/startup/"} {
		if strings.Contains(p+"/", part) {
			return true
		}
	}
	return false
}
func executablePath(path string) bool {
	if runtime.GOOS == "darwin" {
		if info, err := os.Stat(path); err == nil && info.Mode().Perm()&0111 != 0 {
			return true
		}
	}
	switch strings.ToLower(filepath.Ext(strings.TrimRight(path, " ."))) {
	case ".exe", ".dll", ".com", ".scr", ".msi", ".ps1", ".psm1", ".bat", ".cmd", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".hta", ".reg", ".lnk", ".url", ".py", ".sh", ".app", ".pkg", ".dmg", ".command", ".scpt", ".applescript", ".dylib", ".workflow":
		return true
	}
	return false
}

func (e *Engine) approvalReason(ctx context.Context, c Command, full bool) string {
	if nativeDesktopPermissions && c.Action == "permissions.browse" {
		return ""
	} // owner management only
	if ubuntuDesktop && c.Action != "system.info" {
		if c.Action == "disk.diagnose" {
			if e.Unattended() && e.permissions.Load() != nil {
				return ""
			}
			return "只读诊断：发送块设备、分区、文件系统、挂载状态和近期磁盘错误分类。不会读取文件内容、挂载、修复或格式化。"
		}
		if strings.HasPrefix(c.Action, "browser.") {
			if c.Action != "browser.snapshot" || (!full && !e.Unattended()) {
				return "请确认操作已授权的浏览器标签页"
			}
			return ""
		}
		if !full && !e.Unattended() {
			return "标准控制：请确认本次操作"
		}
		// A Wayland portal has no trusted focused-widget classification. Opaque input
		// gets an explicit local approval rather than silently typing into a terminal.
		if c.Action == "desktop.click" || c.Action == "desktop.type" {
			return "无法核验目标控件，请在本机确认桌面输入"
		}
		if full && (c.Action == "fs.write" || c.Action == "files.download") {
			var arg struct{ Path string }
			_ = json.Unmarshal(c.Params, &arg)
			if strings.HasSuffix(strings.ToLower(arg.Path), ".desktop") || executablePath(arg.Path) {
				return "写入可执行内容需要本机确认"
			}
		}

	}
	if e.restoredLocalControl.Load() {
		// A saved mode is not blanket permission to run commands, change files or
		// target an unknown app. New actions require approval by default.
		switch c.Action {
		case "system.info", "desktop.screenshot", "desktop.session.start", "desktop.session.end", "desktop.move", "browser.snapshot":
			return ""
		case "fs.list", "fs.read":
			full = true // Apply the protected-path checks below, never the unattended bypass.
		default:
			return "自动恢复的控制模式：请在本机确认本次操作"
		}
	} else if e.Unattended() {
		return ""
	}
	if !full {
		if Sensitive(c) {
			return "普通模式：此操作需要本机授权"
		}
		return ""
	}
	var p struct {
		Path    string   `json:"path"`
		Content string   `json:"content"`
		Command string   `json:"command"`
		Cwd     string   `json:"cwd"`
		URL     string   `json:"url"`
		Text    string   `json:"text"`
		Keys    []string `json:"keys"`
	}
	if json.Unmarshal(c.Params, &p) != nil {
		return "无法核验操作参数"
	}
	switch c.Action {
	case "system.info", "browser.snapshot", "desktop.screenshot", "desktop.session.start", "desktop.session.end":
		return ""
	case "fs.list", "fs.read", "files.upload":
		if protectedPath(p.Path) {
			return "读取或传出凭据、系统或受保护位置需要授权"
		}
		return ""
	case "fs.write", "files.download":
		if protectedPath(p.Path) || executablePath(p.Path) {
			return "修改系统、凭据、脚本或可执行文件需要授权"
		}
		if c.Action == "fs.write" && p.Content == "" {
			if info, err := os.Stat(p.Path); err == nil && info.Size() > 0 {
				return "清空已有文件需要授权"
			}
		}
		return ""
	case "shell.exec":
		if runtime.GOOS == "darwin" {
			return "macOS Shell 命令需要本机逐次授权"
		}
		if p.Cwd != "" && protectedPath(p.Cwd) {
			return "在受保护目录执行命令需要授权"
		}
		if !ordinaryShell(p.Command, p.Cwd) {
			return "命令可能删除数据、改变安全设置或执行任意脚本，需要核对后授权"
		}
		return ""
	case "browser.open":
		if dangerousLabel(p.URL) {
			return "网址可能直接执行删除或危险操作，需要授权"
		}
		return ""
	case "browser.click", "browser.type":
		reason, err := e.browser.ControlRisk(ctx, c.Action, c.Params)
		if err != nil {
			return "无法核验网页控件，需授权本次操作"
		}
		return reason
	case "desktop.move":
		return ""
	case "desktop.drag":
		return "拖动可能移动文件或触发界面操作，需要授权"
	case "desktop.key":
		ctrl, d := false, false
		for _, key := range p.Keys {
			ctrl = ctrl || strings.EqualFold(key, "CTRL")
			d = d || strings.EqualFold(key, "D")
			if strings.EqualFold(key, "DELETE") || strings.EqualFold(key, "DEL") {
				return "删除键操作需要授权"
			}
		}
		if ctrl && d {
			return "可能删除项目的快捷键需要授权"
		}
		fallthrough
	case "desktop.click", "desktop.type":
		if c.Action == "desktop.type" && strings.ContainsAny(p.Text, "\r\n") {
			return "多行桌面输入可能提交命令，需要授权"
		}
		if inspector, ok := e.Platform.(interface {
			ControlRisk(context.Context, Command) (string, error)
		}); ok {
			reason, err := inspector.ControlRisk(ctx, c)
			if err == nil {
				return reason
			}
		}
		return "无法核验当前桌面控件，需授权本次操作"
	default:
		return "未识别的操作需要授权"
	}
}

// Parse a deliberately small *literal* PowerShell subset, never guess whether
// arbitrary code is harmless. Unknown programs/scripts still require consent.
func ordinaryShell(command, cwd string) bool {
	if strings.ContainsAny(command, "`$;\r\n{}()&><@#*?\x00") {
		return false
	}
	var tokens []string
	for i := 0; i < len(command); {
		if command[i] == ' ' || command[i] == '\t' {
			i++
			continue
		}
		if command[i] == '|' {
			tokens = append(tokens, "|")
			i++
			continue
		}
		start := i
		if command[i] == '\'' || command[i] == '"' {
			quote := command[i]
			i++
			start = i
			var token strings.Builder
			closed := false
			for i < len(command) {
				if command[i] == quote {
					if quote == '\'' && i+1 < len(command) && command[i+1] == '\'' {
						token.WriteString(command[start:i])
						token.WriteByte('\'')
						i += 2
						start = i
						continue
					}
					token.WriteString(command[start:i])
					i++
					closed = true
					break
				}
				i++
			}
			if !closed || i < len(command) && command[i] != ' ' && command[i] != '\t' && command[i] != '|' {
				return false
			}
			tokens = append(tokens, token.String())
			continue
		}
		for i < len(command) && command[i] != ' ' && command[i] != '\t' && command[i] != '|' {
			r := rune(command[i])
			if !(r < 128 && (unicode.IsLetter(r) || unicode.IsDigit(r) || strings.ContainsRune(`-_./:\*?`, r))) {
				return false
			}
			i++
		}
		if i == start {
			return false
		}
		tokens = append(tokens, command[start:i])
	}
	allowed := map[string]bool{"get-date": true, "get-location": true, "get-childitem": true, "get-item": true, "get-content": true, "test-path": true, "get-process": true, "get-service": true, "get-computerinfo": true, "get-ciminstance": false, "whoami": true, "hostname": true, "ipconfig": false, "write-output": true, "select-object": true, "sort-object": true, "format-table": true, "format-list": true, "out-string": true, "measure-object": true}
	expecting := true
	for _, token := range tokens {
		if token == "|" {
			if expecting {
				return false
			}
			expecting = true
			continue
		}
		if expecting {
			if !allowed[strings.ToLower(token)] {
				return false
			}
			expecting = false
			continue
		}
		if strings.Contains(token, ":") || strings.ContainsAny(token, `\/`) || strings.HasPrefix(token, ".") {
			path := token
			if !filepath.IsAbs(path) {
				if cwd == "" {
					return false
				}
				path = filepath.Join(cwd, path)
			}
			if localPath(path) != nil || protectedPath(path) {
				return false
			}
		}
		if dangerousLabel(token) {
			return false
		}
		if sensitivePath(token) {
			return false
		}
	}
	return len(tokens) > 0 && !expecting
}

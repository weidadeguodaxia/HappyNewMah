package client

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"unicode/utf8"
)

func localPath(path string) error {
	if path == "" || len(path) > 1024 || strings.ContainsAny(path, "\x00\r\n") {
		return errors.New("文件路径无效")
	}
	if strings.HasPrefix(path, `\\`) || strings.HasPrefix(path, "//") {
		return errors.New("不允许网络路径或 Windows 设备路径")
	}
	if !filepath.IsAbs(path) {
		return errors.New("请使用本机绝对路径")
	}
	if runtime.GOOS == "windows" {
		for _, segment := range strings.Split(strings.ReplaceAll(path, `\`, "/"), "/") {
			base := strings.ToUpper(strings.TrimRight(strings.SplitN(segment, ".", 2)[0], " ."))
			if base == "CON" || base == "PRN" || base == "AUX" || base == "NUL" || len(base) == 4 && (strings.HasPrefix(base, "COM") || strings.HasPrefix(base, "LPT")) && base[3] >= '1' && base[3] <= '9' {
				return errors.New("不允许 Windows 保留设备名")
			}
		}
		if len(path) < 3 || path[1] != ':' || strings.Contains(path[2:], ":") {
			return errors.New("不允许设备路径或备用数据流")
		}
	}
	return verifyPathComponents(path)
}
func sensitivePath(path string) bool {
	resolved, err := filepath.EvalSymlinks(path)
	if err == nil {
		path = resolved
	}
	p := strings.ToLower(strings.ReplaceAll(filepath.Clean(path), `\`, "/"))
	for _, segment := range strings.Split(p, "/") {
		switch segment {
		case ".ssh", ".aws", ".azure", ".gnupg", ".codex", ".config", "appdata", "credentials", ".docker", ".kube", "keyrings", "keychains", ".env":
			return true
		}
	}
	if strings.Contains(p, "/library/application support/") || strings.Contains(p, "/library/cookies") || strings.Contains(p, "/library/safari") || strings.Contains(p, "/library/containers/") || strings.Contains(p, "/library/group containers/") {
		return true
	}
	base := strings.ToLower(filepath.Base(path))
	if strings.HasPrefix(base, ".env.") {
		return true
	}
	switch base {
	case ".git-credentials", ".npmrc", ".pypirc", ".netrc", "_netrc", ".zsh_history", ".bash_history", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "sam", "security", "system", "login data", "local state", "cookies", "key3.db", "key4.db", "logins.json", "wallet.dat":
		return true
	}
	if strings.HasSuffix(base, ".pfx") || strings.HasSuffix(base, ".p12") {
		return true
	}
	if strings.Contains(base, "password") || strings.Contains(base, "credential") || strings.Contains(base, "secret") || strings.Contains(base, "token") || strings.HasSuffix(base, ".pem") || strings.HasSuffix(base, ".key") || base == "auth.json" {
		return true
	}
	return false
}
func Sensitive(c Command) bool {
	switch c.Action {
	case "system.info", "browser.snapshot", "desktop.screenshot", "desktop.session.start", "desktop.session.end":
		return false
	case "fs.list", "fs.read":
		var p struct {
			Path string `json:"path"`
		}
		if json.Unmarshal(c.Params, &p) != nil {
			return true
		}
		return sensitivePath(p.Path)
	default:
		return true
	}
}
func Validate(c Command) error {
	if !actions[c.Action] {
		return errors.New("未知操作已拒绝")
	}
	var p map[string]json.RawMessage
	if json.Unmarshal(c.Params, &p) != nil || p == nil {
		return errors.New("操作参数必须是对象")
	}
	specs := map[string][]string{"permissions.browse": {"path"}, "disk.diagnose": {}, "system.info": {}, "fs.list": {"path"}, "fs.read": {"path", "maxBytes"}, "fs.write": {"path", "content"}, "shell.exec": {"command", "cwd", "timeoutSeconds"}, "browser.open": {"url"}, "browser.snapshot": {}, "browser.click": {"selector"}, "browser.type": {"selector", "text"}, "desktop.session.start": {}, "desktop.session.end": {}, "desktop.screenshot": {}, "desktop.move": {"x", "y"}, "desktop.drag": {"x", "y", "toX", "toY"}, "desktop.click": {"x", "y"}, "desktop.type": {"text"}, "desktop.key": {"keys"}, "files.upload": {"path", "transferId"}, "files.download": {"path", "transferId"}}
	allowed := map[string]bool{}
	for _, key := range specs[c.Action] {
		allowed[key] = true
	}
	for key := range p {
		if !allowed[key] {
			return fmt.Errorf("不支持的参数：%s", key)
		}
	}
	required := map[string][]string{"permissions.browse": {"path"}, "fs.list": {"path"}, "fs.read": {"path"}, "fs.write": {"path", "content"}, "shell.exec": {"command"}, "browser.open": {"url"}, "browser.click": {"selector"}, "browser.type": {"selector", "text"}, "desktop.move": {"x", "y"}, "desktop.drag": {"x", "y", "toX", "toY"}, "desktop.click": {"x", "y"}, "desktop.type": {"text"}, "desktop.key": {"keys"}, "files.upload": {"path", "transferId"}, "files.download": {"path", "transferId"}}
	for _, key := range required[c.Action] {
		if _, ok := p[key]; !ok {
			return fmt.Errorf("缺少参数：%s", key)
		}
	}
	for _, key := range []string{"path", "cwd", "command", "content", "url", "selector", "text", "transferId"} {
		if raw, ok := p[key]; ok {
			var value string
			if json.Unmarshal(raw, &value) != nil || !utf8.ValidString(value) || strings.ContainsRune(value, 0) {
				return errors.New("文本参数无效")
			}
			if c.Action == "permissions.browse" && key == "path" {
				if string(raw) == "null" || len(value) > 2048 {
					return errors.New("目录路径无效")
				}
				continue
			}
			if key == "path" || key == "cwd" && value != "" {
				if err := localPath(value); err != nil {
					return err
				}
			}
			if key == "command" && len(value) == 0 {
				return errors.New("命令不能为空")
			}
			if key == "transferId" && !uuidPattern.MatchString(value) {
				return errors.New("文件传输编号无效")
			}
		}
	}
	for _, key := range []string{"maxBytes", "timeoutSeconds", "x", "y", "toX", "toY"} {
		if raw, ok := p[key]; ok {
			var value int
			if string(raw) == "null" || json.Unmarshal(raw, &value) != nil {
				return errors.New("数值参数无效")
			}
			if key == "maxBytes" && (value < 1 || value > 32768) {
				return errors.New("读取上限须为1至32768字节")
			}
			if key == "timeoutSeconds" && (value < 1 || value > 600) {
				return errors.New("超时须为1至600秒")
			}
			if (key == "x" || key == "y" || key == "toX" || key == "toY") && (value < -65536 || value > 65536) {
				return errors.New("坐标超出允许范围")
			}
		}
	}
	return nil
}
func regular(path string) (os.FileInfo, error) {
	if err := localPath(path); err != nil {
		return nil, err
	}
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("只支持普通文件，不支持链接、目录或设备")
	}
	return info, nil
}

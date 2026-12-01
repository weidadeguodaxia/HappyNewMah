package client

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
)

// Ubuntu exposes only an explicit exchange folder, never the whole home directory.
func UbuntuShare() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil || !filepath.IsAbs(home) {
		return "", errors.New("无法确定主目录")
	}
	return filepath.Join(home, "HappyNewMah-Share"), nil
}
func ubuntuScope(c Command) error {
	switch c.Action {
	case "permissions.browse", "disk.diagnose", "browser.open", "browser.snapshot", "browser.click", "browser.type", "system.info", "desktop.screenshot", "desktop.click", "desktop.move", "desktop.type":
		return nil
	case "fs.list", "fs.read", "fs.write", "files.upload", "files.download":
	default:
		return errors.New("Ubuntu 客户端不支持此操作")
	}
	root, err := UbuntuShare()
	if err != nil {
		return err
	}
	var p struct{ Path string }
	if json.Unmarshal(c.Params, &p) != nil || p.Path != filepath.Clean(p.Path) || !(c.Action == "fs.list" && p.Path == root || strings.HasPrefix(p.Path, root+string(filepath.Separator))) {
		return errors.New("请使用本机 HappyNewMah-Share 内的绝对路径")
	}
	return localPath(p.Path)
}

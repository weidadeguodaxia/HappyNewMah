package client

import (
	"os"
	"path/filepath"
	"strings"
	"time"
)

func CleanInstalledUpdates() {
	p, e := os.Executable()
	if e == nil {
		want, err := InstalledPath()
		if err == nil {
			cleanCompletedUpdates(p, want, safeUpdatePath)
		}
	}
}

func CleanAfterLaunch(args []string) {
	if !IsInstalled() {
		return
	}
	target, _ := InstalledPath()
	if len(args) == 3 && args[0] == "--hnm-update-health" && filepath.Dir(args[1]) == filepath.Dir(target) && strings.HasPrefix(filepath.Base(args[1]), ".hnm-update-") && safeUpdatePath(args[1]) == nil {
		for i := 0; i < 60; i++ {
			if smallText(filepath.Join(args[1], "result.txt"), 128) == "客户端已更新至 "+Version {
				break
			}
			time.Sleep(100 * time.Millisecond)
		}
	}
	CleanInstalledUpdates()
}

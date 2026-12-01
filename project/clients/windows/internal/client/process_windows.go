//go:build windows

package client

import (
	"os"
	"os/exec"
	"strconv"
)

func closeOwnedWindowsTree(pid int) error {
	path := os.Getenv("SystemRoot")
	cmd := exec.Command(path+`\System32\taskkill.exe`, "/PID", strconv.Itoa(pid), "/T", "/F")
	hideProcess(cmd)
	return cmd.Run()
}

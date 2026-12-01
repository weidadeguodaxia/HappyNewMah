//go:build darwin

package client

import (
	"os/exec"
	"syscall"
)

func hideProcess(cmd *exec.Cmd) { cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true} }

// The historic name is shared by Browser.Close; only our process group is killed.
func closeOwnedWindowsTree(pid int) error { return syscall.Kill(-pid, syscall.SIGKILL) }

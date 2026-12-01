package main

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"syscall"
	"time"
	"unsafe"

	"happynewmah.local/windows-client/internal/client"
)

// No user-controlled path is interpolated into PowerShell. Only the fixed, current-user
// shortcut is accepted; never take over a shortcut for an unrelated executable.
const linkScript = `
$ErrorActionPreference = 'Stop'
$p = $env:HNM_LINK; $exe = $env:HNM_TARGET; $a = [string]$env:HNM_ARGS
$s = New-Object -ComObject WScript.Shell
if (Test-Path -LiteralPath $p) {
    if ((Get-Item -LiteralPath $p).Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 2 }
    $l = $s.CreateShortcut($p)
    if ($l.TargetPath -ne $exe -or [string]$l.Arguments -ne $a) { exit 2 }
    if ($env:HNM_ACTION -eq 'remove') { [IO.File]::Delete($p) }
    exit 0
}
if ($env:HNM_ACTION -eq 'create') {
    $l = $s.CreateShortcut($p); $l.TargetPath = $exe
    $l.WorkingDirectory = [IO.Path]::GetDirectoryName($exe); $l.Arguments = $a; $l.Save()
} elseif ($env:HNM_ACTION -eq 'inspect') { exit 1 }
`
const uninstallScript = `
$ErrorActionPreference = 'Stop'
try {
    $parent = Get-Process -Id ([int]$env:HNM_PARENT) -ErrorAction SilentlyContinue
    if ($parent -and -not $parent.WaitForExit(45000)) { throw 'busy' }
    $file = Get-Item -LiteralPath $env:HNM_TARGET
    for ($p=$file; $null -ne $p;) {
        if ($p.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'linked' }
        if ($p -is [IO.FileInfo]) { $p=$p.Directory } else { $p=$p.Parent }
    }
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash -ne $env:HNM_DIGEST) { throw 'changed' }
    [IO.File]::Delete($file.FullName)
} catch {
    (New-Object -ComObject WScript.Shell).Popup('The application file could not be removed. Your data has been kept.',0,'HappyNewMah',48) | Out-Null
    exit 1
}
`

func powershell(ctx context.Context, script string, env ...string) (*exec.Cmd, error) {
	var buf [260]uint16
	n, _, _ := kernel32.NewProc("GetSystemDirectoryW").Call(uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	if n == 0 || n >= uintptr(len(buf)) {
		return nil, errors.New("无法定位系统 PowerShell")
	}
	cmd := exec.CommandContext(ctx, filepath.Join(syscall.UTF16ToString(buf[:]), "WindowsPowerShell", "v1.0", "powershell.exe"), "-NoProfile", "-NonInteractive", "-Command", script)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	cmd.Env = append(os.Environ(), env...)
	return cmd, nil
}
func shortcut(startup bool, op string) error {
	p, e := client.ShortcutPath(startup)
	if e != nil {
		return e
	}
	dst, e := client.InstalledPath()
	if e != nil {
		return e
	}
	args := ""
	if startup {
		args = "--login"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	cmd, e := powershell(ctx, linkScript, "HNM_LINK="+p, "HNM_TARGET="+dst, "HNM_ARGS="+args, "HNM_ACTION="+op)
	if e != nil {
		return e
	}
	if e = cmd.Run(); e != nil {
		return errors.New("快捷方式设置失败，请检查 Windows 策略或同名快捷方式")
	}
	return nil
}
func startupLinkExists() bool {
	p, e := client.ShortcutPath(true)
	if e != nil {
		return false
	}
	_, e = os.Lstat(p)
	return e == nil && shortcut(true, "inspect") == nil
}
func confirmLocal(s string) bool {
	r, _, _ := messageBox.Call(ui.window, uintptr(unsafe.Pointer(text(s))), uintptr(unsafe.Pointer(text("HappyNewMah 电脑连接器"))), 0x124)
	return r == 6
}

func (u *windowUI) manageInstall() {
	if u.installed {
		if !confirmLocal("移除开始菜单、登录启动快捷方式和已安装的主程序？设备绑定、用户数据和回退文件将保留。") {
			return
		}
	} else if !confirmLocal("安装到当前用户的 Programs\\HappyNewMah\\DeviceClient 并重新启动？沿用本机绑定，不删除下载的 EXE，不开启登录自启或电脑控制。") {
		return
	}
	if !u.engine.ReserveInstall() {
		startupError("请等待当前操作或更新结束后再试。")
		return
	}
	fail := func(e error) { u.engine.CancelInstall(); startupError(e.Error()) }
	if !u.installed {
		path, e := client.InstallCopy()
		if e == nil {
			e = shortcut(false, "create")
		}
		if e != nil {
			fail(e)
			return
		}
		u.relaunch = path
	} else {
		target, e := client.InstalledPath()
		if e != nil {
			fail(e)
			return
		}
		if e = u.engine.SelectLocalMode(client.ModeOff, false); e != nil {
			fail(e)
			return
		}
		if e = shortcut(true, "remove"); e == nil {
			e = shortcut(false, "remove")
		}
		if e != nil {
			fail(e)
			return
		}
		digest, e := client.InstalledHash()
		if e != nil {
			fail(e)
			return
		}
		cmd, e := powershell(context.Background(), uninstallScript, "HNM_TARGET="+target, "HNM_DIGEST="+digest, "HNM_PARENT="+strconv.Itoa(os.Getpid()))
		if e == nil {
			e = cmd.Start()
		}
		if e != nil {
			fail(e)
			return
		}
		_ = cmd.Process.Release()
	}
	postMessage.Call(u.window, wmExit, 0, 0)
}

var modeLabels = []string{"关闭电脑控制", "标准控制（敏感操作需确认）", "普通操作免确认", "无人值守"}

func checkbox(w uintptr, on bool) {
	var v uintptr
	if on {
		v = 1
	}
	sendMessage.Call(w, 0x00F1, v, 0)
}
func active(w uintptr, on bool) {
	var v uintptr
	if on {
		v = 1
	}
	enableWindow.Call(w, v)
}
func (u *windowUI) syncMode() {
	m := u.engine.LocalMode()
	sendMessage.Call(u.enabled, 0x014e, uintptr(m), 0)
	active(u.enabled, u.bound)
	saved := u.engine.RememberedMode()
	hint := "安装版自动记住控制模式；托盘可随时关闭控制。"
	if u.installed && u.bound && m == client.ModeUnattended {
		checkbox(u.remember, saved == client.ModeUnattended)
		showWindow.Call(u.remember, 5)
		if saved == client.ModeUnattended {
			hint = "下次恢复无人值守，仍受设备权限规则限制。"
		} else {
			hint = "未记住偏好，下次启动将使用普通操作免确认。"
		}
	} else {
		showWindow.Call(u.remember, 0)
		if !u.installed {
			hint = "便携版不恢复控制模式；安装后可记住选择。"
		}
	}
	setText(u.modeHint, hint)
	u.tray.mode(m)
}
func (u *windowUI) selectMode(m int, remember bool) {
	changed := u.engine.LocalMode() != m
	var e error
	if u.installed {
		e = u.engine.SelectLocalMode(m, remember)
	} else {
		e = u.engine.SelectPortableMode(m)
	}
	if e != nil {
		startupError(e.Error())
	}
	if changed || m == client.ModeOff {
		u.answer(false)
	}
	u.syncMode()
}

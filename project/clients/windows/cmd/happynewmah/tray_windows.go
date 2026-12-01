package main

import (
	"syscall"
	"unsafe"
)

const (
	wmTray      = wmUpdate + 1
	wmExit      = wmUpdate + 2 // Explicit quit and updater shutdown must bypass close-to-tray.
	trayShow    = 1
	trayConsole = 2
	trayQuit    = 3
	trayStop    = 4
	trayMode    = 5
)

var (
	shell                = syscall.NewLazyDLL("shell32.dll")
	notifyIcon           = shell.NewProc("Shell_NotifyIconW")
	stockIcon            = shell.NewProc("SHGetStockIconInfo")
	createPopup          = user32.NewProc("CreatePopupMenu")
	appendMenu           = user32.NewProc("AppendMenuW")
	trackPopup           = user32.NewProc("TrackPopupMenu")
	destroyMenu          = user32.NewProc("DestroyMenu")
	getCursorPos         = user32.NewProc("GetCursorPos")
	taskbarCreated, _, _ = user32.NewProc("RegisterWindowMessageW").Call(uintptr(unsafe.Pointer(text("TaskbarCreated"))))
)

type notifyData struct {
	Size                uint32
	Window              uintptr
	ID, Flags, Callback uint32
	Icon                uintptr
	Tip                 [128]uint16
	State, StateMask    uint32
	Info                [256]uint16
	Version             uint32
	Title               [64]uint16
	InfoFlags           uint32
	Guid                [4]uint32
	BalloonIcon         uintptr
}

type trayIcon struct {
	data          notifyData
	menu          uintptr
	added, modern bool
}

func (t *trayIcon) init(window uintptr) {
	var stock struct {
		Size         uint32
		Icon         uintptr
		Index, Image int32
		Path         [260]uint16
	}
	stock.Size = uint32(unsafe.Sizeof(stock))
	stockIcon.Call(94, 0x101, uintptr(unsafe.Pointer(&stock))) // SIID_DESKTOPPC, SHGSI_ICON | SMALLICON
	t.data = notifyData{Size: uint32(unsafe.Sizeof(t.data)), Window: window, ID: 1, Flags: 7, Callback: wmTray, Icon: stock.Icon}
	copy(t.data.Tip[:], syscall.StringToUTF16("HappyNewMah · 电脑连接器"))
	t.menu, _, _ = createPopup.Call()
	if t.menu == 0 {
		return
	}
	for _, item := range []struct {
		id    uintptr
		title string
	}{{trayMode, "当前：关闭电脑控制"}, {trayStop, "关闭控制并取消自动恢复"}, {trayShow, "显示窗口"}, {trayConsole, "打开控制台"}, {trayQuit, "退出"}} {
		if ok, _, _ := appendMenu.Call(t.menu, 0, item.id, uintptr(unsafe.Pointer(text(item.title)))); ok == 0 {
			destroyMenu.Call(t.menu)
			t.menu = 0
			return
		}
	}
	t.add()
}

func (t *trayIcon) add() {
	t.added, t.modern = false, false
	if t.menu == 0 || t.data.Icon == 0 || taskbarCreated == 0 {
		return
	}
	t.data.Flags = 7 | 0x80 // callback, icon, tooltip; keep standard tooltip under version 4.
	ok, _, _ := notifyIcon.Call(0, uintptr(unsafe.Pointer(&t.data)))
	if ok != 0 {
		t.added = true
		t.data.Version = 4
		ok, _, _ = notifyIcon.Call(4, uintptr(unsafe.Pointer(&t.data)))
		t.modern = ok != 0
	}
}

func (t *trayIcon) popup(wparam, lparam uintptr) {
	var p point
	if t.modern {
		switch lparam & 0xffff {
		case 0x400, 0x401, 0x7b:
		default:
			return
		} // NIN_SELECT, NIN_KEYSELECT, WM_CONTEXTMENU
		p = point{int32(int16(wparam)), int32(int16(wparam >> 16))}
	} else {
		if lparam != 0x202 && lparam != 0x205 {
			return
		} // button up (legacy shell)
		getCursorPos.Call(uintptr(unsafe.Pointer(&p)))
	}
	w := t.data.Window
	setForeground.Call(w)
	id, _, _ := trackPopup.Call(t.menu, 0x102, uintptr(p.X), uintptr(p.Y), 0, w, 0) // TPM_RETURNCMD | TPM_RIGHTBUTTON
	postMessage.Call(w, 0, 0, 0)                                                    // complete the shell menu's foreground transition
	switch id {
	case trayStop:
		ui.selectMode(0, false)
	case trayShow:
		showWindow.Call(w, 9)
		setForeground.Call(w)
	case trayConsole:
		result, _, _ := shell.NewProc("ShellExecuteW").Call(w, uintptr(unsafe.Pointer(text("open"))), uintptr(unsafe.Pointer(text("https://hnm.151051.xyz"))), 0, 0, 1)
		if int(result) <= 32 {
			startupError("无法打开控制台，请检查默认浏览器设置。")
		}
	case trayQuit:
		postMessage.Call(w, wmExit, 0, 0)
	}
}

func (t *trayIcon) dispose() {
	if t.added {
		notifyIcon.Call(2, uintptr(unsafe.Pointer(&t.data)))
	}
	if t.menu != 0 {
		destroyMenu.Call(t.menu)
	}
	if t.data.Icon != 0 {
		user32.NewProc("DestroyIcon").Call(t.data.Icon)
	}
}

func (t *trayIcon) mode(m int) {
	if t.menu == 0 {
		return
	}
	label := "当前：" + modeLabels[m]
	user32.NewProc("ModifyMenuW").Call(t.menu, trayMode, 1, trayMode, uintptr(unsafe.Pointer(text(label))))
	t.data.Tip = [128]uint16{}
	copy(t.data.Tip[:], syscall.StringToUTF16("HappyNewMah · "+modeLabels[m]))
	if t.added {
		notifyIcon.Call(1, uintptr(unsafe.Pointer(&t.data)))
	}
}

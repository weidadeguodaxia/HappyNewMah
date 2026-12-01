//go:build windows

package main

import (
	"context"
	"happynewmah.local/windows-client/internal/client"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"syscall"
	"unsafe"
)

var user32 = syscall.NewLazyDLL("user32.dll")
var kernel32 = syscall.NewLazyDLL("kernel32.dll")
var registerClass = user32.NewProc("RegisterClassW")
var createWindow = user32.NewProc("CreateWindowExW")
var defWindowProc = user32.NewProc("DefWindowProcW")
var showWindow = user32.NewProc("ShowWindow")
var updateWindow = user32.NewProc("UpdateWindow")
var getMessage = user32.NewProc("GetMessageW")
var translateMessage = user32.NewProc("TranslateMessage")
var dispatchMessage = user32.NewProc("DispatchMessageW")
var postMessage = user32.NewProc("PostMessageW")
var postQuit = user32.NewProc("PostQuitMessage")
var destroyWindow = user32.NewProc("DestroyWindow")
var setWindowText = user32.NewProc("SetWindowTextW")
var getWindowText = user32.NewProc("GetWindowTextW")
var sendMessage = user32.NewProc("SendMessageW")
var enableWindow = user32.NewProc("EnableWindow")
var setForeground = user32.NewProc("SetForegroundWindow")
var isDialogMessage = user32.NewProc("IsDialogMessageW")
var messageBox = user32.NewProc("MessageBoxW")
var getModule = kernel32.NewProc("GetModuleHandleW")
var createMutex = kernel32.NewProc("CreateMutexW")
var setDPI = user32.NewProc("SetProcessDPIAware")
var ui *windowUI

const wmUpdate = 0x8001
const (
	idQuit       = 113
	idBind       = 101
	idEnable     = 102
	idUnbind     = 103
	idAllow      = 104
	idDeny       = 105
	idAutoUpdate = 106
	idUpdate     = 107
	idRemember   = 108
	idRoute      = 110
	idRouteCheck = 111
	idInstall    = 112
	idStartup    = 114
)

type wndclass struct {
	Style                              uint32
	Proc                               uintptr
	ClassExtra, WindowExtra            int32
	Instance, Icon, Cursor, Background uintptr
	Menu, Class                        *uint16
}
type point struct{ X, Y int32 }
type msg struct {
	Window         uintptr
	Message        uint32
	WParam, LParam uintptr
	Time           uint32
	Point          point
	Private        uint32
}
type approval struct {
	ctx    context.Context
	text   string
	result chan bool
}
type update struct {
	kind, text string
	approval   *approval
	updateInfo *client.UpdateInfo
	routeInfo  *client.RouteInfo
}
type windowUI struct {
	tray                                                                              trayIcon
	layout                                                                            viewport
	window, status, binding, code, bind, enabled, unbind, preview, allow, deny, label uintptr
	engine                                                                            *client.Engine
	updates                                                                           chan update
	pending                                                                           *approval
	cancel                                                                            context.CancelFunc
	autoUpdate, release, updateButton                                                 uintptr
	remember, startup, modeHint                                                       uintptr
	installed, bound                                                                  bool
	relaunch                                                                          string
	newVersion                                                                        bool
	route, routeDetail, routeCheck                                                    uintptr
}

func text(s string) *uint16            { p, _ := syscall.UTF16PtrFromString(s); return p }
func setText(window uintptr, s string) { setWindowText.Call(window, uintptr(unsafe.Pointer(text(s)))) }
func startupError(message string) {
	messageBox.Call(0, uintptr(unsafe.Pointer(text(message))), uintptr(unsafe.Pointer(text("HappyNewMah 电脑连接器"))), 0x10)
}
func child(class, label string, style uint32, x, y, w, h, id int) uintptr {
	r, _, _ := createWindow.Call(0, uintptr(unsafe.Pointer(text(class))), uintptr(unsafe.Pointer(text(label))), uintptr(style|0x40000000|0x10000000), uintptr(x), uintptr(y), uintptr(w), uintptr(h), ui.window, uintptr(id), 0, 0)
	ui.layout.controls = append(ui.layout.controls, placedControl{r, x, y, w, h})
	return r
}
func (u *windowUI) post(v update)                  { u.updates <- v; postMessage.Call(u.window, wmUpdate, 0, 0) }
func (u *windowUI) Status(v string)                { u.post(update{kind: "status", text: v}) }
func (u *windowUI) Binding(v string)               { u.post(update{kind: "binding", text: v}) }
func (u *windowUI) UpdateInfo(v client.UpdateInfo) { u.post(update{kind: "update", updateInfo: &v}) }
func (u *windowUI) RouteInfo(v client.RouteInfo)   { u.post(update{kind: "route", routeInfo: &v}) }
func (u *windowUI) ExitForUpdate()                 { postMessage.Call(u.window, wmExit, 0, 0) }
func (u *windowUI) Confirm(ctx context.Context, value string) bool {
	a := &approval{ctx: ctx, text: value, result: make(chan bool, 1)}
	u.post(update{kind: "approval", approval: a})
	select {
	case r := <-a.result:
		return r
	case <-ctx.Done():
		u.post(update{kind: "cancel", approval: a})
		return false
	}
}
func (u *windowUI) answer(allowed bool) {
	if u.pending == nil {
		return
	}
	a := u.pending
	u.pending = nil
	if a.ctx.Err() != nil || !u.engine.Enabled() {
		allowed = false
	}
	select {
	case a.result <- allowed:
	default:
	}
	setText(u.preview, "")
	setText(u.label, "敏感操作需要在这里允许本次操作。")
	showWindow.Call(u.allow, 0)
	showWindow.Call(u.deny, 0)
}
func (u *windowUI) updatesNow() {
	for {
		select {
		case v := <-u.updates:
			switch v.kind {
			case "route":
				info := v.routeInfo
				setText(u.routeDetail, info.Message)
			case "update":
				info := v.updateInfo
				label := info.Message
				if info.Version != "" && info.Available {
					label += " · " + info.Version
				}
				setText(u.release, label)
				u.newVersion = info.Available
				caption := "检查更新"
				if info.Available {
					caption = "更新客户端"
				}
				setText(u.updateButton, caption)
				enabled := uintptr(1)
				if info.State == "checking" || info.State == "downloading" || info.State == "restarting" {
					enabled = 0
				}
				enableWindow.Call(u.updateButton, enabled)
			case "route-set":
				index := uintptr(0)
				if ui.engine.RouteMode() == client.RouteMobile {
					index = 1
				}
				if ui.engine.RouteMode() == client.RouteUnicom {
					index = 2
				}
				sendMessage.Call(ui.route, 0x014E, index, 0)
				enableWindow.Call(ui.route, 1)
				enableWindow.Call(ui.routeCheck, 1)
				if ui.engine.RouteMode() != "" {
					setText(ui.routeDetail, "设置已保存；连接时重新检测")
				}
			case "status":
				setText(u.status, v.text)
			case "binding":
				autoValue := uintptr(0)
				if u.engine.AutoUpdate() {
					autoValue = 1
				}
				sendMessage.Call(u.autoUpdate, 0x00F1, autoValue, 0)
				value := "未绑定"
				enabled := uintptr(0)
				if v.text != "" {
					value = "已绑定账户：" + v.text
					enabled = 1
				}
				setText(u.binding, value)
				u.bound = enabled == 1
				u.syncMode()
				enableWindow.Call(u.unbind, enabled)
				enableWindow.Call(u.bind, 1-enabled)
				enableWindow.Call(u.code, 1-enabled)
			case "bound":
				setText(u.code, "")
			case "approval":
				if u.pending != nil || v.approval.ctx.Err() != nil || !u.engine.Enabled() {
					v.approval.result <- false
					continue
				}
				u.pending = v.approval
				setText(u.label, "核对完整内容；允许仅对本次操作有效。")
				setText(u.preview, v.approval.text)
				showWindow.Call(u.allow, 5)
				showWindow.Call(u.deny, 5)
				showWindow.Call(u.window, 9)
				u.layout.reveal(u.window, u.deny)
				setForeground.Call(u.window)
			case "cancel":
				if u.pending == v.approval {
					u.answer(false)
				}
			}
		default:
			return
		}
	}
}
func windowProc(window uintptr, message uint32, wparam, lparam uintptr) uintptr {
	if taskbarCreated != 0 && uintptr(message) == taskbarCreated && ui != nil && ui.window == window {
		ui.tray.add()
		if !ui.tray.added {
			showWindow.Call(window, 5)
		}
		return 0
	}
	switch message {
	case wmTray:
		ui.tray.popup(wparam, lparam)
		return 0
	case 0x0005: // WM_SIZE
		if ui != nil && ui.window == window && wparam != 1 {
			ui.layout.resize(window)
		}
	case 0x0114, 0x0115: // WM_HSCROLL / WM_VSCROLL on the window itself
		if ui != nil && lparam == 0 {
			ui.layout.scroll(window, int(message-0x0114), int(wparam&0xffff), int(wparam>>16))
			return 0
		}
	case 0x020A: // WM_MOUSEWHEEL; child controls may handle their own scrolling first.
		if ui != nil {
			ui.layout.wheel += int(int16(wparam >> 16))
			steps := ui.layout.wheel / 120
			ui.layout.wheel %= 120
			ui.layout.move(window, 1, ui.layout.offset[1]-steps*60)
			return 0
		}
	case 0x0002:
		if ui != nil {
			ui.tray.dispose()
			ui.answer(false)
			ui.cancel()
		}
		postQuit.Call(0)
		return 0
	case 0x0010: // WM_CLOSE: minimize to the taskbar if the notification area is unavailable.
		if ui.tray.added {
			showWindow.Call(window, 0)
		} else {
			showWindow.Call(window, 6)
		}
		return 0
	case wmExit:
		if ui != nil {
			ui.engine.Close()
			ui.engine.SetEnabled(false)
			ui.answer(false)
		}
		destroyWindow.Call(window)
		return 0
	case wmUpdate:
		ui.updatesNow()
		return 0
	case 0x0111:
		switch int(wparam & 0xffff) {
		case idQuit:
			postMessage.Call(window, wmExit, 0, 0)
		case idRoute, idRouteCheck:
			if int(wparam&0xffff) == idRoute && (wparam>>16) != 1 {
				return 0
			}
			index, _, _ := sendMessage.Call(ui.route, 0x0147, 0, 0)
			modes := []string{client.RouteAuto, client.RouteMobile, client.RouteUnicom}
			if index > 2 {
				return 0
			}
			mode := modes[index]
			enableWindow.Call(ui.route, 0)
			enableWindow.Call(ui.routeCheck, 0)
			go func() {
				if err := ui.engine.SetRoute(mode); err != nil {
					ui.Status(err.Error())
				}
				ui.post(update{kind: "route-set"})
			}()
		case idEnable:
			if wparam>>16 != 1 {
				return 0
			}
			v, _, _ := sendMessage.Call(ui.enabled, 0x0147, 0, 0)
			if v >= uintptr(len(modeLabels)) {
				return 0
			}
			m := int(v)
			if m == ui.engine.LocalMode() {
				return 0
			}
			if m == client.ModeOrdinary && !confirmLocal("允许普通操作免确认？敏感操作仍需本机批准。安装版下次启动会恢复此模式。") || m == client.ModeUnattended && !confirmLocal("启用无人值守？仅允许系统信息和共享目录内可核验的文件操作；不会开放脚本、桌面、网页或网络代理。") {
				ui.syncMode()
				return 0
			}
			ui.selectMode(m, false)
		case idRemember:
			if ui.bound && ui.installed && ui.engine.LocalMode() == client.ModeUnattended {
				r, _, _ := sendMessage.Call(ui.remember, 0x00F0, 0, 0)
				if r == 1 && !confirmLocal("以后手动启动或登录自启时恢复无人值守？仍受已同步规则限制，只能执行边界内的操作。") {
					ui.syncMode()
					return 0
				}
				ui.selectMode(client.ModeUnattended, r == 1)
			}
		case idInstall:
			ui.manageInstall()
		case idStartup:
			if ui.installed {
				v, _, _ := sendMessage.Call(ui.startup, 0x00f0, 0, 0)
				op := "remove"
				if v == 1 {
					op = "create"
				}
				if e := shortcut(true, op); e != nil {
					startupError(e.Error())
				}
				checkbox(ui.startup, startupLinkExists())
			}
		case idAutoUpdate:
			r, _, _ := sendMessage.Call(ui.autoUpdate, 0x00F0, 0, 0)
			if err := ui.engine.SetAutoUpdate(r == 1); err != nil {
				ui.Status(err.Error())
				value := uintptr(0)
				if ui.engine.AutoUpdate() {
					value = 1
				}
				sendMessage.Call(ui.autoUpdate, 0x00F1, value, 0)
			}
		case idUpdate:
			enableWindow.Call(ui.updateButton, 0)
			available := ui.newVersion
			go func() {
				if available {
					ui.engine.PerformUpdate(context.Background(), false, "")
				} else {
					ui.engine.CheckUpdates(context.Background())
					postMessage.Call(ui.window, wmUpdate, 0, 0)
				}
			}()
		case idBind:
			buffer := make([]uint16, 256)
			getWindowText.Call(ui.code, uintptr(unsafe.Pointer(&buffer[0])), uintptr(len(buffer)))
			code := syscall.UTF16ToString(buffer)
			enableWindow.Call(ui.bind, 0)
			go func() {
				if err := ui.engine.Pair(context.Background(), code); err != nil {
					ui.Status(err.Error())
					ui.Binding("")
				} else {
					ui.post(update{kind: "bound"})
				}
			}()
		case idUnbind:
			ui.engine.SetEnabled(false)
			ui.answer(false)
			enableWindow.Call(ui.unbind, 0)
			go ui.engine.Unbind()
		case idAllow:
			ui.answer(true)
		case idDeny:
			ui.answer(false)
		}
		return 0
	}
	r, _, _ := defWindowProc.Call(window, uintptr(message), wparam, lparam)
	return r
}
func main() {
	if client.RunUpdateHelper(os.Args[1:]) {
		return
	}
	runtime.LockOSThread()
	setDPI.Call()
	mutex, _, mutexErr := createMutex.Call(0, 0, uintptr(unsafe.Pointer(text(`Local\HappyNewMahDeviceClient`))))
	if mutex == 0 {
		startupError("无法启动电脑连接器：无法创建运行锁。请重试或联系管理员。")
		return
	}
	defer func() {
		syscall.CloseHandle(syscall.Handle(mutex))
		if ui != nil && ui.relaunch != "" {
			cmd := exec.Command(ui.relaunch)
			cmd.Dir = filepath.Dir(ui.relaunch)
			if e := cmd.Start(); e != nil {
				startupError("无法启动安装版，请从开始菜单重试，或重新运行下载的原程序。")
			} else {
				_ = cmd.Process.Release()
			}
		}
	}()
	if mutexErr == syscall.Errno(183) {
		if len(os.Args) == 2 && os.Args[1] == "--login" {
			return
		}
		w, _, _ := user32.NewProc("FindWindowW").Call(uintptr(unsafe.Pointer(text("HappyNewMahDeviceClientWindow"))), 0)
		if w != 0 {
			showWindow.Call(w, 9)
			setForeground.Call(w)
		} else {
			startupError("电脑连接器正在启动，请稍后再试。")
		}
		return
	}
	root := os.Getenv("LOCALAPPDATA")
	if root == "" {
		var err error
		root, err = os.UserConfigDir()
		if err != nil || root == "" {
			startupError("无法找到当前用户的本地数据目录，请检查 Windows 账户配置。")
			return
		}
	}
	store, err := client.NewStore(filepath.Join(root, "HappyNewMah", "DeviceClient"))
	if err != nil {
		messageBox.Call(0, uintptr(unsafe.Pointer(text(err.Error()))), uintptr(unsafe.Pointer(text("HappyNewMah"))), 0x10)
		return
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ui = &windowUI{updates: make(chan update, 128), cancel: cancel}
	ui.engine = client.NewEngine(store, ui, client.NativePlatform{})
	defer ui.engine.Close()
	ui.installed = client.IsInstalled()
	if ui.installed {
		ui.engine.RestoreLocalMode()
	}

	instance, _, _ := getModule.Call(0)
	className := text("HappyNewMahDeviceClientWindow")
	class := wndclass{Proc: syscall.NewCallback(windowProc), Instance: instance, Background: 6, Class: className}
	if r, _, _ := registerClass.Call(uintptr(unsafe.Pointer(&class))); r == 0 {
		startupError("无法注册电脑连接器窗口，请重试或联系管理员。")
		return
	}
	x, y, width, height := initialWindow()
	window, _, _ := createWindow.Call(0, uintptr(unsafe.Pointer(className)), uintptr(unsafe.Pointer(text("HappyNewMah · 电脑连接器 · "+client.Version))), mainStyle, uintptr(x), uintptr(y), uintptr(width), uintptr(height), 0, 0, instance, 0)
	if window == 0 {
		startupError("无法创建电脑连接器窗口，请重试或联系管理员。")
		return
	}
	ui.window = window
	ui.tray.init(window)
	child("STATIC", "HappyNewMah 电脑连接器", 0, 14, 12, 560, 23, 0)
	ui.status = child("STATIC", "未绑定", 0, 14, 38, 560, 35, 0)
	ui.binding = child("STATIC", "未绑定", 0, 14, 74, 560, 22, 0)
	child("STATIC", "线路", 0, 14, 102, 50, 23, 0)
	ui.route = child("COMBOBOX", "", 0x00010000|0x00200000|0x3, 70, 98, 330, 180, idRoute)
	for _, label := range []string{"自动优选", "固定移动", "固定联通"} {
		sendMessage.Call(ui.route, 0x0143, 0, uintptr(unsafe.Pointer(text(label))))
	}
	routeIndex := uintptr(0)
	if ui.engine.RouteMode() == client.RouteMobile {
		routeIndex = 1
	}
	if ui.engine.RouteMode() == client.RouteUnicom {
		routeIndex = 2
	}
	sendMessage.Call(ui.route, 0x014E, routeIndex, 0)
	ui.routeCheck = child("BUTTON", "重新检测", 0x00010000, 420, 98, 140, 28, idRouteCheck)
	ui.routeDetail = child("STATIC", "连接时测速；执行操作期间请等待", 0, 14, 132, 546, 32, 0)
	child("STATIC", "在 Web「我的电脑」生成绑定码，然后填写：", 0, 14, 166, 560, 22, 0)
	ui.code = child("EDIT", "", 0x00800000|0x00010000|0x80, 14, 190, 390, 28, 0)
	ui.bind = child("BUTTON", "绑定电脑", 0x00010000, 420, 190, 140, 28, idBind)
	child("STATIC", "电脑控制模式", 0, 14, 226, 110, 23, 0)
	ui.enabled = child("COMBOBOX", "", 0x00010000|0x00200000|3, 125, 222, 270, 160, idEnable)
	for _, label := range modeLabels {
		sendMessage.Call(ui.enabled, 0x0143, 0, uintptr(unsafe.Pointer(text(label))))
	}
	ui.unbind = child("BUTTON", "解除绑定", 0x00010000, 420, 222, 140, 28, idUnbind)
	ui.remember = child("BUTTON", "记住无人值守偏好，下次启动自动恢复", 0x00010000|3, 14, 253, 546, 25, idRemember)
	ui.modeHint = child("STATIC", "", 0, 14, 282, 546, 24, 0)
	label := "安装到此电脑"
	if ui.installed {
		label = "移除安装"
	}
	child("BUTTON", label, 0x00010000, 420, 311, 140, 28, idInstall)
	ui.startup = child("BUTTON", "登录 Windows 后启动到托盘", 0x00010000|3, 14, 312, 400, 27, idStartup)
	active(ui.startup, ui.installed)
	if ui.installed {
		checkbox(ui.startup, startupLinkExists())
	}
	hint := "当前为便携运行。安装后可设置登录启动；绑定保持不变。"
	if ui.installed {
		hint = "登录启动以 Windows 的启动应用设置为准，不改变控制权限。"
	}
	child("STATIC", hint, 0, 14, 346, 546, 25, 0)
	ui.autoUpdate = child("BUTTON", "允许自动更新客户端（Web 下发时）", 0x00010000|0x3, 14, 377, 546, 27, idAutoUpdate)
	if ui.engine.AutoUpdate() {
		sendMessage.Call(ui.autoUpdate, 0x00F1, 1, 0)
	}
	ui.release = child("STATIC", "绑定后自动检查更新", 0, 14, 408, 390, 38, 0)
	ui.updateButton = child("BUTTON", "检查更新", 0x00010000, 420, 408, 140, 28, idUpdate)
	ui.label = child("STATIC", "敏感操作需要在这里允许本次操作。", 0, 14, 449, 560, 23, 0)
	ui.preview = child("EDIT", "", 0x00800000|0x00200000|0x00000800|0x00000004|0x00000040, 14, 473, 546, 90, 0)
	child("BUTTON", "退出", 0x00010000, 14, 570, 80, 30, idQuit)
	ui.allow = child("BUTTON", "允许本次操作", 0x00010000, 238, 570, 160, 30, idAllow)
	ui.deny = child("BUTTON", "拒绝", 0x00010000, 416, 570, 144, 30, idDeny)
	showWindow.Call(ui.allow, 0)
	showWindow.Call(ui.deny, 0)
	ui.syncMode()
	enableWindow.Call(ui.unbind, 0)
	ui.layout.resize(window)
	if !ui.installed || !ui.tray.added || len(os.Args) != 2 || os.Args[1] != "--login" {
		showWindow.Call(window, 5)
	}
	updateWindow.Call(window)
	if result := client.MarkUpdateHealthy(os.Args[1:]); result != "" {
		setText(ui.release, result)
		ui.engine.UpdateStartupResult(result)
	}
	go client.CleanAfterLaunch(os.Args[1:])
	go ui.engine.Run(ctx)
	// Never delay the updater health handshake to display a modal installation offer.
	if !ui.installed && (len(os.Args) == 1 || (len(os.Args) == 4 && os.Args[1] == "--hnm-update-health")) {
		if f, er := os.OpenFile(filepath.Join(root, "HappyNewMah", "DeviceClient", "install-offered-v1"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600); er == nil {
			f.Close()
			postMessage.Call(window, 0x0111, idInstall, 0)
		}
	}
	var message msg
	for {
		r, _, _ := getMessage.Call(uintptr(unsafe.Pointer(&message)), 0, 0, 0)
		if int32(r) <= 0 {
			break
		}
		handled, _, _ := isDialogMessage.Call(window, uintptr(unsafe.Pointer(&message)))
		if handled != 0 && message.Message == 0x0100 && message.WParam == 9 { // Tab / Shift+Tab
			focus, _, _ := getFocus.Call()
			ui.layout.reveal(window, focus)
		}
		if handled == 0 {
			translateMessage.Call(uintptr(unsafe.Pointer(&message)))
			dispatchMessage.Call(uintptr(unsafe.Pointer(&message)))
		}
	}
}

//go:build windows

package client

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"os"
	"os/exec"
	"runtime"
	"sync"
	"syscall"
	"unicode/utf16"
	"unsafe"
)

type NativePlatform struct{}

func (NativePlatform) Info(context.Context) (any, error) {
	name, _ := os.Hostname()
	share, _ := UbuntuShare()
	return map[string]any{"platform": "windows", "architecture": runtime.GOARCH, "hostname": name, "sharedDirectory": share, "clientVersion": Version, "user": os.Getenv("USERNAME"), "desktopAccessible": desktopReady(), "virtualScreen": screenBounds()}, nil
}
func hideProcess(cmd *exec.Cmd) { cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true} }

type cappedOutput struct {
	mu        sync.Mutex
	buf       bytes.Buffer
	truncated bool
}

func (c *cappedOutput) Write(p []byte) (int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	n := len(p)
	remaining := 16384 - c.buf.Len()
	if len(p) > remaining {
		p = p[:remaining]
		c.truncated = true
	}
	c.buf.Write(p)
	return n, nil
}
func (NativePlatform) Shell(ctx context.Context, command, cwd string) (any, error) {
	encoded := utf16.Encode([]rune("$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new();\n" + command))
	data := make([]byte, 2*len(encoded))
	for i, c := range encoded {
		binary.LittleEndian.PutUint16(data[2*i:], c)
	}
	path := os.Getenv("SystemRoot") + `\System32\WindowsPowerShell\v1.0\powershell.exe`
	cmd := exec.CommandContext(ctx, path, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.StdEncoding.EncodeToString(data))
	hideProcess(cmd)
	if cwd != "" {
		cmd.Dir = cwd
	}
	var output cappedOutput
	cmd.Stdout = &output
	cmd.Stderr = &output
	// Kill the full owned process tree on cancellation, never an arbitrary remote PID.
	cmd.Cancel = func() error {
		if cmd.Process == nil {
			return nil
		}
		kill := exec.Command(os.Getenv("SystemRoot")+`\System32\taskkill.exe`, "/PID", itoa(cmd.Process.Pid), "/T", "/F")
		hideProcess(kill)
		_ = kill.Run()
		return cmd.Process.Kill()
	}
	err := cmd.Run()
	code := 0
	if cmd.ProcessState != nil {
		code = cmd.ProcessState.ExitCode()
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil && cmd.ProcessState == nil {
		return nil, errors.New("无法启动 PowerShell")
	}
	return map[string]any{"exitCode": code, "output": output.buf.String(), "truncated": output.truncated}, nil
}
func itoa(value int) string {
	if value == 0 {
		return "0"
	}
	var buf [32]byte
	i := len(buf)
	for value > 0 {
		i--
		buf[i] = byte('0' + value%10)
		value /= 10
	}
	return string(buf[i:])
}

var user32 = syscall.NewLazyDLL("user32.dll")
var gdi32 = syscall.NewLazyDLL("gdi32.dll")
var getDC = user32.NewProc("GetDC")
var releaseDC = user32.NewProc("ReleaseDC")
var getSystemMetrics = user32.NewProc("GetSystemMetrics")
var createCompatibleDC = gdi32.NewProc("CreateCompatibleDC")
var createDIBSection = gdi32.NewProc("CreateDIBSection")
var selectObject = gdi32.NewProc("SelectObject")
var bitBlt = gdi32.NewProc("BitBlt")
var gdiFlush = gdi32.NewProc("GdiFlush")
var deleteObject = gdi32.NewProc("DeleteObject")
var deleteDC = gdi32.NewProc("DeleteDC")
var openInputDesktop = user32.NewProc("OpenInputDesktop")
var closeDesktop = user32.NewProc("CloseDesktop")
var switchDesktop = user32.NewProc("SwitchDesktop")

func desktopReady() bool {
	d, _, _ := openInputDesktop.Call(0, 0, 0x0100)
	if d == 0 {
		return false
	}
	defer closeDesktop.Call(d)
	r, _, _ := switchDesktop.Call(d)
	return r != 0
}
func (NativePlatform) Screenshot(ctx context.Context) ([]byte, error) {
	// Screen DC acquisition, use and release belong to the same OS thread.
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if !desktopReady() {
		return nil, errors.New("桌面已锁定或处于安全桌面，请在电脑上解锁后重试")
	}
	x, _, _ := getSystemMetrics.Call(76)
	y, _, _ := getSystemMetrics.Call(77)
	w, _, _ := getSystemMetrics.Call(78)
	h, _, _ := getSystemMetrics.Call(79)
	width, height := int(int32(w)), int(int32(h))
	size, err := screenshotSize(width, height)
	if err != nil {
		return nil, err
	}
	dc, _, callErr := getDC.Call(0)
	if dc == 0 {
		return nil, screenshotWindowsError("无法读取桌面", callErr)
	}
	defer releaseDC.Call(0, dc)
	memory, _, callErr := createCompatibleDC.Call(dc)
	if memory == 0 {
		return nil, screenshotWindowsError("无法创建截图缓冲区", callErr)
	}
	defer deleteDC.Call(memory)
	type bitmapInfo struct {
		Size                   uint32
		Width, Height          int32
		Planes, BitCount       uint16
		Compression, SizeImage uint32
		XPels, YPels           int32
		ClrUsed, ClrImportant  uint32
		Colors                 [4]byte
	}
	info := bitmapInfo{Size: 40, Width: int32(width), Height: -int32(height), Planes: 1, BitCount: 32}
	// Capture directly into a CPU-readable DIB. This avoids the failing
	// compatible-bitmap -> GetDIBits readback used by older clients.
	var bits unsafe.Pointer
	bitmap, _, callErr := createDIBSection.Call(dc, uintptr(unsafe.Pointer(&info)), 0, uintptr(unsafe.Pointer(&bits)), 0, 0)
	if bitmap == 0 {
		return nil, screenshotWindowsError("无法创建截图像素缓冲区", callErr)
	}
	defer deleteObject.Call(bitmap)
	if bits == nil {
		return nil, errors.New("系统未返回截图像素缓冲区")
	}
	previous, _, callErr := selectObject.Call(memory, bitmap)
	if previous == 0 || previous == ^uintptr(0) {
		return nil, screenshotWindowsError("无法选择截图像素缓冲区", callErr)
	}
	defer selectObject.Call(memory, previous)
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	ok, _, callErr := bitBlt.Call(memory, 0, 0, uintptr(width), uintptr(height), dc, x, y, 0x00CC0020|0x40000000)
	if ok == 0 {
		return nil, screenshotWindowsError("无法截取桌面", callErr)
	}
	if ok, _, callErr = gdiFlush.Call(); ok == 0 {
		return nil, screenshotWindowsError("无法同步截图像素", callErr)
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	return screenshotPNG(unsafe.Slice((*byte)(bits), size), width, height)
}

func screenshotWindowsError(message string, err error) error {
	if code, ok := err.(syscall.Errno); ok && code != 0 {
		return fmt.Errorf("%s（Windows 错误 %d）", message, code)
	}
	return errors.New(message)
}

var setCursorPos = user32.NewProc("SetCursorPos")
var getCursorPos = user32.NewProc("GetCursorPos")
var loadCursor = user32.NewProc("LoadCursorW")
var sendInput = user32.NewProc("SendInput")

func windowsPointer(ctx context.Context, action string, p pointerParams) error {
	// Create, paint and destroy the non-activating overlay on one GUI thread.
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	var pos struct{ X, Y int32 }
	if ok, _, _ := getCursorPos.Call(uintptr(unsafe.Pointer(&pos))); ok == 0 {
		return errors.New("无法读取鼠标位置")
	}
	b := screenBounds()
	plan, err := planPointer(action, p, image.Pt(int(pos.X), int(pos.Y)), image.Rect(b["x"], b["y"], b["x"]+b["width"], b["y"]+b["height"]))
	if err != nil {
		return err
	}
	var overlay *pointerOverlay
	if !desktopPointerSessionActive() {
		overlay, err = newPointerOverlay(int(pos.X), int(pos.Y))
		if err != nil {
			return err
		}
		defer overlay.close()
	}
	move := func(x, y int) error {
		if !desktopReady() {
			return errors.New("桌面已锁定或处于安全桌面")
		}
		if ok, _, _ := setCursorPos.Call(uintptr(int32(x)), uintptr(int32(y))); ok == 0 {
			return errors.New("无法移动鼠标")
		}
		if overlay != nil {
			overlay.move(x, y)
		}
		return nil
	}
	return performPointer(ctx, action, plan, move, func(down bool) error {
		if down {
			if !desktopReady() {
				return errors.New("桌面已锁定或处于安全桌面")
			}
			if err := sendMouse(0x2); err != nil {
				return err
			}
			if overlay != nil {
				overlay.pressed(true)
			}
			return nil
		}
		err := sendMouse(0x4)
		if overlay != nil {
			overlay.pressed(false)
		}
		return err
	})
}

func sendKeyboard(vk, scan uint16, flags uint32) error {
	size := 28
	if unsafe.Sizeof(uintptr(0)) == 8 {
		size = 40
	}
	data := make([]byte, size)
	binary.LittleEndian.PutUint32(data, 1)
	offset := 4
	if size == 40 {
		offset = 8
	}
	binary.LittleEndian.PutUint16(data[offset:], vk)
	binary.LittleEndian.PutUint16(data[offset+2:], scan)
	binary.LittleEndian.PutUint32(data[offset+4:], flags)
	r, _, _ := sendInput.Call(1, uintptr(unsafe.Pointer(&data[0])), uintptr(size))
	if r != 1 {
		return errors.New("输入被系统拒绝，请检查是否处于UAC或高权限窗口")
	}
	return nil
}
func sendMouse(flags uint32) error {
	size := 28
	if unsafe.Sizeof(uintptr(0)) == 8 {
		size = 40
	}
	data := make([]byte, size)
	offset := 4
	if size == 40 {
		offset = 8
	}
	binary.LittleEndian.PutUint32(data[offset+12:], flags)
	r, _, _ := sendInput.Call(1, uintptr(unsafe.Pointer(&data[0])), uintptr(size))
	if r != 1 {
		return errors.New("鼠标输入被系统拒绝")
	}
	return nil
}
func (NativePlatform) Desktop(ctx context.Context, action string, raw json.RawMessage) (any, error) {
	if action == "desktop.session.end" {
		stopDesktopPointerSession()
		return map[string]any{"completed": true}, nil
	}
	if !desktopReady() {
		return nil, errors.New("桌面已锁定或处于安全桌面")
	}
	var p struct {
		X, Y     int
		ToX, ToY int
		Text     string   `json:"text"`
		Keys     []string `json:"keys"`
	}
	if json.Unmarshal(raw, &p) != nil {
		return nil, errors.New("桌面参数无效")
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	switch action {
	case "desktop.session.start":
		if err := startDesktopPointerSession(); err != nil {
			return nil, err
		}
		if err := ctx.Err(); err != nil {
			stopDesktopPointerSession()
			return nil, err
		}
	case "desktop.move", "desktop.click", "desktop.drag":
		if err := windowsPointer(ctx, action, pointerParams{X: p.X, Y: p.Y, ToX: p.ToX, ToY: p.ToY}); err != nil {
			return nil, err
		}
	case "desktop.type":
		if len(p.Text) > 8192 {
			return nil, errors.New("输入文本超出上限")
		}
		for _, c := range utf16.Encode([]rune(p.Text)) {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if err := sendKeyboard(0, c, 0x4); err != nil {
				return nil, err
			}
			if err := sendKeyboard(0, c, 0x4|0x2); err != nil {
				return nil, err
			}
		}
	case "desktop.key":
		codes, err := windowsDesktopKeys(p.Keys)
		if err != nil {
			return nil, err
		}
		defer func() {
			for i := len(codes) - 1; i >= 0; i-- {
				_ = sendKeyboard(codes[i], 0, 0x2)
			}
		}()
		for _, code := range codes {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if err := sendKeyboard(code, 0, 0); err != nil {
				return nil, err
			}
		}
	default:
		return nil, errors.New("不支持的桌面动作")
	}
	return map[string]any{"completed": true}, nil
}

func screenBounds() map[string]int {
	result := map[string]int{}
	for name, index := range map[string]uintptr{"x": 76, "y": 77, "width": 78, "height": 79} {
		value, _, _ := getSystemMetrics.Call(index)
		result[name] = int(int32(value))
	}
	return result
}

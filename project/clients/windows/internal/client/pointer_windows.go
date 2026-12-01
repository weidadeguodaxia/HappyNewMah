//go:build windows

package client

import (
	"errors"
	"sync"
	"syscall"
	"unsafe"
)

var pointerClassOnce sync.Once
var pointerClassErr error
var pointerInstance uintptr
var pointerClassName, _ = syscall.UTF16PtrFromString("HappyNewMahRemotePointer")
var pointerWindowProc = syscall.NewCallback(drawPointerWindow)
var pointerCreateWindow = user32.NewProc("CreateWindowExW")
var pointerDestroyWindow = user32.NewProc("DestroyWindow")
var pointerSetWindowPos = user32.NewProc("SetWindowPos")
var pointerUpdateWindow = user32.NewProc("UpdateWindow")
var pointerInvalidate = user32.NewProc("InvalidateRect")
var pointerSetData = user32.NewProc("SetWindowLongPtrW")
var pointerGetData = user32.NewProc("GetWindowLongPtrW")

type pointerWindowClass struct {
	Style                              uint32
	Proc                               uintptr
	ClassExtra, WindowExtra            int32
	Instance, Icon, Cursor, Background uintptr
	Menu, Class                        *uint16
}

func drawPointerWindow(window, message, wparam, lparam uintptr) uintptr {
	if message == 0x0084 { // WM_NCHITTEST: never intercept local input.
		return ^uintptr(0) // HTTRANSPARENT (-1)
	}
	if message != 0x000F { // WM_PAINT
		result, _, _ := user32.NewProc("DefWindowProcW").Call(window, message, wparam, lparam)
		return result
	}
	var paint struct {
		DC                 uintptr
		Erase              int32
		Rect               [4]int32
		Restore, IncUpdate int32
		Reserved           [32]byte
	}
	dc, _, _ := user32.NewProc("BeginPaint").Call(window, uintptr(unsafe.Pointer(&paint)))
	defer user32.NewProc("EndPaint").Call(window, uintptr(unsafe.Pointer(&paint)))
	background, _, _ := gdi32.NewProc("CreateSolidBrush").Call(0xFF00FF)
	defer deleteObject.Call(background)
	rect := [4]int32{0, 0, 72, 50}
	user32.NewProc("FillRect").Call(dc, uintptr(unsafe.Pointer(&rect)), background)
	pressed, _, _ := pointerGetData.Call(window, ^uintptr(20)) // GWLP_USERDATA (-21)
	haloColor := uintptr(0xFFF4ED)                             // #edf4ff; darker while pressed.
	badgeColor := uintptr(0x35251B)                            // #1b2535
	if pressed != 0 {
		haloColor, badgeColor = 0xEB6325, 0xEB6325 // #2563eb
	}
	stockPen, _, _ := gdi32.NewProc("GetStockObject").Call(8) // NULL_PEN
	previousPen, _, _ := selectObject.Call(dc, stockPen)
	halo, _, _ := gdi32.NewProc("CreateSolidBrush").Call(haloColor)
	previousBrush, _, _ := selectObject.Call(dc, halo)
	gdi32.NewProc("Ellipse").Call(dc, 1, 1, 25, 25)
	selectObject.Call(dc, previousBrush)
	deleteObject.Call(halo)
	badge, _, _ := gdi32.NewProc("CreateSolidBrush").Call(badgeColor)
	selectObject.Call(dc, badge)
	gdi32.NewProc("RoundRect").Call(dc, 36, 5, 68, 27, 10, 10)
	selectObject.Call(dc, previousBrush)
	deleteObject.Call(badge)
	// Original blue arrow with a white outline. Its tip is exactly (12,12),
	// the same point used to position the real cursor and input events.
	arrow, _, _ := gdi32.NewProc("CreateSolidBrush").Call(0xEB6325)
	whitePen, _, _ := gdi32.NewProc("CreatePen").Call(0, 2, 0xFFFFFF)
	selectObject.Call(dc, arrow)
	selectObject.Call(dc, whitePen)
	points := [...]struct{ X, Y int32 }{{12, 12}, {12, 37}, {18, 31}, {24, 43}, {29, 41}, {23, 29}, {34, 29}}
	gdi32.NewProc("Polygon").Call(dc, uintptr(unsafe.Pointer(&points[0])), uintptr(len(points)))
	selectObject.Call(dc, previousBrush)
	selectObject.Call(dc, previousPen)
	deleteObject.Call(arrow)
	deleteObject.Call(whitePen)
	gdi32.NewProc("SetBkMode").Call(dc, 1) // TRANSPARENT
	gdi32.NewProc("SetTextColor").Call(dc, 0xFFFFFF)
	label, _ := syscall.UTF16PtrFromString("AI")
	labelRect := [4]int32{36, 5, 68, 27}
	user32.NewProc("DrawTextW").Call(dc, uintptr(unsafe.Pointer(label)), 2, uintptr(unsafe.Pointer(&labelRect)), 0x25) // centered, single line
	return 0
}

type pointerOverlay struct{ window uintptr }

func newPointerOverlay(x, y int) (*pointerOverlay, error) {
	pointerClassOnce.Do(func() {
		pointerInstance, _, _ = syscall.NewLazyDLL("kernel32.dll").NewProc("GetModuleHandleW").Call(0)
		class := pointerWindowClass{Proc: pointerWindowProc, Instance: pointerInstance, Class: pointerClassName}
		if atom, _, _ := user32.NewProc("RegisterClassW").Call(uintptr(unsafe.Pointer(&class))); atom == 0 {
			pointerClassErr = errors.New("无法创建操作指针")
		}
	})
	if pointerClassErr != nil {
		return nil, pointerClassErr
	}
	// Layered, click-through, tool window, no activation. Never steal focus.
	window, _, _ := pointerCreateWindow.Call(0x080800A0, uintptr(unsafe.Pointer(pointerClassName)), 0, 0x80000000, 0, 0, 72, 50, 0, 0, pointerInstance, 0)
	if window == 0 {
		return nil, errors.New("无法显示操作指针")
	}
	overlay := &pointerOverlay{window: window}
	if ok, _, _ := user32.NewProc("SetLayeredWindowAttributes").Call(window, 0xFF00FF, 255, 1); ok == 0 {
		overlay.close()
		return nil, errors.New("无法设置操作指针透明背景")
	}
	overlay.move(x, y)
	return overlay, nil
}

func (o *pointerOverlay) move(x, y int) {
	pointerSetWindowPos.Call(o.window, ^uintptr(0), uintptr(int32(x-12)), uintptr(int32(y-12)), 72, 50, 0x0050) // TOPMOST, NOACTIVATE, SHOWWINDOW
	pointerUpdateWindow.Call(o.window)
}

func (o *pointerOverlay) pressed(down bool) {
	value := uintptr(0)
	if down {
		value = 1
	}
	pointerSetData.Call(o.window, ^uintptr(20), value)
	pointerInvalidate.Call(o.window, 0, 0)
	pointerUpdateWindow.Call(o.window)
}

func (o *pointerOverlay) close() { pointerDestroyWindow.Call(o.window) }

//go:build windows

package client

import (
	"context"
	"runtime"
	"slices"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

var windowsControlGlow controlGlow
var glowClassOnce sync.Once
var glowClassAtom uintptr
var glowInstance uintptr
var glowClassName, _ = syscall.UTF16PtrFromString("HappyNewMahControlGlow")
var glowProc = syscall.NewCallback(glowWindowProc)
var glowEnumProc = syscall.NewCallback(glowMonitorProc)
var glowUpdateLayered = user32.NewProc("UpdateLayeredWindow")
var glowPeekMessage = user32.NewProc("PeekMessageW")
var glowDispatchMessage = user32.NewProc("DispatchMessageW")
var glowDefWindowProc = user32.NewProc("DefWindowProcW")
var glowMonitorDPI = syscall.NewLazyDLL("shcore.dll").NewProc("GetDpiForMonitor")

func (NativePlatform) BeginControlActivity(ctx context.Context) func() {
	return windowsControlGlow.begin(ctx, time.Now(), runWindowsControlGlow)
}

func (NativePlatform) StopControlActivity() { windowsControlGlow.reset() }

func glowWindowProc(window, message, wparam, lparam uintptr) uintptr {
	switch message {
	case 0x0084: // WM_NCHITTEST / HTTRANSPARENT
		return ^uintptr(0)
	case 0x0021: // WM_MOUSEACTIVATE / MA_NOACTIVATE
		return 3
	}
	result, _, _ := glowDefWindowProc.Call(window, message, wparam, lparam)
	return result
}

type glowMonitor struct {
	Rect [4]int32
	DPI  uint32
}

func glowMonitorProc(monitor, dc, rect, data uintptr) uintptr {
	monitors := (*[]glowMonitor)(unsafe.Pointer(data))
	if len(*monitors) >= 16 {
		return 0
	}
	m := glowMonitor{Rect: *(*[4]int32)(unsafe.Pointer(rect)), DPI: 96}
	if glowMonitorDPI.Find() == nil {
		var x, y uint32
		if result, _, _ := glowMonitorDPI.Call(monitor, 0, uintptr(unsafe.Pointer(&x)), uintptr(unsafe.Pointer(&y))); result == 0 && x >= 96 && x <= 384 {
			m.DPI = x
		}
	}
	*monitors = append(*monitors, m)
	return 1
}

func glowMonitors() []glowMonitor {
	var monitors []glowMonitor
	user32.NewProc("EnumDisplayMonitors").Call(0, 0, glowEnumProc, uintptr(unsafe.Pointer(&monitors)))
	return monitors
}

// Four narrow DIBs per monitor keep memory and repaint work proportional to the
// perimeter, including negative monitor coordinates. There is no fullscreen DIB.
type glowStrip struct {
	window, dc, bitmap, previous uintptr
	pixels                       []byte
	x, y, width, height          int
	left, top, screenW, screenH  int
	thickness                    int
}

func newGlowStrip(m glowMonitor, x, y, width, height, thickness int) *glowStrip {
	if width <= 0 || height <= 0 || width > 32768 || height > 32768 {
		return nil
	}
	s := &glowStrip{x: x, y: y, width: width, height: height, left: int(m.Rect[0]), top: int(m.Rect[1]), screenW: int(m.Rect[2] - m.Rect[0]), screenH: int(m.Rect[3] - m.Rect[1]), thickness: thickness}
	s.window, _, _ = pointerCreateWindow.Call(0x080800A0, uintptr(unsafe.Pointer(glowClassName)), 0, 0x80000000,
		uintptr(int32(x)), uintptr(int32(y)), uintptr(width), uintptr(height), 0, 0, glowInstance, 0)
	if s.window == 0 {
		return nil
	}
	// Best effort on Windows 10 2004+: keep decorative light out of captures.
	// Earlier Windows versions may ignore this; input remains unaffected.
	user32.NewProc("SetWindowDisplayAffinity").Call(s.window, 0x11) // WDA_EXCLUDEFROMCAPTURE
	s.dc, _, _ = createCompatibleDC.Call(0)
	if s.dc == 0 {
		s.close()
		return nil
	}
	info := struct {
		Size                   uint32
		Width, Height          int32
		Planes, BitCount       uint16
		Compression, SizeImage uint32
		XPels, YPels           int32
		ClrUsed, ClrImportant  uint32
	}{Size: 40, Width: int32(width), Height: -int32(height), Planes: 1, BitCount: 32}
	var bits unsafe.Pointer
	s.bitmap, _, _ = createDIBSection.Call(s.dc, uintptr(unsafe.Pointer(&info)), 0, uintptr(unsafe.Pointer(&bits)), 0, 0)
	if s.bitmap == 0 || bits == nil {
		s.close()
		return nil
	}
	s.previous, _, _ = selectObject.Call(s.dc, s.bitmap)
	if s.previous == 0 || s.previous == ^uintptr(0) {
		s.previous = 0
		s.close()
		return nil
	}
	s.pixels = unsafe.Slice((*byte)(bits), width*height*4)
	return s
}

func (s *glowStrip) draw(seconds, opacity float64) bool {
	paintGlowPixels(s.pixels, s.width, s.height, s.x-s.left, s.y-s.top, s.screenW, s.screenH, s.thickness, seconds)
	destination := [2]int32{int32(s.x), int32(s.y)}
	size := [2]int32{int32(s.width), int32(s.height)}
	source := [2]int32{}
	blend := [4]byte{0, 0, byte(opacity * 255), 1} // AC_SRC_OVER, AC_SRC_ALPHA
	ok, _, _ := glowUpdateLayered.Call(s.window, 0, uintptr(unsafe.Pointer(&destination)), uintptr(unsafe.Pointer(&size)), s.dc,
		uintptr(unsafe.Pointer(&source)), 0, uintptr(unsafe.Pointer(&blend)), 2)
	if ok == 0 {
		return false
	}
	pointerSetWindowPos.Call(s.window, ^uintptr(0), 0, 0, 0, 0, 0x0053) // topmost, no move/size/activate, show
	return true
}

func (s *glowStrip) close() {
	if s.window != 0 {
		pointerDestroyWindow.Call(s.window)
	}
	if s.previous != 0 {
		selectObject.Call(s.dc, s.previous)
	}
	if s.bitmap != 0 {
		deleteObject.Call(s.bitmap)
	}
	if s.dc != 0 {
		deleteDC.Call(s.dc)
	}
}

func runWindowsControlGlow() {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	// Use physical coordinates on this render thread without changing the main
	// window's existing DPI behavior. Older Windows falls back to process awareness.
	if proc := user32.NewProc("SetThreadDpiAwarenessContext"); proc.Find() == nil {
		old, _, _ := proc.Call(^uintptr(3)) // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 (-4)
		if old != 0 {
			defer proc.Call(old)
		}
	}
	glowClassOnce.Do(func() {
		glowInstance, _, _ = syscall.NewLazyDLL("kernel32.dll").NewProc("GetModuleHandleW").Call(0)
		class := pointerWindowClass{Proc: glowProc, Instance: glowInstance, Class: glowClassName}
		glowClassAtom, _, _ = user32.NewProc("RegisterClassW").Call(uintptr(unsafe.Pointer(&class)))
	})
	var strips []*glowStrip
	closeStrips := func() {
		for _, s := range strips {
			s.close()
		}
		strips = nil
	}
	defer closeStrips()
	var monitors []glowMonitor
	var checked time.Time
	started := time.Now()
	ticker := time.NewTicker(time.Second / 30)
	defer ticker.Stop()
	for {
		now := time.Now()
		opacity, alive := windowsControlGlow.frame(now)
		if !alive {
			return
		}
		if now.Sub(checked) >= 250*time.Millisecond {
			checked = now
			if glowClassAtom == 0 || !desktopReady() {
				windowsControlGlow.reset()
				continue
			}
			current := glowMonitors()
			if !slices.Equal(current, monitors) {
				closeStrips()
				monitors = current
			buildMonitors:
				for _, m := range monitors {
					l, t, r, b := int(m.Rect[0]), int(m.Rect[1]), int(m.Rect[2]), int(m.Rect[3])
					n := min(64, 28*int(m.DPI)/96, (r-l)/2, (b-t)/2)
					for _, rect := range [][4]int{{l, t, r - l, n}, {l, b - n, r - l, n}, {l, t + n, n, b - t - 2*n}, {r - n, t + n, n, b - t - 2*n}} {
						s := newGlowStrip(m, rect[0], rect[1], rect[2], rect[3], n)
						if s == nil {
							windowsControlGlow.reset()
							closeStrips()
							monitors = nil
							break buildMonitors
						}
						strips = append(strips, s)
					}
				}
			}
		}
		for _, s := range strips {
			if !s.draw(now.Sub(started).Seconds(), opacity) {
				windowsControlGlow.reset()
				closeStrips()
				monitors = nil
				break
			}
		}
		// Keep the owning GUI thread responsive to display/session/window messages.
		var message struct {
			Window         uintptr
			Message        uint32
			WParam, LParam uintptr
			Time           uint32
			Point          [2]int32
			Private        uint32
		}
		for {
			ok, _, _ := glowPeekMessage.Call(uintptr(unsafe.Pointer(&message)), 0, 0, 0, 1)
			if ok == 0 {
				break
			}
			glowDispatchMessage.Call(uintptr(unsafe.Pointer(&message)))
		}
		<-ticker.C
	}
}

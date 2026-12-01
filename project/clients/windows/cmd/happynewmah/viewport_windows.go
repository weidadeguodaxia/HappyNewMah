package main

import "unsafe"

var (
	workArea      = user32.NewProc("SystemParametersInfoW")
	adjustRect    = user32.NewProc("AdjustWindowRectEx")
	getClientRect = user32.NewProc("GetClientRect")
	setScrollInfo = user32.NewProc("SetScrollInfo")
	setWindowPos  = user32.NewProc("SetWindowPos")
	getFocus      = user32.NewProc("GetFocus")
)

const mainStyle = 0x00CF0000 // WS_OVERLAPPEDWINDOW

type rect struct{ left, top, right, bottom int32 }

func initialWindow() (x, y, width, height int) {
	frame := rect{right: documentWidth, bottom: documentHeight}
	adjustRect.Call(uintptr(unsafe.Pointer(&frame)), mainStyle, 0, 0)
	width, height = int(frame.right-frame.left), int(frame.bottom-frame.top)
	var area rect
	if ok, _, _ := workArea.Call(0x0030, 0, uintptr(unsafe.Pointer(&area)), 0); ok != 0 { // SPI_GETWORKAREA excludes the taskbar
		w, h := int(area.right-area.left), int(area.bottom-area.top)
		barW, _, _ := systemMetric.Call(2)
		barH, _, _ := systemMetric.Call(3)
		x, y, width, height = fitWindow(width, height, w, h, int(barW), int(barH))
		return int(area.left) + x, int(area.top) + y, width, height
	}
	return 0, 0, width, height
}

type placedControl struct {
	handle     uintptr
	x, y, w, h int
}
type viewport struct {
	controls     []placedControl
	offset, page [2]int
	wheel        int
	sizing       bool
}
type scrollInfo struct {
	size, mask uint32
	min, max   int32
	page       uint32
	pos, track int32
}

func extent(axis int) int {
	if axis == 0 {
		return documentWidth
	}
	return documentHeight
}

func (v *viewport) resize(window uintptr) {
	if v.sizing {
		return
	}
	v.sizing = true
	defer func() { v.sizing = false }()
	// Start with no bars: each visible bar reduces the space available to the other.
	var r rect
	getClientRect.Call(window, uintptr(unsafe.Pointer(&r)))
	style, _, _ := getStyle.Call(window, ^uintptr(15)) // GWL_STYLE = -16
	w, h := int(r.right), int(r.bottom)
	barW, _, _ := systemMetric.Call(2) // SM_CXVSCROLL
	barH, _, _ := systemMetric.Call(3) // SM_CYHSCROLL
	if style&0x00200000 != 0 {
		w += int(barW)
	}
	if style&0x00100000 != 0 {
		h += int(barH)
	}
	v.page = pageSize(w, h, int(barW), int(barH))
	for axis := 0; axis < 2; axis++ {
		v.sync(window, axis, v.offset[axis])
	}
	v.place()
}

var getStyle = user32.NewProc("GetWindowLongW")
var systemMetric = user32.NewProc("GetSystemMetrics")

func (v *viewport) sync(window uintptr, axis, value int) {
	v.offset[axis] = max(0, min(value, extent(axis)-v.page[axis]))
	info := scrollInfo{mask: 7, max: int32(extent(axis) - 1), page: uint32(v.page[axis]), pos: int32(v.offset[axis])}
	info.size = uint32(unsafe.Sizeof(info))
	setScrollInfo.Call(window, uintptr(axis), uintptr(unsafe.Pointer(&info)), 1)
}
func (v *viewport) place() {
	for _, c := range v.controls {
		setWindowPos.Call(c.handle, 0, uintptr(c.x-v.offset[0]), uintptr(c.y-v.offset[1]), 0, 0, 0x0015) // NOSIZE | NOZORDER | NOACTIVATE
	}
}
func (v *viewport) move(window uintptr, axis, value int) {
	if v.page[axis] == 0 || v.offset[axis] == max(0, min(value, extent(axis)-v.page[axis])) {
		return
	}
	v.sync(window, axis, value)
	v.place()
}
func (v *viewport) scroll(window uintptr, axis, command, thumb int) {
	value := v.offset[axis]
	switch command {
	case 0:
		value -= 24
	case 1:
		value += 24
	case 2:
		value -= v.page[axis]
	case 3:
		value += v.page[axis]
	case 4, 5:
		value = thumb
	case 6:
		value = 0
	case 7:
		value = extent(axis)
	default:
		return
	}
	v.move(window, axis, value)
}
func (v *viewport) reveal(window, handle uintptr) {
	for _, c := range v.controls {
		if c.handle != handle {
			continue
		}
		h := c.h
		if handle == ui.route || handle == ui.enabled {
			h = 28
		} // Combo height includes the closed drop-down list.
		for axis, bounds := range [2][2]int{{c.x, c.x + c.w}, {c.y, c.y + h}} {
			if bounds[0] < v.offset[axis] {
				v.move(window, axis, bounds[0]-8)
			} else if bounds[1] > v.offset[axis]+v.page[axis] {
				v.move(window, axis, bounds[1]+8-v.page[axis])
			}
		}
		return
	}
}

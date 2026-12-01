package client

import (
	"errors"
	"strings"
)

func windowsDesktopKeys(names []string) ([]uint16, error) {
	if len(names) < 1 || len(names) > 4 {
		return nil, errors.New("快捷键须为1至4个按键")
	}
	keys := map[string]uint16{"WIN": 0x5B, "WINDOWS": 0x5B, "META": 0x5B, "CTRL": 0x11, "ALT": 0x12, "SHIFT": 0x10, "ENTER": 0x0D, "TAB": 0x09, "ESC": 0x1B, "ESCAPE": 0x1B, "BACKSPACE": 0x08, "DELETE": 0x2E, "SPACE": 0x20, "UP": 0x26, "DOWN": 0x28, "LEFT": 0x25, "RIGHT": 0x27, "HOME": 0x24, "END": 0x23, "PAGEUP": 0x21, "PAGEDOWN": 0x22}
	var codes []uint16
	for _, value := range names {
		name := strings.ToUpper(value)
		code := keys[name]
		if len(name) == 1 && ((name[0] >= 'A' && name[0] <= 'Z') || (name[0] >= '0' && name[0] <= '9')) {
			code = uint16(name[0])
		}
		if code == 0 {
			return nil, errors.New("不支持此快捷键")
		}
		codes = append(codes, code)
	}
	return codes, nil
}

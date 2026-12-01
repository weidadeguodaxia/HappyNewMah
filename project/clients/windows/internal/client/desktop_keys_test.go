package client

import (
	"reflect"
	"testing"
)

func TestWindowsDesktopKeysAcceptsWinRAndCaseInsensitiveAliases(t *testing.T) {
	for _, names := range [][]string{{"WIN", "r"}, {"win", "R"}, {"Windows", "r"}, {"meta", "R"}} {
		codes, err := windowsDesktopKeys(names)
		if err != nil || !reflect.DeepEqual(codes, []uint16{0x5B, 0x52}) {
			t.Fatal(names, codes, err)
		}
	}
	if codes, err := windowsDesktopKeys([]string{"ctrl", "shift", "a"}); err != nil || !reflect.DeepEqual(codes, []uint16{0x11, 0x10, 0x41}) {
		t.Fatal(codes, err)
	}
	for _, names := range [][]string{nil, {"WIN", "run"}, {"WIN", " r "}, {"CTRL", "ALT", "SHIFT", "WIN", "R"}, {"F99"}} {
		if _, err := windowsDesktopKeys(names); err == nil {
			t.Fatal("invalid key chord accepted", names)
		}
	}
}

package client

import (
	"strings"
	"testing"
)

func TestWindowsPermissionRuleSyntax(t *testing.T) {
	for _, path := range []string{`C:\`, `z:\未挂载\以后创建`, `X:\.settings\a~name`, `C:\foo bar\file.txt`} {
		if !validWindowsPermissionRule(path) {
			t.Errorf("rejected canonical %q", path)
		}
	}
	for _, path := range []string{"", `C:`, `C:file`, `\root`, `1:\`, `//host/share`, `\\server\share`, `\\?\C:\x`, `\\.\pipe\x`, `C:/foo`, `C:\a\\b`, `C:\a\`, `C:\.\a`, `C:\a\..\b`, `C:\x `, `C:\a.\b`, `C:\ foo`, `C:\NUL.txt`, `C:\COM0`, `C:\LPT².log`, `C:\cOnIn$.txt`, `C:\CLOCK$`, `C:\CONıN$.txt`, `C:\PRN .txt`, `C:\LONGNA~1\x`, `C:\x:y`, `C:\x*`, `C:\x?`, `C:\bad|name`, "C:\\a\u0085b", "C:\\" + strings.Repeat("中", 683), "C:\\\xff"} {
		if validWindowsPermissionRule(path) {
			t.Errorf("accepted noncanonical %q", path)
		}
	}
}

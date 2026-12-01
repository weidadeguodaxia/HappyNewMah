package client

import (
	"strings"
	"testing"
)

func TestMacPointerDiagnosticsOnlyReportKnownPermissionFailures(t *testing.T) {
	for _, item := range []struct{ stderr, want string }{
		{"HNM_POINTER_FAILURE:mouse-permission\n", "macOS 未允许鼠标控制"},
		{"HNM_POINTER_FAILURE:input-check\n/private/user.js: TypeError", "鼠标权限检测阶段异常"},
		{"HNM_POINTER_FAILURE:overlay-create\n/private/user.js: TypeError", "指针窗口创建阶段异常"},
		{"/private/user.js: unexpected failure", "尚未确认原因"},
		{"HNM_POINTER_FAILURE:unknown-stage\n", "尚未确认原因"},
	} {
		got := macPointerSessionError(item.stderr).Error()
		if !strings.Contains(got, item.want) || strings.Contains(got, "/private/") || strings.Contains(got, "TypeError") {
			t.Fatalf("unsafe or inaccurate diagnostic: %s", got)
		}
	}
}

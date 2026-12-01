package client

import (
	"errors"
	"strings"
)

func macPointerSessionError(diagnostic string) error {
	// Never expose script stderr: it can contain local paths or other private data.
	if strings.Contains(diagnostic, "HNM_POINTER_FAILURE:mouse-permission\n") {
		return errors.New("macOS 未允许鼠标控制，请在客户端“权限检查与设置”开启辅助功能/鼠标控制权限后重新检测")
	}
	for _, stage := range []struct{ code, label string }{
		{"input-check", "鼠标权限检测"}, {"display", "显示器信息读取"},
		{"overlay-create", "指针窗口创建"}, {"overlay-show", "指针窗口显示"},
		{"ready-write", "启动状态写入"}, {"follow", "指针跟随"},
	} {
		if strings.Contains(diagnostic, "HNM_POINTER_FAILURE:"+stage.code+"\n") {
			return errors.New("受控鼠标提示启动失败（" + stage.label + "阶段异常），请在客户端运行“权限检查与设置”；若权限均已允许，请反馈此错误")
		}
	}
	return errors.New("受控鼠标提示程序异常退出，尚未确认原因；请在客户端运行“权限检查与设置”，若权限均已允许，请反馈此错误")
}

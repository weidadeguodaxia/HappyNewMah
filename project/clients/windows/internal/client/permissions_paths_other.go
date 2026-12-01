//go:build !windows && !darwin && (!linux || !hnm_ubuntu || (!amd64 && !arm64))

package client

import (
	"context"
	"errors"
)

var errPermissionPlatform = errors.New("此客户端不支持受限文件操作或目录选择")

func browsePermissionDirectories(string) (map[string]any, error) { return nil, errPermissionPlatform }
func checkPermissionFile(*devicePermissions, string, map[string]any) error {
	return errPermissionPlatform
}
func executePermissionFile(context.Context, *devicePermissions, Command) (any, error) {
	return nil, errPermissionPlatform
}

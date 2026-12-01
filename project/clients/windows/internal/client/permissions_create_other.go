//go:build !windows && !darwin && (!linux || !hnm_ubuntu || (!amd64 && !arm64))

package client

import "context"

func permissionCreate(context.Context, *devicePermissions, string, string, bool) (any, error) {
	return nil, errPermissionPlatform
}

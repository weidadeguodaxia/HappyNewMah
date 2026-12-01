//go:build !windows && !darwin

package client

func closeOwnedWindowsTree(int) error { return nil }

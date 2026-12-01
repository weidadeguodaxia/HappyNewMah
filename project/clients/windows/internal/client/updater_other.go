//go:build !windows && !darwin

package client

import (
	"context"
	"errors"
	"path/filepath"
)

func updateWorkRoot(path string) string { return filepath.Dir(path) }
func updateCandidateName() string       { return "candidate.exe" }

func safeUpdatePath(string) error { return errors.New("在线更新仅支持 Windows") }
func startUpdateHelper(context.Context, string, string, UpdateEnvelope, string) error {
	return errors.New("在线更新仅支持 Windows")
}

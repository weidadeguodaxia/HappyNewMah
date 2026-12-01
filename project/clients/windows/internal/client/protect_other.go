//go:build !windows && !darwin && !hnm_ubuntu

package client

import (
	"errors"
	"os"
)

// Linux is only a protocol/unit-test host. This code is absent from the Windows EXE.
func seal(b []byte) ([]byte, error) { return append([]byte("PROTOCOL-TEST-ONLY\x00"), b...), nil }
func unseal(b []byte) ([]byte, error) {
	const prefix = "PROTOCOL-TEST-ONLY\x00"
	if len(b) < len(prefix) || string(b[:len(prefix)]) != prefix {
		return nil, errors.New("not a test journal")
	}
	return b[len(prefix):], nil
}
func replaceFile(src, dst string) error { return os.Rename(src, dst) }

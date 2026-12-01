//go:build linux && hnm_ubuntu

package client

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

var ubuntuCipher cipher.AEAD

// A fresh random reference is created only on first setup. A locked keyring,
// failed lookup or damaged reference must never replace an existing key.
func InitUbuntuStorage(ctx context.Context, root string) error {
	ctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	ref := filepath.Join(root, "keyring-ref")
	id, err := os.ReadFile(ref)
	var key []byte
	const service = "xyz.hnm.device.ubuntu"
	if os.IsNotExist(err) {
		for _, f := range []string{"credentials.bin", "journal.bin"} {
			if _, err = os.Lstat(filepath.Join(root, f)); !os.IsNotExist(err) {
				return errors.New("已有加密记录缺少密钥引用")
			}
		}
		id = []byte(hex.EncodeToString(randomBytes(16)))
		key = randomBytes(32)
		cmd := exec.CommandContext(ctx, "/usr/bin/secret-tool", "store", "--label=HappyNewMah 电脑连接器", "service", service, "id", string(id))
		cmd.Stdin = strings.NewReader(base64.StdEncoding.EncodeToString(key))
		if err = cmd.Run(); err != nil {
			return errors.New("请解锁桌面密钥环后重试")
		}
		if err = os.WriteFile(ref, id, 0600); err != nil {
			return err
		}
	} else if err != nil {
		return err
	} else {
		if raw, err := hex.DecodeString(string(id)); err != nil || len(raw) != 16 {
			return errors.New("本机密钥引用无效")
		}
		out, err := exec.CommandContext(ctx, "/usr/bin/secret-tool", "lookup", "service", service, "id", string(id)).Output()
		if err != nil {
			return errors.New("无法读取桌面密钥环，请解锁后重试")
		}
		key, err = base64.StdEncoding.DecodeString(strings.TrimSpace(string(out)))
		if err != nil || len(key) != 32 {
			return errors.New("密钥环内容无效")
		}
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return err
	}
	ubuntuCipher, err = cipher.NewGCMWithRandomNonce(block)
	return err
}
func randomBytes(n int) []byte { b := make([]byte, n); rand.Read(b); return b }
func seal(b []byte) ([]byte, error) {
	if ubuntuCipher == nil {
		return nil, errors.New("密钥环尚未就绪")
	}
	return ubuntuCipher.Seal(nil, nil, b, nil), nil
}
func unseal(b []byte) ([]byte, error) {
	if ubuntuCipher == nil {
		return nil, errors.New("密钥环尚未就绪")
	}
	return ubuntuCipher.Open(nil, nil, b, nil)
}
func replaceFile(src, dst string) error { return os.Rename(src, dst) }

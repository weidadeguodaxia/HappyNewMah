//go:build darwin

package client

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"errors"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"time"
)

var keychainMu sync.Mutex
var keychainKey []byte

const keychainService = "xyz.hnm.happynewmah.device-client.storage"

func storageKey() ([]byte, error) {
	keychainMu.Lock()
	defer keychainMu.Unlock()
	if len(keychainKey) == 32 {
		return keychainKey, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	key, err := loadMacKeychainKey(ctx, runMacSecurity, strconv.Itoa(os.Getuid()), keychainService)
	if err != nil {
		return nil, err
	} // Do not cache transient denials or a locked keychain.
	keychainKey = key
	return keychainKey, nil
}

func runMacSecurity(ctx context.Context, input string, args ...string) ([]byte, error) {
	command := exec.CommandContext(ctx, "/usr/bin/security", args...)
	if input != "" {
		command.Stdin = strings.NewReader(input)
	}
	return command.Output()
}

func storageCipher() (cipher.AEAD, error) {
	key, err := storageKey()
	if err != nil {
		return nil, err
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	return cipher.NewGCM(block)
}

var macStorageHeader = []byte("HNM-MAC-KEYCHAIN-1\x00")

func seal(raw []byte) ([]byte, error) {
	aead, err := storageCipher()
	if err != nil {
		return nil, err
	}
	nonce := make([]byte, aead.NonceSize())
	if _, err = rand.Read(nonce); err != nil {
		return nil, err
	}
	result := append(append([]byte{}, macStorageHeader...), nonce...)
	return aead.Seal(result, nonce, raw, macStorageHeader), nil
}

func unseal(raw []byte) ([]byte, error) {
	aead, err := storageCipher()
	if err != nil {
		return nil, err
	}
	offset := len(macStorageHeader)
	if len(raw) < offset+aead.NonceSize()+aead.Overhead() || !bytes.HasPrefix(raw, macStorageHeader) {
		return nil, errors.New("macOS 加密数据格式无效")
	}
	return aead.Open(nil, raw[offset:offset+aead.NonceSize()], raw[offset+aead.NonceSize():], macStorageHeader)
}

func replaceFile(src, dst string) error { return os.Rename(src, dst) }

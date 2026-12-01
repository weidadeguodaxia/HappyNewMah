package client

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"strings"
)

// stdin carries secrets; arguments, returned errors and logs must never include them.
type macSecurityRunner func(context.Context, string, ...string) ([]byte, error)

func macSecurityExit(err error) int {
	var exit interface{ ExitCode() int }
	if errors.As(err, &exit) {
		return exit.ExitCode()
	}
	return -1
}

func macKeychainFailure(ctx context.Context, stage string, err error) error {
	if ctx.Err() != nil {
		return fmt.Errorf("%s：钥匙串操作超时或取消，请解锁登录钥匙串后重试", stage)
	}
	if macSecurityExit(err) == 36 {
		return fmt.Errorf("%s：系统不允许钥匙串交互，请在本机解锁登录钥匙串后重试", stage)
	}
	return fmt.Errorf("%s（系统状态 %d），请检查登录钥匙串授权后重试", stage, macSecurityExit(err))
}

func loadMacKeychainKey(ctx context.Context, run macSecurityRunner, account, service string) ([]byte, error) {
	read := func() ([]byte, error) {
		return run(ctx, "", "find-generic-password", "-a", account, "-s", service, "-w")
	}
	raw, err := read()
	if err != nil {
		// errSecItemNotFound (-25300) is returned modulo 256 by security.
		if macSecurityExit(err) != 44 {
			return nil, macKeychainFailure(ctx, "无法访问登录钥匙串", err)
		}
		key := make([]byte, 32)
		if _, err = rand.Read(key); err != nil {
			return nil, errors.New("无法生成本机加密密钥")
		}
		encoded := hex.EncodeToString(key)
		// security -i exits on EOF. It has no 'quit' command: appending one
		// changes a successful add into exit 1 and used to poison sync.Once.
		_, err = run(ctx, "add-generic-password -a "+account+" -s "+service+" -w "+encoded+"\n", "-i")
		duplicate := macSecurityExit(err) == 45 // errSecDuplicateItem (-25299)
		if err != nil && !duplicate {
			return nil, macKeychainFailure(ctx, "无法在登录钥匙串保存加密密钥", err)
		}
		raw, err = read()
		if err != nil {
			return nil, macKeychainFailure(ctx, "无法验证已保存的钥匙串密钥", err)
		}
		// A concurrently created item is authoritative. Never overwrite it.
		if !duplicate && strings.TrimSpace(string(raw)) != encoded {
			return nil, errors.New("钥匙串密钥保存验证失败，拒绝写入本机数据")
		}
	}
	key, err := hex.DecodeString(strings.TrimSpace(string(raw)))
	if err != nil || len(key) != 32 {
		return nil, errors.New("钥匙串加密密钥无效，请保留数据并联系管理员")
	}
	return key, nil
}

package client

import (
	"bytes"
	"context"
	"encoding/hex"
	"errors"
	"strings"
	"testing"
)

type macTestExit int

func (e macTestExit) Error() string { return "sensitive system output must not be displayed" }
func (e macTestExit) ExitCode() int { return int(e) }

func TestMacKeychainFirstUseEndsOnEOF(t *testing.T) {
	var persisted string
	calls := 0
	run := func(ctx context.Context, input string, args ...string) ([]byte, error) {
		calls++
		if args[0] == "find-generic-password" {
			if persisted == "" {
				return nil, macTestExit(44)
			}
			return []byte(persisted + "\n"), nil
		}
		if len(args) != 1 || args[0] != "-i" {
			t.Fatal("unexpected command arguments")
		}
		if strings.Count(input, "\n") != 1 || strings.Contains(input, "quit") {
			t.Fatal("security -i must terminate on EOF, not a quit command")
		}
		parts := strings.Fields(input)
		if len(parts) != 7 || parts[0] != "add-generic-password" || parts[2] != "501" || parts[4] != "test-service" || parts[5] != "-w" {
			t.Fatal("unexpected interactive creation command")
		}
		persisted = parts[6]
		return nil, nil
	}
	key, err := loadMacKeychainKey(context.Background(), run, "501", "test-service")
	if err != nil || len(key) != 32 || calls != 3 {
		t.Fatalf("first-use failed: calls=%d, err=%v", calls, err)
	}
	if hex.EncodeToString(key) != persisted {
		t.Fatal("did not use verified persisted key")
	}
	reloaded, err := loadMacKeychainKey(context.Background(), run, "501", "test-service")
	if err != nil || calls != 4 || !bytes.Equal(key, reloaded) {
		t.Fatal("existing key was replaced or not restored")
	}
}

func TestMacKeychainFailuresDoNotLeakOrOverwrite(t *testing.T) {
	for _, code := range []int{36, 51, 128} {
		calls := 0
		run := func(context.Context, string, ...string) ([]byte, error) { calls++; return nil, macTestExit(code) }
		_, err := loadMacKeychainKey(context.Background(), run, "501", "test-service")
		if err == nil || strings.Contains(err.Error(), "sensitive system output") || calls != 1 {
			t.Fatalf("failure %d leaked or attempted overwrite", code)
		}
	}
	calls := 0
	run := func(context.Context, string, ...string) ([]byte, error) {
		calls++
		if calls == 1 {
			return nil, macTestExit(44)
		}
		return nil, macTestExit(36)
	}
	if _, err := loadMacKeychainKey(context.Background(), run, "501", "test-service"); err == nil || calls != 2 {
		t.Fatal("creation failure accepted")
	}
}

func TestMacKeychainReadbackAndExistingDataValidation(t *testing.T) {
	for _, raw := range []string{"", "malformed", strings.Repeat("00", 31)} {
		run := func(context.Context, string, ...string) ([]byte, error) { return []byte(raw), nil }
		if _, err := loadMacKeychainKey(context.Background(), run, "501", "test-service"); err == nil {
			t.Fatal("malformed key accepted")
		}
	}
	calls := 0
	run := func(context.Context, string, ...string) ([]byte, error) {
		calls++
		if calls == 1 {
			return nil, macTestExit(44)
		}
		return []byte(strings.Repeat("00", 32)), nil
	}
	if _, err := loadMacKeychainKey(context.Background(), run, "501", "test-service"); err == nil {
		t.Fatal("mismatched readback accepted")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, err := loadMacKeychainKey(ctx, func(context.Context, string, ...string) ([]byte, error) { return nil, errors.New("secret context") }, "501", "test-service")
	if err == nil || strings.Contains(err.Error(), "secret context") {
		t.Fatal("cancellation error leaked")
	}
}

func TestMacKeychainConcurrentCreationUsesExistingKey(t *testing.T) {
	calls := 0
	run := func(context.Context, string, ...string) ([]byte, error) {
		calls++
		if calls == 1 {
			return nil, macTestExit(44)
		}
		if calls == 2 {
			return nil, macTestExit(45)
		}
		return []byte(strings.Repeat("ab", 32)), nil
	}
	key, err := loadMacKeychainKey(context.Background(), run, "501", "test-service")
	if err != nil || hex.EncodeToString(key) != strings.Repeat("ab", 32) {
		t.Fatal("concurrent persisted key was not respected")
	}
}

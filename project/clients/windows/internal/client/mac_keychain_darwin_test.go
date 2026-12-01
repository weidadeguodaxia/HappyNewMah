//go:build darwin

package client

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"net/http"
	"os"
	"strconv"
	"testing"
	"time"
)

// This opt-in test uses a temporary service, never the user's real client key.
func TestMacKeychainRealPersistence(t *testing.T) {
	if os.Getenv("HNM_MAC_KEYCHAIN_TEST") != "1" {
		t.Skip("requires an explicitly authorized logged-in Mac")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	service := "xyz.hnm.happynewmah.debug." + strconv.FormatInt(time.Now().UnixNano(), 10)
	account := strconv.Itoa(os.Getuid())
	defer func() {
		_, err := runMacSecurity(context.Background(), "", "delete-generic-password", "-a", account, "-s", service)
		if err != nil {
			t.Error("could not clean temporary keychain item")
		}
	}()
	first, err := loadMacKeychainKey(ctx, runMacSecurity, account, service)
	if err != nil {
		t.Fatal(err)
	}
	second, err := loadMacKeychainKey(ctx, runMacSecurity, account, service)
	if err != nil || !bytes.Equal(first, second) {
		t.Fatal("keychain key did not persist")
	}
	// Exercise the exact Store encryption/write/read path with the temporary key.
	keychainMu.Lock()
	previous := keychainKey
	keychainKey = first
	keychainMu.Unlock()
	defer func() { keychainMu.Lock(); keychainKey = previous; keychainMu.Unlock() }()
	store, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err = store.PreparePairing(); err != nil {
		t.Fatal(err)
	}
	if err = store.ResetJournal(); err != nil {
		t.Fatal(err)
	}
	creds := Credentials{DeviceID: testID, Token: "temporary-verification-token", Owner: "temporary"}
	if err = store.SaveCredentials(creds); err != nil {
		t.Fatal(err)
	}
	read, err := store.Credentials()
	if err != nil || read != creds {
		t.Fatal("credential roundtrip failed")
	}
	raw, _ := json.Marshal(creds)
	sealed, err := seal(raw)
	if err != nil || bytes.Contains(sealed, []byte(creds.Token)) {
		t.Fatal("credential data not encrypted")
	}
	sealed[len(sealed)-1] ^= 1
	if _, err = unseal(sealed); err == nil {
		t.Fatal("modified ciphertext accepted")
	}
	t.Log("real Keychain first-use/reload, journal, credential AES-GCM roundtrip and tamper rejection passed")
}

// The coordinator supplies a one-use fixture code over stdin, never argv/logs.
// This connects to an isolated real FastAPI/PostgreSQL service with a pinned
// test CA. No platform login password, real owner or desktop action is used.
func TestMacBindingRealService(t *testing.T) {
	if os.Getenv("HNM_MAC_BINDING_TEST") != "1" {
		t.Skip("requires an isolated TLS service and authorized Mac")
	}
	var config struct{ Endpoint, CACertificate, PairingCode string }
	if err := json.NewDecoder(os.Stdin).Decode(&config); err != nil {
		t.Fatal("missing verification config")
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM([]byte(config.CACertificate)) {
		t.Fatal("invalid test CA")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	service := "xyz.hnm.happynewmah.debug." + strconv.FormatInt(time.Now().UnixNano(), 10)
	account := strconv.Itoa(os.Getuid())
	defer func() {
		if _, err := runMacSecurity(context.Background(), "", "delete-generic-password", "-a", account, "-s", service); err != nil {
			t.Error("temporary key cleanup failed")
		}
	}()
	key, err := loadMacKeychainKey(ctx, runMacSecurity, account, service)
	if err != nil {
		t.Fatal(err)
	}
	keychainMu.Lock()
	previous := keychainKey
	keychainKey = key
	keychainMu.Unlock()
	defer func() { keychainMu.Lock(); keychainKey = previous; keychainMu.Unlock() }()
	root := t.TempDir()
	store, err := NewStore(root)
	if err != nil {
		t.Fatal(err)
	}
	engine := NewEngine(store, &testUI{}, NativePlatform{})
	engine.BaseURL = config.Endpoint
	tlsConfig := &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}
	engine.HTTP.Transport = &http.Transport{TLSClientConfig: tlsConfig}
	defer engine.HTTP.CloseIdleConnections()
	engine.dialer.TLSClientConfig = tlsConfig
	if err = engine.Pair(ctx, config.PairingCode); err != nil {
		t.Fatal(err)
	}
	if engine.Enabled() {
		t.Fatal("binding enabled remote operations")
	}
	reopened, err := NewStore(root)
	if err != nil {
		t.Fatal(err)
	}
	creds, err := reopened.Credentials()
	if err != nil || creds.DeviceID != engine.credentials().DeviceID {
		t.Fatal("credentials did not survive reopening")
	}
	engine.SetEnabled(true)
	done := make(chan struct{})
	go func() { defer close(done); engine.Run(ctx) }()
	defer func() { cancel(); engine.Close(); <-done }()
	ticker := time.NewTicker(100 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			t.Fatal("no system.info task completed from isolated service")
		case <-ticker.C:
			for _, event := range store.Events() {
				if event.State == "succeeded" {
					engine.Unbind()
					if _, err := store.Credentials(); !os.IsNotExist(err) {
						t.Fatal("local credential not removed on unbind")
					}
					t.Log("real Mac arm64: TLS pairing, encrypted credentials/reopen, WSS system.info and unbind passed")
					return
				}
			}
		}
	}
}

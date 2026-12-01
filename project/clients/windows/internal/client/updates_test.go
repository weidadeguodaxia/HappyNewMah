package client

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func testSignedRelease(t *testing.T) (func(Release) UpdateEnvelope, Release) {
	t.Helper()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	old := releasePublicKey
	releasePublicKey = base64.StdEncoding.EncodeToString(pub)
	t.Cleanup(func() { releasePublicKey = old })
	value := Release{Format: "HNM-CLIENT-UPDATE-1", Version: "0.3.0", Platform: "windows", Arch: runtime.GOARCH, Size: 1024, SHA256: strings.Repeat("a", 64), Path: "/device/releases/" + strings.Repeat("a", 64) + ".exe"}
	return func(value Release) UpdateEnvelope {
		raw, _ := json.Marshal(value)
		return UpdateEnvelope{Payload: base64.StdEncoding.EncodeToString(raw), Signature: base64.StdEncoding.EncodeToString(ed25519.Sign(priv, raw))}
	}, value
}
func TestReleaseSignatureCannotBeTamperedOrRedirected(t *testing.T) {
	sign, value := testSignedRelease(t)
	envelope := sign(value)
	if _, err := VerifyRelease(envelope, runtime.GOARCH); err != nil {
		t.Fatal(err)
	}
	tampered := envelope
	tampered.Payload = base64.StdEncoding.EncodeToString([]byte(`{"version":"99.0.0"}`))
	if _, err := VerifyRelease(tampered, runtime.GOARCH); err == nil {
		t.Fatal("accepted tampered payload")
	}
	for _, change := range []func(*Release){func(r *Release) { r.Path = "https://evil.invalid/client.exe" }, func(r *Release) { r.Arch = "other" }, func(r *Release) { r.Size = 1 << 40 }, func(r *Release) { r.Version = "1.2.3-beta" }, func(r *Release) { r.Path = "/device/releases/../client.exe" }} {
		bad := value
		change(&bad)
		if _, err := VerifyRelease(sign(bad), runtime.GOARCH); err == nil {
			t.Fatalf("accepted %+v", bad)
		}
	}
}
func TestReleaseVersionAndPackageIntegrity(t *testing.T) {
	for _, v := range []struct {
		next, current string
		want          bool
	}{{"0.10.0", "0.2.0", true}, {"0.1.0", "0.2.0", false}, {Version, Version, false}, {"1.2.0", "1.1.99", true}, {"01.2.0", "0.2.0", false}, {"1.2.3;cmd", "0.2.0", false}} {
		if NewerVersion(v.next, v.current) != v.want {
			t.Fatal(v)
		}
	}
	path := filepath.Join(t.TempDir(), "package.exe")
	raw := []byte("verified-content")
	_ = os.WriteFile(path, raw, 0600)
	sum := sha256.Sum256(raw)
	value := Release{Size: int64(len(raw)), SHA256: hex.EncodeToString(sum[:])}
	if err := verifyPackage(path, value); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(path, []byte("tampered-content"), 0600)
	if verifyPackage(path, value) == nil {
		t.Fatal("accepted corrupted package")
	}
}

func TestRollbackMessageSurvivesAutomaticCheck(t *testing.T) {
	store, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	engine := NewEngine(store, &testUI{}, &testPlatform{})
	engine.UpdateStartupResult("新版启动失败，已恢复旧版本")
	engine.publishUpdate(UpdateInfo{State: "up_to_date", Message: "已是最新版本"})
	if engine.updateInfo.State != "failed" || !strings.Contains(engine.updateInfo.Message, "已恢复旧版本") {
		t.Fatal("rollback failure was hidden by the automatic check")
	}
}

type rejectingTransport struct{ calls int }

func (transport *rejectingTransport) RoundTrip(*http.Request) (*http.Response, error) {
	transport.calls++
	return nil, os.ErrPermission
}
func TestRemoteUpdateRequiresIndependentPersistedOptInAndNoActiveTask(t *testing.T) {
	store, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	engine := NewEngine(store, &testUI{}, &testPlatform{})
	transport := &rejectingTransport{}
	engine.HTTP.Transport = transport
	request := UpdateRequest{RequestID: "00000000-0000-0000-0000-000000000123", Version: "9.0.0", ExpiresAt: time.Now().Add(time.Minute).Format(time.RFC3339)}
	engine.SetEnabled(true)
	engine.RemoteUpdate(context.Background(), request)
	if engine.AutoUpdate() || transport.calls != 0 {
		t.Fatal("operation switch authorized update")
	}
	if err = engine.SetAutoUpdate(true); err != nil {
		t.Fatal(err)
	}
	fresh := NewEngine(store, &testUI{}, &testPlatform{})
	if !fresh.AutoUpdate() {
		t.Fatal("setting was not persisted")
	}
	engine.mu.Lock()
	engine.creds = Credentials{Token: strings.Repeat("t", 43)}
	engine.active = "existing-task"
	engine.mu.Unlock()
	engine.RemoteUpdate(context.Background(), request)
	if transport.calls != 0 || engine.updateInfo.State != "busy" {
		t.Fatal("updated during an active task")
	}
	engine.mu.Lock()
	engine.active = ""
	engine.mu.Unlock()
	request.ExpiresAt = time.Now().Add(-time.Minute).Format(time.RFC3339)
	engine.RemoteUpdate(context.Background(), request)
	if transport.calls != 0 {
		t.Fatal("accepted expired command")
	}
}

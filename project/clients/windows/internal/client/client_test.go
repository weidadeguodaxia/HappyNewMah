package client

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/gorilla/websocket"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const testID = "11111111-1111-4111-8111-111111111111"

func command(action string, params any) Command {
	raw, _ := json.Marshal(params)
	return Command{Type: "command", TaskID: testID, Action: action, Params: raw, ExpiresAt: time.Now().Add(time.Minute).UTC().Format(time.RFC3339Nano)}
}
func TestJournalBeforeExecutionAndDeduplication(t *testing.T) {
	store, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	c := command("system.info", map[string]any{})
	_, fresh, err := store.Begin(c)
	if err != nil || !fresh {
		t.Fatalf("begin %v %v", fresh, err)
	}
	entry, fresh, err := store.Begin(c)
	if err != nil || fresh || entry.Event.State != "received" {
		t.Fatalf("dedup %v %v", fresh, err)
	}
	changed := c
	changed.Action = "shell.exec"
	if _, _, err = store.Begin(changed); err == nil {
		t.Fatal("same ID different payload accepted")
	}
	reopened, err := NewStore(store.root)
	if err != nil {
		t.Fatal(err)
	}
	entry, fresh, err = reopened.Begin(c)
	if err != nil || fresh || entry.Event.State != "interrupted" {
		t.Fatalf("restarted task was not interrupted: %+v", entry)
	}
}
func TestCompletedTaskPersistsWithoutReplay(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	c := command("system.info", map[string]any{})
	store.Begin(c)
	if err := store.Update(Event{Type: "task", TaskID: testID, State: "succeeded", Result: map[string]any{"done": true}}); err != nil {
		t.Fatal(err)
	}
	reopened, err := NewStore(store.root)
	if err != nil {
		t.Fatal(err)
	}
	event, fresh, err := reopened.Begin(c)
	if err != nil || fresh || event.Event.State != "succeeded" {
		t.Fatalf("%+v %v", event, err)
	}
}
func TestCredentialsResetDoesNotLeakPreviousOwnerJournal(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	store.Begin(command("fs.read", map[string]any{"path": "/tmp/text"}))
	if err := store.ResetJournal(); err != nil {
		t.Fatal(err)
	}
	if len(store.Events()) != 0 {
		t.Fatal("previous owner tasks remain")
	}
}
func TestReadOnlyPolicyAndSensitivePaths(t *testing.T) {
	for _, action := range []string{"system.info", "browser.snapshot", "desktop.screenshot"} {
		if Sensitive(command(action, map[string]any{})) {
			t.Fatal(action)
		}
	}
	for _, action := range []string{"shell.exec", "browser.open", "browser.click", "browser.type", "desktop.click", "desktop.type", "desktop.key", "fs.write", "files.upload", "files.download", "unknown"} {
		if !Sensitive(command(action, map[string]any{})) {
			t.Fatal("automatic authorization: " + action)
		}
	}
	home := t.TempDir()
	for _, path := range []string{filepath.Join(home, ".ssh", "id_ed25519"), filepath.Join(home, ".codex", "auth.json"), filepath.Join(home, "AppData", "Local", "Microsoft", "Edge", "User Data", "Cookies"), filepath.Join(home, ".env"), filepath.Join(home, "private.key"), filepath.Join(home, ".env.production"), filepath.Join(home, ".git-credentials"), filepath.Join(home, ".npmrc"), filepath.Join(home, "id_ed25519"), filepath.Join(home, "Windows", "System32", "config", "SAM")} {
		if !Sensitive(command("fs.read", map[string]any{"path": path})) {
			t.Fatal("sensitive path unprotected: " + path)
		}
	}
}
func TestPolicyRejectsNetworkAndDevicePaths(t *testing.T) {
	for _, path := range []string{`\\server\share\file`, `\\.\PhysicalDrive0`, `//server/share`, `relative.txt`, "/tmp/x\x00"} {
		if localPath(path) == nil {
			t.Fatal(path)
		}
	}
	if Validate(command("shell.exec", map[string]any{"command": "whoami", "timeoutSeconds": 601})) == nil {
		t.Fatal("timeout not bounded")
	}
	if Validate(command("system.info", map[string]any{"command": "whoami"})) == nil {
		t.Fatal("unknown field accepted")
	}
}

type testUI struct {
	approved  atomic.Bool
	requested atomic.Int32
	mu        sync.Mutex
	last      string
}

func (u *testUI) Status(s string) { u.mu.Lock(); u.last = s; u.mu.Unlock() }
func (u *testUI) Binding(string)  {}
func (u *testUI) Confirm(ctx context.Context, _ string) bool {
	u.requested.Add(1)
	select {
	case <-ctx.Done():
		return false
	default:
		return u.approved.Load()
	}
}

type testPlatform struct {
	runs  atomic.Int32
	block bool
}

func (p *testPlatform) Info(context.Context) (any, error) {
	p.runs.Add(1)
	return map[string]any{"mock": true}, nil
}
func (p *testPlatform) Shell(ctx context.Context, _, _ string) (any, error) {
	p.runs.Add(1)
	if p.block {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	return map[string]any{"mock": true}, nil
}
func (p *testPlatform) Screenshot(context.Context) ([]byte, error) { return []byte("png-test"), nil }
func (p *testPlatform) Desktop(context.Context, string, json.RawMessage) (any, error) {
	p.runs.Add(1)
	return nil, nil
}
func waitTerminal(t *testing.T, s *Store) Event {
	t.Helper()
	for i := 0; i < 100; i++ {
		for _, event := range s.Events() {
			if Terminal(event.State) {
				return event
			}
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("no terminal state")
	return Event{}
}
func TestClosedSwitchRejectsWithoutExecution(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	p := &testPlatform{}
	e := NewEngine(s, &testUI{}, p)
	e.dispatch(context.Background(), command("system.info", map[string]any{}))
	event := waitTerminal(t, s)
	if event.State != "denied" || p.runs.Load() != 0 {
		t.Fatal(event)
	}
}
func TestSensitiveActionCannotRunWithoutLocalApproval(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	p := &testPlatform{}
	ui := &testUI{}
	e := NewEngine(s, ui, p)
	e.SetEnabled(true)
	e.dispatch(context.Background(), command("shell.exec", map[string]any{"command": "whoami"}))
	event := waitTerminal(t, s)
	if event.State != "denied" || p.runs.Load() != 0 || ui.requested.Load() != 1 {
		t.Fatal(event)
	}
}
func TestApprovedTaskRunsOnceAcrossDuplicates(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	p := &testPlatform{}
	ui := &testUI{}
	ui.approved.Store(true)
	e := NewEngine(s, ui, p)
	e.SetEnabled(true)
	c := command("shell.exec", map[string]any{"command": "whoami"})
	e.dispatch(context.Background(), c)
	if waitTerminal(t, s).State != "succeeded" {
		t.Fatal("not completed")
	}
	e.dispatch(context.Background(), c)
	time.Sleep(20 * time.Millisecond)
	if p.runs.Load() != 1 {
		t.Fatal("duplicate was executed")
	}
}
func TestSwitchOffCancelsOwnedExecution(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	p := &testPlatform{block: true}
	ui := &testUI{}
	ui.approved.Store(true)
	e := NewEngine(s, ui, p)
	e.SetEnabled(true)
	e.dispatch(context.Background(), command("shell.exec", map[string]any{"command": "sleep"}))
	for i := 0; i < 100 && p.runs.Load() == 0; i++ {
		time.Sleep(time.Millisecond)
	}
	e.SetEnabled(false)
	if waitTerminal(t, s).State != "interrupted" {
		t.Fatal("not cancelled")
	}
}
func TestExpiredCommandNotExecuted(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	p := &testPlatform{}
	e := NewEngine(s, &testUI{}, p)
	e.SetEnabled(true)
	c := command("system.info", map[string]any{})
	c.ExpiresAt = time.Now().Add(-time.Second).Format(time.RFC3339)
	e.dispatch(context.Background(), c)
	if waitTerminal(t, s).State != "denied" || p.runs.Load() != 0 {
		t.Fatal("expired executed")
	}
}
func TestRealWebSocketHelloHeartbeatAndTask(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	p := &testPlatform{}
	e := NewEngine(s, &testUI{}, p)
	e.enabled.Store(true)
	done := make(chan Event, 1)
	upgrader := websocket.Upgrader{}
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-device-token" {
			http.Error(w, "unauthorized", 401)
			return
		}
		c, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()
		var hello map[string]any
		if c.ReadJSON(&hello) != nil || hello["type"] != "hello" || hello["enabled"] != true {
			return
		}
		c.WriteJSON(map[string]any{"type": "welcome", "deviceId": testID, "heartbeatSeconds": 20})
		c.WriteJSON(command("system.info", map[string]any{}))
		for {
			var event Event
			if c.ReadJSON(&event) != nil {
				return
			}
			if event.State == "succeeded" {
				done <- event
				return
			}
		}
	}))
	defer server.Close()
	e.BaseURL = server.URL
	e.HTTP = server.Client()
	creds := Credentials{DeviceID: testID, Token: "test-device-token"}
	e.creds = creds
	// The test trusts only the isolated server's test certificate; production Dialer never disables verification.

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	e.dialer.TLSClientConfig = server.Client().Transport.(*http.Transport).TLSClientConfig
	go e.session(ctx, creds)
	select {
	case event := <-done:
		if event.State != "succeeded" || p.runs.Load() != 1 {
			t.Fatal(event)
		}
	case <-ctx.Done():
		t.Fatal("real protocol did not finish")
	}
}
func TestDownloadResumesAndChecksHash(t *testing.T) {
	data := []byte(strings.Repeat("data-", 1000))
	hash := sha256.Sum256(data)
	digest := hex.EncodeToString(hash[:])
	var ranges atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer token" {
			http.Error(w, "no", 401)
			return
		}
		if strings.HasSuffix(r.URL.Path, "/content") {
			if r.Header.Get("Range") != "bytes=100-4999" {
				t.Error("missing resume range")
			}
			ranges.Add(1)
			w.Header().Set("Content-Range", "bytes 100-4999/5000")
			w.WriteHeader(206)
			w.Write(data[100:])
			return
		}
		json.NewEncoder(w).Encode(fileResponse{Transfer: Transfer{ID: testID, Direction: "to_device", Size: int64(len(data)), SHA256: digest, Status: "complete"}})
	}))
	defer server.Close()
	s, _ := NewStore(t.TempDir())
	e := NewEngine(s, &testUI{}, &testPlatform{})
	e.creds = Credentials{Token: "token"}
	e.BaseURL = server.URL
	e.HTTP = server.Client()
	path := filepath.Join(t.TempDir(), "file.bin")
	os.WriteFile(path+".hnm-"+testID+".part", data[:100], 0600)
	if _, err := e.downloadFile(context.Background(), path, testID); err != nil {
		t.Fatal(err)
	}
	got, _ := os.ReadFile(path)
	if string(got) != string(data) || ranges.Load() != 1 {
		t.Fatal("bad completed file")
	}
}

func TestUploadUsesResumedOffsetAndBoundedBlocks(t *testing.T) {
	data := []byte(strings.Repeat("block", 1024*1024))
	hash := sha256.Sum256(data)
	digest := hex.EncodeToString(hash[:])
	offset := int64(123)
	blocks := 0
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tmeta := Transfer{ID: testID, Direction: "from_device", Size: int64(len(data)), SHA256: digest, Offset: offset, Status: "uploading"}
		if r.Method == "POST" && r.URL.Path == "/files" {
			var p map[string]any
			json.NewDecoder(r.Body).Decode(&p)
			if p["id"] != testID || p["name"] != "document.bin" {
				t.Error("incorrect create")
			}
		} else if r.Method == "PUT" {
			start, err := strconv.ParseInt(r.URL.Query().Get("offset"), 10, 64)
			if err != nil || start != offset {
				t.Error("wrong offset")
			}
			chunk, _ := io.ReadAll(r.Body)
			if len(chunk) > chunkSize || string(chunk) != string(data[offset:offset+int64(len(chunk))]) {
				t.Error("chunk corruption")
			}
			offset += int64(len(chunk))
			tmeta.Offset = offset
			blocks++
		} else if strings.HasSuffix(r.URL.Path, "/complete") {
			if offset != int64(len(data)) {
				t.Error("incomplete upload")
			}
			tmeta.Status = "complete"
		}
		json.NewEncoder(w).Encode(fileResponse{Transfer: tmeta, ChunkSize: chunkSize})
	}))
	defer server.Close()
	s, _ := NewStore(t.TempDir())
	e := NewEngine(s, &testUI{}, &testPlatform{})
	e.creds = Credentials{Token: "token"}
	e.BaseURL = server.URL
	e.HTTP = server.Client()
	if _, err := e.upload(context.Background(), "document.bin", int64(len(data)), digest, testID, bytes.NewReader(data)); err != nil {
		t.Fatal(err)
	}
	if blocks != 2 {
		t.Fatalf("expected two bounded chunks, got %d", blocks)
	}
}
func TestCredentialPairingAndServerSideUnbind(t *testing.T) {
	deleted := false
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/device/pair" {
			var value map[string]any
			json.NewDecoder(r.Body).Decode(&value)
			if value["code"] != "AABBCCDD" {
				t.Error("pair code not normalized")
			}
			json.NewEncoder(w).Encode(map[string]any{"deviceId": testID, "token": strings.Repeat("x", 64), "owner": map[string]any{"displayName": "测试用户"}})
			return
		}
		if r.Method == "DELETE" && r.URL.Path == "/device/self" && r.Header.Get("Authorization") == "Bearer "+strings.Repeat("x", 64) {
			deleted = true
			json.NewEncoder(w).Encode(map[string]any{"ok": true})
			return
		}
		http.NotFound(w, r)
	}))
	defer server.Close()
	s, _ := NewStore(t.TempDir())
	ui := &testUI{}
	e := NewEngine(s, ui, &testPlatform{})
	e.BaseURL = server.URL
	e.HTTP = server.Client()
	if err := e.Pair(context.Background(), "AABB-CCDD"); err != nil {
		t.Fatal(err)
	}
	if e.Enabled() {
		t.Fatal("pairing enabled operations implicitly")
	}
	if credentials, err := s.Credentials(); err != nil || credentials.DeviceID != testID {
		t.Fatal("credentials not stored")
	}
	e.Unbind()
	if !deleted || e.credentials().Token != "" {
		t.Fatal("unbind not revoked")
	}
	if _, err := s.Credentials(); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("credentials left behind")
	}
}

func TestPairingStorageFailureDoesNotConsumeCode(t *testing.T) {
	var requests atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		http.Error(w, "must not receive pairing code", 500)
	}))
	defer server.Close()
	store, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	engine := NewEngine(store, &testUI{}, &testPlatform{})
	engine.BaseURL, engine.HTTP = server.URL, server.Client()
	// An existing directory at the journal destination blocks atomic writes.
	if err = os.Mkdir(filepath.Join(store.root, "journal.bin"), 0700); err != nil {
		t.Fatal(err)
	}
	err = engine.Pair(context.Background(), "AABB-CCDD")
	if err == nil || !strings.Contains(err.Error(), "无法初始化设备任务记录：") {
		t.Fatal("missing actionable storage error")
	}
	if requests.Load() != 0 {
		t.Fatal("consumed binding code before validating local storage")
	}
}
func TestDurableJournalFailurePreventsExecution(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	if err := os.RemoveAll(s.root); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(s.root, []byte("not a directory"), 0600); err != nil {
		t.Fatal(err)
	}
	p := &testPlatform{}
	e := NewEngine(s, &testUI{}, p)
	e.SetEnabled(true)
	e.dispatch(context.Background(), command("system.info", map[string]any{}))
	time.Sleep(20 * time.Millisecond)
	if p.runs.Load() != 0 {
		t.Fatal("executed without durable journal")
	}
}

func TestSymlinkComponentsAreRejected(t *testing.T) {
	root := t.TempDir()
	actual := filepath.Join(root, "real")
	if err := os.Mkdir(actual, 0700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(root, "linked")
	if err := os.Symlink(actual, link); err != nil {
		t.Skip("symlink unavailable")
	}
	if localPath(filepath.Join(link, "file.txt")) == nil {
		t.Fatal("symlink directory accepted")
	}
	if err := os.WriteFile(filepath.Join(actual, "file.txt"), []byte("secret"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := readFile(context.Background(), filepath.Join(link, "file.txt"), 1024); err == nil {
		t.Fatal("read through symlink accepted")
	}
}
func TestProtocolDiagnosticRejectsRealActions(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	p := &testPlatform{}
	ui := &testUI{}
	ui.approved.Store(true)
	e := NewEngine(store, ui, p)
	e.RestrictProtocolTest()
	e.SetEnabled(true)
	e.dispatch(context.Background(), command("shell.exec", map[string]any{"command": "whoami"}))
	time.Sleep(20 * time.Millisecond)
	if p.runs.Load() != 0 || ui.requested.Load() != 0 {
		t.Fatal("diagnostic executed real action")
	}
}

func TestAcknowledgedResultsAreNotReplayedOnReconnect(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	c := command("system.info", map[string]any{})
	s.Begin(c)
	s.Update(Event{Type: "task", TaskID: testID, State: "succeeded", Result: map[string]any{"answer": "complete"}})
	if err := s.Acknowledge(testID, "running"); err != nil {
		t.Fatal(err)
	}
	if len(s.Events()) != 1 {
		t.Fatal("stale ack hid newer terminal result")
	}
	if err := s.Acknowledge(testID, "succeeded"); err != nil {
		t.Fatal(err)
	}
	if len(s.Events()) != 0 {
		t.Fatal("acknowledged event was replayed")
	}
	reopened, err := NewStore(s.root)
	if err != nil {
		t.Fatal(err)
	}
	if len(reopened.Events()) != 0 {
		t.Fatal("ack not durable")
	}
	_, fresh, err := reopened.Begin(c)
	if err != nil || fresh {
		t.Fatal("ack discarded execution tombstone")
	}
}
func TestUnseenReconciliationPersistsNonExecutingTombstone(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	event, err := s.Reconcile(testID)
	if err != nil || !event.Unseen || event.State != "interrupted" {
		t.Fatalf("%+v %v", event, err)
	}
	reopened, err := NewStore(s.root)
	if err != nil {
		t.Fatal(err)
	}
	p := &testPlatform{}
	e := NewEngine(reopened, &testUI{}, p)
	e.SetEnabled(true)
	e.dispatch(context.Background(), command("system.info", map[string]any{}))
	time.Sleep(20 * time.Millisecond)
	if p.runs.Load() != 0 {
		t.Fatal("unseen task later executed")
	}
	stored, err := reopened.Reconcile(testID)
	if err != nil || !stored.Unseen {
		t.Fatal("unseen marker lost")
	}
}
func TestUnacknowledgedResultIsNotCompacted(t *testing.T) {
	s, _ := NewStore(t.TempDir())
	for i := 0; i < 260; i++ {
		id := fmt.Sprintf("%08x-1111-4111-8111-111111111111", i+1)
		s.entries[id] = Entry{Hash: "test", UpdatedAt: int64(i), Event: Event{Type: "task", TaskID: id, State: "succeeded", Result: "keep-until-ack"}}
	}
	s.mu.Lock()
	err := s.save()
	s.mu.Unlock()
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range s.entries {
		if entry.Event.Result != "keep-until-ack" {
			t.Fatal("unacknowledged result compacted")
		}
	}
	reopened, err := NewStore(s.root)
	if err != nil {
		t.Fatal(err)
	}
	if reopened.entries["00000001-1111-4111-8111-111111111111"].Event.Result != "keep-until-ack" {
		t.Fatal("pending result not durable")
	}
}

func TestRestartedAcknowledgedRunningTaskReportsInterrupted(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	c := command("system.info", map[string]any{})
	store.Begin(c)
	store.Update(Event{Type: "task", TaskID: testID, State: "running"})
	store.Acknowledge(testID, "running")
	reopened, err := NewStore(store.root)
	if err != nil {
		t.Fatal(err)
	}
	events := reopened.Events()
	if len(events) != 1 || events[0].State != "interrupted" {
		t.Fatal("restart hid interrupted event")
	}
}

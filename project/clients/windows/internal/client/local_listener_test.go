package client

import (
	"context"
	"fmt"
	"github.com/gorilla/websocket"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"
)

func TestBrowserCommandStopsOnContextCancellation(t *testing.T) {
	upgrader := websocket.Upgrader{}
	upgrader.CheckOrigin = func(*http.Request) bool { return true }
	var server *httptest.Server
	server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/json/list" {
			u, _ := url.Parse(server.URL)
			fmt.Fprintf(w, `[{"type":"page","webSocketDebuggerUrl":"ws://%s/devtools/page/1"}]`, u.Host)
			return
		}
		ws, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer ws.Close()
		for {
			if _, _, err := ws.ReadMessage(); err != nil {
				return
			}
		}
	}))
	defer server.Close()
	u, _ := url.Parse(server.URL)
	host, port, err := net.SplitHostPort(u.Host)
	if err != nil || host != "127.0.0.1" {
		t.Fatal("test must bind loopback")
	}
	browser := &Browser{port: port}
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	started := time.Now()
	_, err = browser.Execute(ctx, "browser.click", []byte(`{"selector":"button"}`))
	if err == nil || time.Since(started) > time.Second {
		t.Fatal("cancelled browser task did not stop")
	}
}
func TestCredentialPairingDoesNotAcceptRedirect(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "https://elsewhere.invalid/collect", http.StatusFound)
	}))
	defer server.Close()
	s, _ := NewStore(t.TempDir())
	e := NewEngine(s, &testUI{}, &testPlatform{})
	e.BaseURL = server.URL
	httpClient := server.Client()
	httpClient.CheckRedirect = func(_ *http.Request, _ []*http.Request) error { return fmt.Errorf("denied") }
	e.HTTP = httpClient
	if err := e.Pair(context.Background(), "AABB"); err == nil {
		t.Fatal("redirect was accepted")
	}
	if e.credentials().Token != "" {
		t.Fatal("credential saved")
	}
}
func TestDownloadRejectsCorruptHashWithoutReplacingTarget(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/content") {
			w.Header().Set("Content-Range", "bytes 0-2/3")
			w.WriteHeader(206)
			io.WriteString(w, "bad")
			return
		}
		fmt.Fprintf(w, `{"transfer":{"id":"%s","direction":"to_device","size":3,"sha256":"%s","offset":3,"status":"complete"}}`, testID, strings.Repeat("0", 64))
	}))
	defer server.Close()
	s, _ := NewStore(t.TempDir())
	e := NewEngine(s, &testUI{}, &testPlatform{})
	e.creds = Credentials{Token: "token"}
	e.BaseURL = server.URL
	e.HTTP = server.Client()
	path := t.TempDir() + "/target"
	os.WriteFile(path, []byte("original"), 0600)
	if _, err := e.downloadFile(context.Background(), path, testID); err == nil {
		t.Fatal("corrupt hash accepted")
	}
	content, _ := os.ReadFile(path)
	if string(content) != "original" {
		t.Fatal("existing file was overwritten")
	}
}

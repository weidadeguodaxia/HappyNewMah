package client

import (
	"context"
	"crypto/tls"
	"errors"
	"github.com/gorilla/websocket"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func routeFixture(t *testing.T, mobileDelay, unicomDelay time.Duration, failed string) (*Engine, *atomic.Int32) {
	t.Helper()
	var requests atomic.Int32
	upgrader := websocket.Upgrader{}
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		if r.Header.Get("Authorization") != "" {
			t.Error("probe sent device credentials")
		}
		if r.URL.Path != "/transport/probe" {
			t.Error("wrong probe path")
		}
		if strings.Contains(r.Host, failed) && failed != "" {
			w.WriteHeader(503)
			return
		}
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		_, message, err := conn.ReadMessage()
		if err != nil || string(message) != "ping" {
			return
		}
		delay := mobileDelay
		if strings.HasPrefix(r.Host, "u.") {
			delay = unicomDelay
		}
		time.Sleep(delay)
		conn.WriteJSON(map[string]string{"type": "pong", "scope": "transport-probe"})
	}))
	t.Cleanup(server.Close)
	store, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	engine := NewEngine(store, &testUI{}, &testPlatform{})
	engine.dialer.Proxy = nil
	tlsConfig := server.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
	tlsConfig.ServerName = "example.com"
	engine.dialer.TLSClientConfig = tlsConfig
	target := strings.TrimPrefix(server.URL, "https://")
	engine.dialer.NetDialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, network, target)
	}
	return engine, &requests
}
func TestRouteAutoMeasuresBothAndPrefersFaster(t *testing.T) {
	e, count := routeFixture(t, 100*time.Millisecond, 5*time.Millisecond, "")
	if err := e.selectRoute(context.Background()); err != nil {
		t.Fatal(err)
	}
	if e.endpoint() != UnicomEndpoint || count.Load() != 2 {
		t.Fatal("did not measure and choose faster route")
	}
}
func TestRouteAutoUnavailableAndSessionFailureFallback(t *testing.T) {
	e, _ := routeFixture(t, 5*time.Millisecond, 30*time.Millisecond, "")
	e.routeFailed, e.routeFailedAt = Endpoint, time.Now()
	if err := e.selectRoute(context.Background()); err != nil || e.endpoint() != UnicomEndpoint {
		t.Fatal("session failure did not prefer alternate")
	}
	other, _ := routeFixture(t, 0, 0, "u.")
	if err := other.selectRoute(context.Background()); err != nil || other.endpoint() != Endpoint {
		t.Fatal("unavailable alternate broke mobile")
	}
}
func TestFixedRoutePersistsAndDoesNotFallback(t *testing.T) {
	e, count := routeFixture(t, 0, 0, "u.")
	if err := e.SetRoute(RouteUnicom); err != nil {
		t.Fatal(err)
	}
	if err := e.selectRoute(context.Background()); err == nil || count.Load() != 1 {
		t.Fatal("fixed mode silently used another route")
	}
	reopened := NewEngine(e.Store, &testUI{}, &testPlatform{})
	if reopened.RouteMode() != RouteUnicom || reopened.endpoint() != UnicomEndpoint {
		t.Fatal("route preference lost at restart")
	}
	if err := e.SetRoute("https://evil.invalid"); err == nil {
		t.Fatal("accepted arbitrary endpoint")
	}
	if trustedEndpoint("https://c.device.hnm.151051.xyz.evil.invalid:23989") {
		t.Fatal("accepted hostname suffix")
	}
}
func TestRouteSwitchProtectsWorkAndUpdate(t *testing.T) {
	e, _ := routeFixture(t, 0, 0, "")
	e.active = testID
	if err := e.SetRoute(RouteUnicom); err == nil {
		t.Fatal("switched during task")
	}
	e.active = ""
	e.updating = true
	if err := e.SetRoute(RouteUnicom); err == nil {
		t.Fatal("switched during update")
	}
	if e.RouteMode() != RouteAuto {
		t.Fatal("failed change persisted")
	}
}
func TestRouteRejectsUntrustedTLSAndHonorsCancellation(t *testing.T) {
	e, _ := routeFixture(t, 0, 0, "")
	e.dialer.TLSClientConfig = &tls.Config{MinVersion: tls.VersionTLS12}
	if r := e.probeRoute(context.Background(), Endpoint); r.err == nil || r.detail != "TLS 握手：证书校验失败" {
		t.Fatal("accepted untrusted certificate")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := e.selectRoute(ctx); !errors.Is(err, context.Canceled) {
		t.Fatal("cancellation lost")
	}
}

func TestProbeFailureDetails(t *testing.T) {
	e, _ := routeFixture(t, 0, 0, "u.")
	if r := e.probeRoute(context.Background(), UnicomEndpoint); r.detail != "WebSocket 握手：HTTP 503" {
		t.Fatal(r.detail)
	}
	for _, tc := range []struct {
		err  error
		want string
	}{
		{&net.DNSError{Name: "private.example", Err: "sensitive internal text", IsNotFound: true}, "DNS 解析：找不到域名"},
		{context.DeadlineExceeded, "TCP 连接：超时"},
		{errors.New("untrusted proxy response"), "TCP 连接失败"},
	} {
		if got := probeFailure("TCP 连接", tc.err, nil); got != tc.want {
			t.Fatal(got)
		}
	}
}

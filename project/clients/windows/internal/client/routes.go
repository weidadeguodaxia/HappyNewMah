package client

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptrace"
	"sort"
	"strings"
	"syscall"
	"time"
)

const RouteAuto = "auto"
const RouteMobile = "mobile"
const RouteUnicom = "unicom"

type routeSettings struct {
	Mode string `json:"mode"`
}
type RouteInfo struct{ Mode, Active, Message string }
type routeUI interface{ RouteInfo(RouteInfo) }
type routeProbe struct {
	endpoint string
	elapsed  time.Duration
	err      error
	detail   string
}

func validRoute(mode string) bool {
	return mode == RouteAuto || mode == RouteMobile || mode == RouteUnicom
}
func trustedEndpoint(endpoint string) bool { return endpoint == Endpoint || endpoint == UnicomEndpoint }
func routeName(endpoint string) string {
	if endpoint == UnicomEndpoint {
		return "联通"
	}
	return "移动"
}
func (e *Engine) loadRoute() {
	e.routeMode = RouteAuto
	e.Store.mu.Lock()
	raw, err := e.Store.read("routes.bin")
	e.Store.mu.Unlock()
	var settings routeSettings
	if err == nil && json.Unmarshal(raw, &settings) == nil && validRoute(settings.Mode) {
		e.routeMode = settings.Mode
	}
	e.routeEndpoint = Endpoint
	if e.routeMode == RouteUnicom {
		e.routeEndpoint = UnicomEndpoint
	}
}
func (e *Engine) endpoint() string {
	e.mu.Lock()
	defer e.mu.Unlock()
	// BaseURL is a local test override, never assigned from a server response.
	if e.BaseURL != Endpoint {
		return e.BaseURL
	}
	if e.routeEndpoint != "" {
		return e.routeEndpoint
	}
	return Endpoint
}
func (e *Engine) acceptsEndpoint(endpoint string) bool {
	if e.BaseURL != Endpoint {
		return endpoint == e.BaseURL
	}
	return trustedEndpoint(endpoint)
}
func (e *Engine) RouteMode() string { e.mu.Lock(); defer e.mu.Unlock(); return e.routeMode }
func (e *Engine) publishRoute(message string) {
	if ui, ok := e.UI.(routeUI); ok {
		e.mu.Lock()
		info := RouteInfo{Mode: e.routeMode, Active: routeName(e.routeEndpoint), Message: message}
		e.mu.Unlock()
		ui.RouteInfo(info)
	}
}

// Changing a route never replays a command. Reject switching during local work;
// the reconnect protocol reconciles completed results through the existing journal.
func (e *Engine) SetRoute(mode string) error {
	if !validRoute(mode) {
		return errors.New("无效的线路选择")
	}
	e.routeMu.Lock()
	defer e.routeMu.Unlock()
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.active != "" || e.updating {
		return errors.New("请等待当前操作或更新结束后再切换线路")
	}
	raw, _ := json.Marshal(routeSettings{Mode: mode})
	e.Store.mu.Lock()
	err := e.Store.write("routes.bin", raw)
	e.Store.mu.Unlock()
	if err != nil {
		return errors.New("无法保存线路设置")
	}
	e.routeMode = mode
	e.routeEpoch++
	e.routeFailed = ""
	e.routeSwitching = true
	if e.sessionCancel != nil {
		e.sessionCancel()
	}
	if e.connection != nil {
		e.connection.Close()
	}
	return nil
}

// Show only local error categories, numeric OS errors and HTTP status. Proxy
// messages and WebSocket close reasons can contain arbitrary remote text.
func probeFailure(stage string, err error, response *http.Response) string {
	var dns *net.DNSError
	var errno syscall.Errno
	var network net.Error
	var cert *tls.CertificateVerificationError
	if errors.As(err, &dns) {
		stage = "DNS 解析"
	}
	switch {
	case response != nil:
		return fmt.Sprintf("%s：HTTP %d", stage, response.StatusCode)
	case errors.As(err, &errno):
		return fmt.Sprintf("%s：%s (%d)", stage, errno.Error(), errno)
	case errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &network) && network.Timeout()):
		return stage + "：超时"
	case errors.As(err, &cert):
		return stage + "：证书校验失败"
	case dns != nil && dns.IsNotFound:
		return stage + "：找不到域名"
	}
	return stage + "失败"
}

// Probe real TLS + WebSocket upgrade + ping/pong, without sending credentials.
func (e *Engine) probeRoute(parent context.Context, endpoint string) routeProbe {
	started := time.Now()
	ctx, cancel := context.WithTimeout(parent, 4*time.Second)
	defer cancel()
	dialer := e.dialer
	dialer.HandshakeTimeout = 4 * time.Second
	stage := "TCP 连接"
	ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{
		TLSHandshakeStart: func() { stage = "TLS 握手" },
		TLSHandshakeDone: func(_ tls.ConnectionState, err error) {
			if err == nil {
				stage = "WebSocket 握手"
			}
		},
	})
	conn, response, err := dialer.DialContext(ctx, strings.Replace(endpoint, "https://", "wss://", 1)+"/transport/probe", http.Header{})
	if response != nil && response.Body != nil {
		response.Body.Close()
	}
	result := routeProbe{endpoint: endpoint, err: err}
	if err != nil {
		result.detail = probeFailure(stage, err, response)
		return result
	}
	defer conn.Close()
	deadline, _ := ctx.Deadline()
	conn.SetReadLimit(1024)
	conn.SetWriteDeadline(deadline)
	conn.SetReadDeadline(deadline)
	done := make(chan struct{})
	defer close(done)
	go func() {
		select {
		case <-ctx.Done():
			conn.Close()
		case <-done:
		}
	}()
	if err = conn.WriteMessage(1, []byte("ping")); err != nil {
		result.err = err
		result.detail = probeFailure("发送 ping", err, nil)
		return result
	}
	var value struct {
		Type  string `json:"type"`
		Scope string `json:"scope"`
	}
	if err = conn.ReadJSON(&value); err != nil {
		result.err = err
		result.detail = probeFailure("读取 pong", err, nil)
		return result
	}
	if value.Type != "pong" || value.Scope != "transport-probe" {
		result.detail = "pong 内容无效"
		result.err = errors.New(result.detail)
		return result
	}
	result.elapsed = time.Since(started)
	return result
}
func (e *Engine) selectRoute(ctx context.Context) error {
	if e.BaseURL != Endpoint {
		return nil
	}
	e.routeMu.Lock()
	defer e.routeMu.Unlock()
	e.mu.Lock()
	mode, failed, failedAt := e.routeMode, e.routeFailed, e.routeFailedAt
	e.mu.Unlock()
	endpoints := []string{Endpoint, UnicomEndpoint}
	if mode == RouteMobile {
		endpoints = []string{Endpoint}
	}
	if mode == RouteUnicom {
		endpoints = []string{UnicomEndpoint}
	}
	e.publishRoute("正在检测线路…")
	results := make(chan routeProbe, len(endpoints))
	for _, endpoint := range endpoints {
		go func(url string) { results <- e.probeRoute(ctx, url) }(endpoint)
	}
	var available []routeProbe
	descriptions := []string{}
	for range endpoints {
		r := <-results
		if r.err == nil {
			available = append(available, r)
			descriptions = append(descriptions, routeName(r.endpoint)+" "+r.elapsed.Round(time.Millisecond).String())
		} else {
			descriptions = append(descriptions, routeName(r.endpoint)+" 不可用（"+r.detail+"）")
		}
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if len(available) == 0 {
		e.publishRoute(strings.Join(descriptions, "；"))
		return errors.New("所选线路不可用，正在重试")
	}
	sort.SliceStable(available, func(i, j int) bool {
		// A healthy probe does not prove the authenticated session works. Prefer
		// another working entry briefly after a session failure to avoid a loop.
		cooling := time.Since(failedAt) < time.Minute
		a, b := cooling && available[i].endpoint == failed, cooling && available[j].endpoint == failed
		if a != b {
			return !a
		}
		return available[i].elapsed < available[j].elapsed
	})
	e.mu.Lock()
	e.routeEndpoint = available[0].endpoint
	e.routePrepared = e.routeEpoch
	e.mu.Unlock()
	e.publishRoute(strings.Join(descriptions, "；") + " · 当前" + routeName(available[0].endpoint))
	return nil
}

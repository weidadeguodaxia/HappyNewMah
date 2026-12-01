package client

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/netip"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const networkChunk = 32768
const networkMaxBytes = 512 * 1024 * 1024
const networkMaxStreams = 8

type proxyMessage struct {
	Type     string `json:"type"`
	StreamID string `json:"streamId"`
	Host     string `json:"host,omitempty"`
	Port     int    `json:"port,omitempty"`
	Seq      int64  `json:"seq,omitempty"`
	Data     string `json:"data,omitempty"`
}
type networkFrame struct {
	seq  int64
	data []byte
	eof  bool
}
type networkStream struct {
	id         string
	ctx        context.Context
	cancel     context.CancelFunc
	closed     atomic.Bool
	readEOF    atomic.Bool
	writeEOF   atomic.Bool
	receiveEOF bool
	mu         sync.Mutex
	conn       net.Conn
	incoming   chan networkFrame
	acks       chan int64
	receiveSeq int64
	received   int64
}

// A proxy could otherwise bypass the file boundary via local web services.
func (e *Engine) NetworkEnabled() bool {
	if !e.networkEnabled.Load() || e.networkPolicyChanging.Load() {
		return false
	}
	if !nativeDesktopPermissions {
		return true
	}
	p := e.permissions.Load()
	return p != nil && !boundedPermissions(p, e.Unattended())
}
func (e *Engine) SetNetworkEnabled(value bool) {
	if e.credentials().Token == "" {
		value = false
	}
	e.networkEnabled.Store(value)
	if !value {
		e.closeNetworkStreams()
	}
	go func() { _ = e.sendHeartbeat() }()
}
func (e *Engine) networkStatus() map[string]any {
	return map[string]any{"protocol": 1, "enabled": e.NetworkEnabled()}
}
func (e *Engine) closeNetworkStreams() {
	e.networkMu.Lock()
	streams := make([]*networkStream, 0, len(e.networkStreams))
	for _, s := range e.networkStreams {
		streams = append(streams, s)
	}
	e.networkMu.Unlock()
	for _, s := range streams {
		e.closeNetworkStream(s, "DEVICE_PROXY_CLOSED", true)
	}
}
func (e *Engine) closeNetworkStream(s *networkStream, reason string, notify bool) {
	if s.closed.Swap(true) {
		return
	}
	s.cancel()
	s.mu.Lock()
	if s.conn != nil {
		_ = s.conn.Close()
	}
	s.mu.Unlock()
	e.networkMu.Lock()
	if e.networkStreams[s.id] == s {
		delete(e.networkStreams, s.id)
	}
	e.networkMu.Unlock()
	if notify {
		go func() {
			m := map[string]any{"type": "proxy.close", "streamId": s.id}
			if reason != "" {
				m["error"] = reason
			}
			_ = e.send(m)
		}()
	}
}

var blockedNetworkPrefixes = func() []netip.Prefix {
	// IsGlobalUnicast alone permits private and special-use addresses in Go.
	values := []string{"0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20"}
	result := make([]netip.Prefix, 0, len(values))
	for _, value := range values {
		result = append(result, netip.MustParsePrefix(value))
	}
	return result
}()

func publicNetworkAddress(address netip.Addr) bool {
	if !address.IsValid() || address.Zone() != "" {
		return false
	}
	address = address.Unmap()
	if !address.IsGlobalUnicast() || address.IsPrivate() || address.IsLoopback() || address.IsLinkLocalUnicast() {
		return false
	}
	if address.Is6() && !netip.MustParsePrefix("2000::/3").Contains(address) {
		return false
	}
	for _, block := range blockedNetworkPrefixes {
		if block.Contains(address) {
			return false
		}
	}
	return true
}
func validNetworkHost(host string) bool {
	if len(host) == 0 || len(host) > 253 || host != strings.TrimSpace(host) {
		return false
	}
	if address, err := netip.ParseAddr(host); err == nil {
		return publicNetworkAddress(address)
	}
	host = strings.TrimSuffix(strings.ToLower(host), ".")
	if !strings.Contains(host, ".") || strings.HasSuffix(host, ".localhost") || strings.HasSuffix(host, ".local") || strings.HasSuffix(host, ".internal") {
		return false
	}
	for _, label := range strings.Split(host, ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for _, c := range label {
			if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '-') {
				return false
			}
		}
	}
	return true
}

// The resolver's entire answer is checked. The dial uses a checked literal IP,
// so a DNS change cannot redirect the second lookup into a private network.
type networkResolver interface {
	LookupNetIP(context.Context, string, string) ([]netip.Addr, error)
}

func resolvePublicNetwork(ctx context.Context, host string, resolver networkResolver) ([]netip.Addr, error) {
	if !validNetworkHost(host) {
		return nil, errors.New("DEVICE_PROXY_PRIVATE_ADDRESS")
	}
	addresses, err := resolver.LookupNetIP(ctx, "ip", host)
	if err != nil || len(addresses) == 0 || len(addresses) > 64 {
		return nil, errors.New("DEVICE_PROXY_DNS_FAILED")
	}
	for _, ip := range addresses {
		if !publicNetworkAddress(ip) {
			return nil, errors.New("DEVICE_PROXY_PRIVATE_ADDRESS")
		}
	}
	return addresses, nil
}
func dialPublicNetwork(ctx context.Context, host string, port int) (net.Conn, error) {
	if port != 80 && port != 443 {
		return nil, errors.New("DEVICE_PROXY_DESTINATION")
	}
	lookup, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	addresses, err := resolvePublicNetwork(lookup, host, net.DefaultResolver)
	if err != nil {
		return nil, err
	}
	dialer := net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}
	for _, ip := range addresses {
		conn, err := dialer.DialContext(lookup, "tcp", net.JoinHostPort(ip.String(), strconv.Itoa(port)))
		if err == nil {
			return conn, nil
		}
	}
	return nil, errors.New("DEVICE_PROXY_CONNECT_FAILED")
}

func (e *Engine) handleNetwork(ctx context.Context, raw json.RawMessage) error {
	var m proxyMessage
	if json.Unmarshal(raw, &m) != nil || !uuidPattern.MatchString(m.StreamID) {
		return errors.New("网络代理消息格式无效")
	}
	if m.Type == "proxy.open" {
		if !e.NetworkEnabled() || (e.protocolTestOnly && !e.protocolTestNetwork) || !validNetworkHost(m.Host) || (m.Port != 80 && m.Port != 443) {
			return e.send(map[string]any{"type": "proxy.close", "streamId": m.StreamID, "error": "DEVICE_PROXY_DISABLED_OR_DESTINATION"})
		}
		e.networkMu.Lock()
		if e.networkStreams == nil {
			e.networkStreams = make(map[string]*networkStream)
		}
		if !e.NetworkEnabled() || e.networkStreams[m.StreamID] != nil || len(e.networkStreams) >= networkMaxStreams {
			e.networkMu.Unlock()
			return e.send(map[string]any{"type": "proxy.close", "streamId": m.StreamID, "error": "DEVICE_PROXY_LIMIT"})
		}
		streamCtx, cancel := context.WithTimeout(ctx, 30*time.Minute)
		s := &networkStream{id: m.StreamID, ctx: streamCtx, cancel: cancel, incoming: make(chan networkFrame, 2), acks: make(chan int64, 1)}
		e.networkStreams[s.id] = s
		e.networkMu.Unlock()
		go e.runNetwork(s, m.Host, m.Port)
		return nil
	}
	e.networkMu.Lock()
	s := e.networkStreams[m.StreamID]
	e.networkMu.Unlock()
	if s == nil {
		return nil
	}
	if m.Type == "proxy.close" {
		e.closeNetworkStream(s, "", false)
		return nil
	}
	if !e.NetworkEnabled() || s.closed.Load() {
		e.closeNetworkStream(s, "DEVICE_PROXY_DISABLED", true)
		return nil
	}
	switch m.Type {
	case "proxy.data":
		data, err := base64.StdEncoding.Strict().DecodeString(m.Data)
		if s.receiveEOF || err != nil || len(data) < 1 || len(data) > networkChunk || m.Seq != s.receiveSeq+1 || s.received+int64(len(data)) > networkMaxBytes {
			e.closeNetworkStream(s, "DEVICE_PROXY_PROTOCOL", true)
			return nil
		}
		s.receiveSeq = m.Seq
		s.received += int64(len(data))
		select {
		case s.incoming <- networkFrame{seq: m.Seq, data: data}:
		default:
			e.closeNetworkStream(s, "DEVICE_PROXY_BACKPRESSURE", true)
		}
	case "proxy.eof":
		if s.receiveEOF {
			e.closeNetworkStream(s, "DEVICE_PROXY_PROTOCOL", true)
			return nil
		}
		s.receiveEOF = true
		select {
		case s.incoming <- networkFrame{eof: true}:
		default:
			e.closeNetworkStream(s, "DEVICE_PROXY_BACKPRESSURE", true)
		}
	case "proxy.ack":
		select {
		case s.acks <- m.Seq:
		default:
			e.closeNetworkStream(s, "DEVICE_PROXY_PROTOCOL", true)
		}
	default:
		return errors.New("不支持的网络代理消息")
	}
	return nil
}
func (e *Engine) runNetwork(s *networkStream, host string, port int) {
	conn, err := dialPublicNetwork(s.ctx, host, port)
	if err != nil {
		e.closeNetworkStream(s, err.Error(), true)
		return
	}
	e.serveNetwork(s, conn)
}

func (e *Engine) serveNetwork(s *networkStream, conn net.Conn) {
	s.mu.Lock()
	if s.closed.Load() || !e.NetworkEnabled() || s.ctx.Err() != nil {
		s.mu.Unlock()
		_ = conn.Close()
		e.closeNetworkStream(s, "DEVICE_PROXY_CLOSED", true)
		return
	}
	s.conn = conn
	s.mu.Unlock()
	if e.send(map[string]any{"type": "proxy.opened", "streamId": s.id}) != nil {
		e.closeNetworkStream(s, "DEVICE_PROXY_CLOSED", false)
		return
	}
	go func() { <-s.ctx.Done(); e.closeNetworkStream(s, "DEVICE_PROXY_CLOSED", true) }()
	go e.writeNetwork(s, conn)
	buffer := make([]byte, networkChunk)
	var seq, sent int64
	for {
		_ = conn.SetReadDeadline(time.Now().Add(120 * time.Second))
		n, readErr := conn.Read(buffer)
		if n > 0 {
			sent += int64(n)
			seq++
			if sent > networkMaxBytes || !e.NetworkEnabled() || s.closed.Load() {
				e.closeNetworkStream(s, "DEVICE_PROXY_LIMIT", true)
				return
			}
			if e.send(map[string]any{"type": "proxy.data", "streamId": s.id, "seq": seq, "data": base64.StdEncoding.EncodeToString(buffer[:n])}) != nil {
				e.closeNetworkStream(s, "DEVICE_PROXY_CLOSED", false)
				return
			}
			timer := time.NewTimer(120 * time.Second)
			var ok bool
			select {
			case received := <-s.acks:
				ok = received == seq
			case <-s.ctx.Done():
			case <-timer.C:
			}
			timer.Stop()
			if !ok {
				e.closeNetworkStream(s, "DEVICE_PROXY_ACK_FAILED", true)
				return
			}
		}
		if readErr != nil {
			if readErr != io.EOF {
				e.closeNetworkStream(s, "DEVICE_PROXY_READ_FAILED", true)
				return
			}
			if e.send(map[string]any{"type": "proxy.eof", "streamId": s.id}) != nil {
				e.closeNetworkStream(s, "DEVICE_PROXY_CLOSED", false)
				return
			}
			s.readEOF.Store(true)
			if s.writeEOF.Load() {
				e.closeNetworkStream(s, "", false)
			}
			return
		}
	}
}
func (e *Engine) writeNetwork(s *networkStream, conn net.Conn) {
	for {
		select {
		case <-s.ctx.Done():
			return
		case frame := <-s.incoming:
			if !e.NetworkEnabled() || s.closed.Load() {
				return
			}
			if frame.eof {
				half, ok := conn.(interface{ CloseWrite() error })
				if !ok || half.CloseWrite() != nil {
					e.closeNetworkStream(s, "DEVICE_PROXY_HALF_CLOSE_FAILED", true)
					return
				}
				s.writeEOF.Store(true)
				if s.readEOF.Load() {
					e.closeNetworkStream(s, "", false)
				}
				return
			}
			_ = conn.SetWriteDeadline(time.Now().Add(120 * time.Second))
			data := frame.data
			for len(data) > 0 {
				n, err := conn.Write(data)
				if err != nil || n < 1 {
					e.closeNetworkStream(s, "DEVICE_PROXY_WRITE_FAILED", true)
					return
				}
				data = data[n:]
			}
			if e.send(map[string]any{"type": "proxy.ack", "streamId": s.id, "seq": frame.seq}) != nil {
				e.closeNetworkStream(s, "DEVICE_PROXY_CLOSED", false)
				return
			}
		}
	}
}

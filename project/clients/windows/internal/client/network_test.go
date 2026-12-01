package client

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

type resolverAnswer []netip.Addr

func (r resolverAnswer) LookupNetIP(context.Context, string, string) ([]netip.Addr, error) {
	return r, nil
}

func TestNetworkPublicDestinationsAndAllDNSAnswers(t *testing.T) {
	for _, value := range []string{"127.0.0.1", "10.0.0.1", "172.16.1.1", "192.168.1.1", "100.100.100.200", "169.254.169.254", "198.18.0.1", "192.0.2.1", "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "2002:0a00:0001::", "2001:db8::1", "2001::1", "3fff::1", "255.255.255.255", "224.0.0.1"} {
		if publicNetworkAddress(netip.MustParseAddr(value)) {
			t.Fatalf("private or reserved address accepted: %s", value)
		}
	}
	for _, value := range []string{"1.1.1.1", "8.8.8.8", "2606:4700:4700::1111", "::ffff:1.1.1.1"} {
		if !publicNetworkAddress(netip.MustParseAddr(value)) {
			t.Fatalf("public address refused: %s", value)
		}
	}
	for _, host := range []string{"localhost", "test.local", "internal.internal", "example.com\r\nHost: x", "user@github.com", "example.com/path", "-bad.example", "example..com", "example.com:443"} {
		if validNetworkHost(host) {
			t.Fatal(host)
		}
	}
	mixed := resolverAnswer{netip.MustParseAddr("1.1.1.1"), netip.MustParseAddr("10.0.0.1")}
	if _, err := resolvePublicNetwork(context.Background(), "mixed.example", mixed); err == nil {
		t.Fatal("mixed public/private DNS accepted")
	}
	if _, err := resolvePublicNetwork(context.Background(), "public.example", mixed[:1]); err != nil {
		t.Fatal(err)
	}
}
func TestNetworkDefaultsOnForBoundClientsAndClosesExistingStreams(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	e := NewEngine(store, &testUI{}, &testPlatform{})
	if e.NetworkEnabled() {
		t.Fatal("network enabled by default")
	}
	e.SetNetworkEnabled(true)
	if e.NetworkEnabled() {
		t.Fatal("unbound computer enabled network sharing")
	}
	e.mu.Lock()
	e.creds = Credentials{Token: "token"}
	e.mu.Unlock()
	e.SetNetworkEnabled(true)
	if nativeDesktopPermissions {
		if e.NetworkEnabled() {
			t.Fatal("proxy available before rule sync")
		}
		e.permissions.Store(&devicePermissions{Revision: 1})
	}
	if !e.NetworkEnabled() || e.Enabled() {
		t.Fatal("network sharing tied to desktop control")
	}
	ctx, cancel := context.WithCancel(context.Background())
	a, b := net.Pipe()
	defer b.Close()
	s := &networkStream{id: testID, ctx: ctx, cancel: cancel, conn: a}
	e.networkStreams = map[string]*networkStream{testID: s}
	e.SetEnabled(false)
	if !e.NetworkEnabled() {
		t.Fatal("desktop switch disabled independent network permission")
	}
	e.SetNetworkEnabled(false)
	if !s.closed.Load() || ctx.Err() == nil {
		t.Fatal("network switch did not close live stream")
	}
	if _, err := b.Write([]byte("x")); err == nil {
		t.Fatal("closed tunnel still writable")
	}
	if err := store.SaveCredentials(Credentials{DeviceID: testID, Token: strings.Repeat("t", 43), Owner: "test"}); err != nil {
		t.Fatal(err)
	}
	fresh := NewEngine(store, &testUI{}, &testPlatform{})
	if fresh.NetworkEnabled() == nativeDesktopPermissions || fresh.Enabled() {
		t.Fatal("binding must not restore previously synced policy")
	}
	fresh.HTTP.Transport = &rejectingTransport{}
	fresh.Unbind()
	if fresh.NetworkEnabled() {
		t.Fatal("unbind did not revoke network access")
	}

}

// A real WebSocket and a separate byte-stream peer prove framing, ACK backpressure,
// full duplex and immediate local revocation without contacting an external site.
func TestNetworkWireRoundTripAndLocalRevocation(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	e := NewEngine(store, &testUI{}, &testPlatform{})
	e.mu.Lock()
	e.creds = Credentials{Token: "token"}
	e.mu.Unlock()
	e.networkEnabled.Store(true)
	e.permissions.Store(&devicePermissions{Revision: 1})
	peerReady := make(chan *websocket.Conn, 1)
	upgrader := websocket.Upgrader{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ws, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		peerReady <- ws
	}))
	defer server.Close()
	clientConn, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer clientConn.Close()
	peer := <-peerReady
	defer peer.Close()
	_ = peer.SetReadDeadline(time.Now().Add(3 * time.Second))
	e.mu.Lock()
	e.connection = clientConn
	e.ready = true
	e.mu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	s := &networkStream{id: testID, ctx: ctx, cancel: cancel, incoming: make(chan networkFrame, 2), acks: make(chan int64, 1)}
	e.networkStreams = map[string]*networkStream{testID: s}
	local, remote := net.Pipe()
	defer remote.Close()
	go e.serveNetwork(s, local)
	var opened proxyMessage
	if err = peer.ReadJSON(&opened); err != nil || opened.Type != "proxy.opened" {
		t.Fatalf("open: %+v %v", opened, err)
	}
	request := bytes.Repeat([]byte("r"), networkChunk)
	done := make(chan error, 1)
	go func() {
		value := make([]byte, len(request))
		_, err := io.ReadFull(remote, value)
		if err == nil && !bytes.Equal(value, request) {
			err = io.ErrUnexpectedEOF
		}
		done <- err
	}()
	data, _ := json.Marshal(proxyMessage{Type: "proxy.data", StreamID: testID, Seq: 1, Data: base64.StdEncoding.EncodeToString(request)})
	if err = e.handleNetwork(ctx, data); err != nil {
		t.Fatal(err)
	}
	var ack proxyMessage
	if err = peer.ReadJSON(&ack); err != nil || ack.Type != "proxy.ack" || ack.Seq != 1 {
		t.Fatalf("ack: %+v %v", ack, err)
	}
	if err = <-done; err != nil {
		t.Fatal(err)
	}
	response := bytes.Repeat([]byte("a"), networkChunk*2)
	go func() { _, err := remote.Write(response); done <- err }()
	for seq := int64(1); seq <= 2; seq++ {
		var frame proxyMessage
		if err = peer.ReadJSON(&frame); err != nil || frame.Type != "proxy.data" || frame.Seq != seq {
			t.Fatalf("data: %+v %v", frame, err)
		}
		decoded, err := base64.StdEncoding.DecodeString(frame.Data)
		if err != nil || !bytes.Equal(decoded, response[:networkChunk]) {
			t.Fatal("corrupt stream")
		}
		raw, _ := json.Marshal(proxyMessage{Type: "proxy.ack", StreamID: testID, Seq: seq})
		if err = e.handleNetwork(ctx, raw); err != nil {
			t.Fatal(err)
		}
	}
	if err = <-done; err != nil {
		t.Fatal(err)
	}
	e.SetNetworkEnabled(false)
	if !s.closed.Load() {
		t.Fatal("revocation left stream open")
	}
	_ = remote.SetWriteDeadline(time.Now().Add(time.Second))
	if _, err = remote.Write([]byte("must fail")); err == nil {
		t.Fatal("revoked proxy wrote bytes")
	}
}

func TestNetworkHalfCloseKeepsDelayedResponse(t *testing.T) {
	store, _ := NewStore(t.TempDir())
	e := NewEngine(store, &testUI{}, &testPlatform{})
	e.networkEnabled.Store(true)
	e.permissions.Store(&devicePermissions{Revision: 1})
	accepted := make(chan *websocket.Conn, 1)
	upgrader := websocket.Upgrader{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ws, err := upgrader.Upgrade(w, r, nil)
		if err == nil {
			accepted <- ws
		}
	}))
	defer server.Close()
	wire, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer wire.Close()
	peer := <-accepted
	defer peer.Close()
	_ = peer.SetReadDeadline(time.Now().Add(3 * time.Second))
	e.mu.Lock()
	e.connection = wire
	e.ready = true
	e.mu.Unlock()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	local, err := net.Dial("tcp", listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer local.Close()
	remote, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer remote.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	s := &networkStream{id: testID, ctx: ctx, cancel: cancel, incoming: make(chan networkFrame, 2), acks: make(chan int64, 1)}
	e.networkStreams = map[string]*networkStream{testID: s}
	go e.serveNetwork(s, local)
	var opening proxyMessage
	if err = peer.ReadJSON(&opening); err != nil || opening.Type != "proxy.opened" {
		t.Fatalf("opening %v %v", opening, err)
	}
	finished := make(chan error, 1)
	go func() {
		payload, err := io.ReadAll(remote)
		if err == nil && string(payload) != "request" {
			err = io.ErrUnexpectedEOF
		}
		if err == nil {
			time.Sleep(60 * time.Millisecond)
			_, err = remote.Write([]byte("delayed response"))
		}
		if err == nil {
			err = remote.(*net.TCPConn).CloseWrite()
		}
		finished <- err
	}()
	raw, _ := json.Marshal(proxyMessage{Type: "proxy.data", StreamID: testID, Seq: 1, Data: base64.StdEncoding.EncodeToString([]byte("request"))})
	if err = e.handleNetwork(ctx, raw); err != nil {
		t.Fatal(err)
	}
	var ack proxyMessage
	if err = peer.ReadJSON(&ack); err != nil || ack.Type != "proxy.ack" {
		t.Fatal("request not acknowledged", err)
	}
	raw, _ = json.Marshal(proxyMessage{Type: "proxy.eof", StreamID: testID})
	if err = e.handleNetwork(ctx, raw); err != nil {
		t.Fatal(err)
	}
	var response proxyMessage
	if err = peer.ReadJSON(&response); err != nil || response.Type != "proxy.data" {
		t.Fatalf("response truncated: %+v %v", response, err)
	}
	decoded, _ := base64.StdEncoding.DecodeString(response.Data)
	if string(decoded) != "delayed response" {
		t.Fatal("wrong delayed response")
	}
	raw, _ = json.Marshal(proxyMessage{Type: "proxy.ack", StreamID: testID, Seq: 1})
	if err = e.handleNetwork(ctx, raw); err != nil {
		t.Fatal(err)
	}
	var eof proxyMessage
	if err = peer.ReadJSON(&eof); err != nil || eof.Type != "proxy.eof" {
		t.Fatalf("remote EOF: %+v %v", eof, err)
	}
	if err = <-finished; err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 100 && !s.closed.Load(); i++ {
		time.Sleep(time.Millisecond)
	}
	if !s.closed.Load() {
		t.Fatal("both EOFs failed to release stream")
	}
}

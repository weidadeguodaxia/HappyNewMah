//go:build !windows

// This separate diagnostic binary does not implement Windows computer operations.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"happynewmah.local/windows-client/internal/client"
	"os"
	"os/signal"
	"strings"
	"time"
)

type testUI struct{}

func (testUI) Status(value string) {
	b, _ := json.Marshal(map[string]any{"protocolTestStatus": value})
	fmt.Println(string(b))
}
func (testUI) Binding(string)                       {}
func (testUI) Confirm(context.Context, string) bool { return false }
func main() {
	route := flag.String("route", client.RouteAuto, "auto, mobile, or unicom")
	network := flag.Bool("network", false, "opt in to real public HTTP/HTTPS proxy verification; desktop control stays off")
	duration := flag.Duration("duration", 3*time.Minute, "maximum protocol-check duration")
	flag.Parse()
	fmt.Fprintln(os.Stderr, "Protocol verification only: enter the one-use pairing code on stdin; only mock system.info can run.")
	reader := bufio.NewReader(os.Stdin)
	code, err := reader.ReadString('\n')
	if err != nil && len(code) == 0 {
		fmt.Fprintln(os.Stderr, "No code supplied")
		os.Exit(1)
	}
	root, err := os.MkdirTemp("", "hnm-protocol-check-")
	if err != nil {
		panic(err)
	}
	defer os.RemoveAll(root)
	store, err := client.NewStore(root)
	if err != nil {
		panic(err)
	}
	engine := client.NewEngine(store, testUI{}, client.NativePlatform{})
	engine.RestrictProtocolTest()
	if err := engine.SetRoute(*route); err != nil {
		panic(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), *duration)
	defer cancel()
	signals, stop := signal.NotifyContext(ctx, os.Interrupt)
	defer stop()
	if err := engine.Pair(signals, strings.TrimSpace(code)); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if *network {
		engine.EnableProtocolTestNetwork()
		engine.SetNetworkEnabled(true)
		fmt.Fprintln(os.Stderr, "Real public network proxy enabled for this diagnostic session; stdin: network off / network on.")
		go func() {
			scanner := bufio.NewScanner(reader)
			for scanner.Scan() {
				switch strings.TrimSpace(scanner.Text()) {
				case "network off":
					engine.SetNetworkEnabled(false)
				case "network on":
					engine.SetNetworkEnabled(true)
				}
			}
		}()
	} else {
		// This mock-only diagnostic advertises a real proxy only with --network.
		engine.SetNetworkEnabled(false)
		engine.SetEnabled(true)
	}
	defer engine.Unbind()
	engine.Run(signals)
}

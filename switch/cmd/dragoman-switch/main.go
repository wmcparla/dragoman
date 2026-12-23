// Command dragoman-switch runs on an OpenWrt switch and presents it to a UniFi Network controller as a UniFi switch
// (docs/switch.md in the dragoman repository).
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"syscall"

	"github.com/wmcparla/dragoman/switch/internal/agent"
	"github.com/wmcparla/dragoman/switch/internal/config"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

func main() {
	path := flag.String("c", config.Path, "the settings file (UCI)")
	check := flag.Bool("check", false, "check the settings file and exit")
	flag.Parse()
	logger := log.New(os.Stdout, "", 0) // procd hands stdout to syslog, which stamps the time

	cfg, err := config.Load(*path)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(78) // EX_CONFIG
	}
	if *check {
		fmt.Println("settings OK")
		return
	}
	if err := os.MkdirAll(cfg.StateDir, 0o700); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	state, err := agent.LoadState(cfg.StateDir)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	host := agent.OpenWrt{NetworkFile: "/etc/config/network"}
	tel := telemetry.Reader{Root: "/", Bridge: openwrt.BridgeDevice}
	a, err := agent.New(cfg, host, tel, state, logger)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	a.Run(ctx)
}

// Command dragoman-switch runs on an OpenWrt switch and presents it to a UniFi Network controller as a UniFi switch
// (docs/switch.md in the dragoman repository).
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"net"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/agent"
	"github.com/wmcparla/dragoman/switch/internal/config"
	"github.com/wmcparla/dragoman/switch/internal/detect"
	"github.com/wmcparla/dragoman/switch/internal/dot1x"
	"github.com/wmcparla/dragoman/switch/internal/exchange"
	"github.com/wmcparla/dragoman/switch/internal/lldp"
	"github.com/wmcparla/dragoman/switch/internal/loopguard"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/poe"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

func main() {
	path := flag.String("c", config.Path, "the settings file (UCI)")
	check := flag.Bool("check", false, "check the settings file and exit")
	fdb := flag.Bool("fdb", false, "print the MAC table the inform reports and exit")
	probe := flag.Bool("probe", false, "print the switch's board, chip, ports, features and free space, and exit; changes nothing")
	test := flag.Bool("test-features", false, "with -probe: also ask the driver to take test rules, on ports without a link, for a moment")
	flag.Parse()
	logger := log.New(os.Stdout, "", 0) // procd hands stdout to syslog, which stamps the time
	tel := telemetry.Reader{Root: "/", Bridge: openwrt.BridgeDevice}
	if *fdb {
		os.Exit(printFDB(tel))
	}

	if *probe {
		os.Exit(printProbe(tel, *path, *test))
	}

	cfg, err := config.Load(*path)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(78) // EX_CONFIG
	}
	layout, chip, notes, err := detect.Ports(tel, cfg.Ports)
	if err == nil {
		err = cfg.ResolveUplink(layout)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(78)
	}
	if *check {
		fmt.Println("settings OK")
		return
	}
	if err := os.MkdirAll(cfg.StateDir, 0o700); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	state, err := exchange.LoadState(cfg.StateDir)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	host := agent.OpenWrt{NetworkFile: "/etc/config/network"}
	logger.Printf("ports: %s", summary(layout))
	for _, n := range notes {
		logger.Printf("ports: %s", n)
	}
	var power poe.Source
	if cfg.PoE {
		if power = poe.Find(host.Ubus); power != nil {
			logger.Printf("PoE: %s", poeSummary(power, layout))
			if st, err := power.Read(); err == nil && power.InNetwork() {
				for i, p := range layout.Ports {
					_, layout.Ports[i].PSE = st.Ports[p.Netdev]
				}
			}
		}
	}
	if cfg.Backup != "" {
		layout.Solo = cfg.Uplinks()
	}
	features := findFeatures(cfg, layout, chip, host, tel, logger)
	nb := lldpService(cfg, layout, tel, logger)
	a, err := agent.New(cfg, layout, features, host, tel, nb, state, logger)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	a.MED = nb
	a.PoE = power
	loopsDone := make(chan struct{})
	if cfg.Apply { // it shuts ports: not in a dry run
		mac, _ := net.ParseMAC(cfg.MAC) // checked by config.Load
		loops := &loopguard.Service{MAC: mac, Links: loopguard.Kernel{}, Log: logger}
		a.Loops = loops
		if cfg.Backup != "" {
			backup := &loopguard.Backup{Main: cfg.Uplink, Port: cfg.Backup, Links: loopguard.Kernel{}, Forwarding: loopguard.PortForwards, Log: logger}
			a.Backup = backup
			go backup.Run(ctx)
		}
		go func() {
			defer close(loopsDone)
			if err := loops.Run(ctx); err != nil {
				logger.Printf("loop protection: not started: %v", err)
			}
		}()
	} else {
		close(loopsDone)
	}
	dot1xDone := make(chan struct{})
	if cfg.Apply && features.Dot1X {
		mac, _ := net.ParseMAC(cfg.MAC)
		auth := &dot1x.Service{MAC: dot1x.ParseMAC(mac), Name: nb.Local.SystemName, Bridge: host.Netlink, Wire: &dot1x.Sockets{},
			Gate: host.SetAuthorized, Old: tel.FDB, Changes: host.Changes, Log: logger}
		a.Dot1X = auth
		go func() {
			defer close(dot1xDone)
			auth.Run(ctx)
		}()
	} else {
		close(dot1xDone)
	}
	lldpDone := make(chan struct{})
	go func() {
		defer close(lldpDone)
		if err := nb.Run(ctx); err != nil {
			logger.Printf("lldp: not started: %v", err)
		}
	}()
	a.Run(ctx)
	late := time.After(3 * time.Second)
	for _, done := range []chan struct{}{lldpDone, loopsDone, dot1xDone} { // the goodbye frames and the shut ports, then exit
		select {
		case <-done:
		case <-late:
			return
		}
	}
}

// findFeatures finds what the switch does and logs it. A dry run changes nothing, so it tests nothing: what only a test
// can show is left out until apply is on.
func findFeatures(cfg config.Config, layout openwrt.Layout, chip detect.Switch, host agent.OpenWrt, tel telemetry.Reader,
	logger *log.Logger) openwrt.Features {
	q := detect.Request{Reader: tel, Layout: layout, Switch: chip, Uplink: cfg.Uplink, Set: cfg.Features, StateDir: cfg.StateDir}
	if cfg.Apply {
		q.Host, q.OwnRules = host, true
	}
	features, results := detect.Features(q)
	for _, r := range results {
		state := "off"
		if r.On {
			state = "on"
		}
		why := r.Why
		if why == "not tested" {
			why = "not tested in a dry run"
		}
		logger.Printf("feature %s: %s (%s)", r.Name, state, why)
	}
	return features
}

// lldpService is the LLDP sender and listener on every port: the switch's MAC, host name and, as a UniFi switch
// says it, "<version>, <model>".
func lldpService(cfg config.Config, layout openwrt.Layout, tel telemetry.Reader, logger *log.Logger) *lldp.Service {
	name := cfg.Hostname
	if name == "" {
		if sys, err := tel.System(); err == nil {
			name = sys.Hostname
		}
	}
	mac, _ := net.ParseMAC(cfg.MAC) // checked by config.Load
	s := &lldp.Service{Local: lldp.Local{MAC: mac, SystemName: name, SystemDescr: cfg.Version + ", " + cfg.Model},
		Transmit: cfg.LLDPTransmit, Log: logger}
	for i, dev := range layout.Netdevs() {
		s.Ports = append(s.Ports, lldp.Port{Netdev: dev, Name: fmt.Sprintf("Port %d", i+1)})
	}
	return s
}

// printFDB prints every learned address, one per line: port, VLAN ("-" when the entry has none), MAC, age in seconds
// ("-" when it is 0 or not known), and "static" for one added by hand. OpenWrt's image has no "bridge" tool.
func printFDB(tel telemetry.Reader) int {
	entries, err := tel.FDB()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	for _, e := range entries {
		vlan, age, static := "-", "-", ""
		if e.VLAN != 0 {
			vlan = fmt.Sprint(e.VLAN)
		}
		if e.Age != 0 {
			age = fmt.Sprint(e.Age)
		}
		if e.Static {
			static = " static"
		}
		fmt.Printf("%-6s %-4s %s %s%s\n", e.Netdev, vlan, e.MAC, age, static)
	}
	return 0
}

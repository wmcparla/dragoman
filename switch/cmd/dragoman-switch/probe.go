package main

import (
	"fmt"
	"os"
	"regexp"
	"slices"
	"strings"
	"syscall"

	"github.com/wmcparla/dragoman/switch/internal/agent"
	"github.com/wmcparla/dragoman/switch/internal/config"
	"github.com/wmcparla/dragoman/switch/internal/detect"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/poe"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// summary is the ports in runs of the same kind and speed: "26: lan1-lan24 copper 2500, lan25-lan26 sfp 10000".
func summary(l openwrt.Layout) string {
	var runs []string
	for i := 0; i < len(l.Ports); {
		j := i
		for j+1 < len(l.Ports) && l.Ports[j+1].Kind == l.Ports[i].Kind && l.Ports[j+1].Speed == l.Ports[i].Speed {
			j++
		}
		name := l.Ports[i].Netdev
		if j > i {
			name += "-" + l.Ports[j].Netdev
		}
		runs = append(runs, fmt.Sprintf("%s %s %d", name, l.Ports[i].Kind, l.Ports[i].Speed))
		i = j + 1
	}
	return fmt.Sprintf("%d: %s", len(l.Ports), strings.Join(runs, ", "))
}

// poeSummary is what a PoE source reads: "realtek-poe, 8 of the ports, budget 65 W, 2 delivering power".
func poeSummary(s poe.Source, l openwrt.Layout) string {
	st, err := s.Read()
	if err != nil {
		return fmt.Sprintf("%s: %v", s.Name(), err)
	}
	ports, delivering := 0, 0
	for _, dev := range l.Netdevs() {
		if p, ok := st.Ports[dev]; ok {
			ports++
			if p.Delivering {
				delivering++
			}
		}
	}
	budget := "budget not known"
	if st.Budget > 0 {
		budget = fmt.Sprintf("budget %.0f W", st.Budget)
	}
	return fmt.Sprintf("%s, %d of the ports, %s, %d delivering power", s.Name(), ports, budget, delivering)
}

var reDistrib = regexp.MustCompile(`DISTRIB_(RELEASE|REVISION|TARGET)='([^']*)'`)

// printProbe prints what a hardware report needs, and nothing that names the owner's network: no MAC, serial number,
// address or host name. It reads the settings file only for the ports and features set in it, and works without one.
// Only test (-test-features) touches the switch.
func printProbe(tel telemetry.Reader, path string, test bool) int {
	line := func(name, format string, a ...any) { fmt.Printf("%-14s %s\n", name, fmt.Sprintf(format, a...)) }
	orNone := func(s string) string {
		if s == "" {
			return "not known"
		}
		return s
	}
	line("board", "%s (%s)", orNone(tel.File("tmp/sysinfo/model")), orNone(tel.File("tmp/sysinfo/board_name")))
	release := map[string]string{}
	for _, m := range reDistrib.FindAllStringSubmatch(tel.File("etc/openwrt_release"), -1) {
		release[m[1]] = m[2]
	}
	line("openwrt", "%s %s, %s", orNone(release["RELEASE"]), release["REVISION"], orNone(release["TARGET"]))
	line("kernel", "%s %s %s", orNone(tel.File("proc/sys/kernel/osrelease")), tel.Machine(), tel.File("proc/sys/kernel/version"))

	settings, uplink := "read", ""
	cfg, err := config.Load(path)
	switch {
	case err == nil:
		uplink = cfg.Uplink
	case os.IsNotExist(err):
		settings = "none: everything below is as found"
	default: // the text of the error could hold an address
		settings = "has problems (run -check): everything below is as found"
	}
	line("settings", "%s", settings)

	layout, chip, notes, err := detect.Ports(tel, cfg.Ports)
	if err != nil {
		line("ports", "%v", err)
		return 1
	}
	line("switch chip", "%s", orNone(strings.Join(slices.DeleteFunc(slices.Clone(chip.Compatible), func(c string) bool {
		return !strings.HasSuffix(c, "-switch")
	}), " ")))
	line("ports", "%s", summary(layout))
	for _, n := range notes {
		line("", "%s", n)
	}
	line("largest MTU", "%d", layout.MaxMTU)
	bridge := "none called " + openwrt.BridgeDevice + ": the agent needs one (docs/switch.md)"
	if tel.Exists("sys/class/net", openwrt.BridgeDevice, "bridge") {
		in := 0
		for _, dev := range layout.Netdevs() {
			if tel.Exists("sys/class/net", openwrt.BridgeDevice, "brif", dev) {
				in++
			}
		}
		filtering := "off"
		if tel.File("sys/class/net", openwrt.BridgeDevice, "bridge/vlan_filtering") == "1" {
			filtering = "on"
		}
		bridge = fmt.Sprintf("%s, %d of the ports in it, VLAN filtering %s", openwrt.BridgeDevice, in, filtering)
	}
	line("bridge", "%s", bridge)

	q := detect.Request{Reader: tel, Layout: layout, Switch: chip, Uplink: uplink, Set: cfg.Features, StateDir: cfg.StateDir}
	if test {
		q.Host, q.StateDir = agent.OpenWrt{}, ""
	}
	_, results := detect.Features(q)
	for _, r := range results {
		state := "no"
		if r.On {
			state = "yes"
		}
		why := r.Why
		if why == "not tested" {
			state, why = "?", "not tested; -probe -test-features asks the driver"
		}
		line(r.Name, "%s (%s)", state, why)
	}
	power := "none found"
	if s := poe.Find(agent.OpenWrt{}.Ubus); s != nil {
		power = poeSummary(s, layout)
	}
	line("PoE", "%s", power)
	sensor := "none"
	if t, err := tel.Temperature(); err == nil {
		sensor = fmt.Sprintf("%d C", t.Celsius)
	}
	line("temperature", "%s", sensor)
	if sys, err := tel.System(); err == nil {
		line("memory", "%d MB, %d MB used", sys.MemTotal>>20, sys.MemUsed>>20)
	}
	where := "/overlay"
	if !tel.Exists("overlay") {
		where = "/"
	}
	var fs syscall.Statfs_t
	if err := syscall.Statfs(where, &fs); err == nil {
		line("free flash", "%d kB of %d kB (%s)", uint64(fs.Bavail)*uint64(fs.Bsize)>>10, fs.Blocks*uint64(fs.Bsize)>>10, where)
	}
	return 0
}

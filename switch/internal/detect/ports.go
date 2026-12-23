// Package detect reads from the running switch what the agent needs to know about it: its ports (Ports) and what its
// driver does in the chip (Features). docs/switch.md, "Which ports" and "Which features".
package detect

import (
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// PortSettings is what the settings file says about the ports; empty for all from the switch.
type PortSettings struct {
	Names []string           // option ports: the netdevs in UniFi port order
	Ports []openwrt.PortInfo // list port: a port's kind and speed; Kind "" or Speed 0 is left as found
}

// Switch is the switch chip as the kernel names it.
type Switch struct {
	DSA        bool     // the ports belong to a DSA driver
	Compatible []string // the chip's device-tree names, "realtek,rtl9301-switch" first
}

// otto says the driver is OpenWrt's for the Realtek RTL838x, RTL839x, RTL930x and RTL931x.
func (s Switch) otto() bool { return s.is("realtek,rtl83") || s.is("realtek,rtl93") }

func (s Switch) is(prefix string) bool {
	return s.DSA && slices.ContainsFunc(s.Compatible, func(c string) bool {
		return strings.HasPrefix(c, prefix) && strings.HasSuffix(c, "-switch")
	})
}

var reLan = regexp.MustCompile(`^lan(\d+)$`)

// lanOrder sorts lan1, lan2 ... lan10 by number, then any other name by its text.
func lanOrder(a, b string) int {
	na, nb := lanNumber(a), lanNumber(b)
	switch {
	case na >= 0 && nb >= 0 && na != nb:
		return na - nb
	case na >= 0 && nb < 0:
		return -1
	case na < 0 && nb >= 0:
		return 1
	}
	return strings.Compare(a, b)
}

func lanNumber(name string) int {
	m := reLan.FindStringSubmatch(name)
	if m == nil {
		return -1
	}
	n, err := strconv.Atoi(m[1])
	if err != nil {
		return -1
	}
	return n
}

// Ports is the switch's ports and the chip they belong to. notes says what was assumed rather than read. The ports are
// the DSA netdevs named lan*, as OpenWrt's own first-boot script takes them; without a DSA driver, the netdevs named lan
// and a number.
func Ports(r telemetry.Reader, set PortSettings) (l openwrt.Layout, sw Switch, notes []string, err error) {
	all, err := r.Netdevs()
	if err != nil {
		return l, sw, nil, err
	}
	var dsa, plain []string
	for _, dev := range all {
		switch {
		case !strings.HasPrefix(dev, "lan"):
		case slices.Contains(strings.Split(r.File("sys/class/net", dev, "uevent"), "\n"), "DEVTYPE=dsa"):
			dsa = append(dsa, dev)
		case reLan.MatchString(dev):
			plain = append(plain, dev)
		}
	}
	names := dsa
	if len(names) == 0 {
		names = plain
	}
	slices.SortStableFunc(names, lanOrder)
	if len(set.Names) > 0 {
		for _, n := range set.Names {
			if !slices.Contains(all, n) {
				return l, sw, nil, fmt.Errorf("ports: the switch has no network device %q", n)
			}
		}
		names = set.Names
	}
	if len(names) == 0 {
		return l, sw, nil, fmt.Errorf("ports: no network device named lan1, lan2 and so on; name the ports in option ports")
	}
	first := names[0]
	sw.DSA = slices.Contains(dsa, first) || strings.Contains(r.File("sys/class/net", first, "uevent"), "DEVTYPE=dsa")
	sw.Compatible = r.Strings("sys/class/net", first, "device/of_node/compatible")
	if !sw.DSA {
		notes = append(notes, "the ports do not belong to a switch chip's driver: no feature is taken to be done in hardware")
	}
	assumed := map[string][]string{} // note: the ports it is about
	var kinds []string
	for _, dev := range names {
		p, note := port(r, sw, dev)
		if i := slices.IndexFunc(set.Ports, func(s openwrt.PortInfo) bool { return s.Netdev == dev }); i >= 0 {
			if set.Ports[i].Kind != "" {
				p.Kind, note = set.Ports[i].Kind, ""
			}
			if set.Ports[i].Speed != 0 {
				p.Speed, note = set.Ports[i].Speed, ""
			}
		}
		if note != "" {
			if assumed[note] == nil {
				kinds = append(kinds, note)
			}
			assumed[note] = append(assumed[note], dev)
		}
		l.Ports = append(l.Ports, p)
	}
	for _, note := range kinds {
		notes = append(notes, strings.Join(assumed[note], " ")+": "+note)
	}
	for _, s := range set.Ports {
		if l.PortIndex(s.Netdev) == 0 {
			return l, sw, nil, fmt.Errorf("port %q: not one of the switch's ports (%s)", s.Netdev, strings.Join(names, " "))
		}
	}
	mtus, err := r.MaxMTUs()
	if err != nil {
		return l, sw, append(notes, fmt.Sprintf("the largest MTU is not known: %v", err)), nil
	}
	for i, dev := range names {
		if i == 0 || mtus[dev] < l.MaxMTU {
			l.MaxMTU = mtus[dev]
		}
	}
	return l, sw, notes, nil
}

// port finds one port's kind and speed. note is what had to be assumed.
//
// Kind: a device-tree port with an sfp is a cage; one with a PHY (phy-handle) is copper unless the PHY does fibre only;
// one with neither but a serial phy-mode is a cage without a module reader. Without a device tree the link modes decide.
//
// Speed: a copper port's fastest twisted-pair mode. A cage's modes say nothing: they change with the module in it (an
// empty 10G cage lists 1G only), so its speed is the chip's, 10G on RTL93xx and 1G on RTL83xx.
func port(r telemetry.Reader, sw Switch, dev string) (openwrt.PortInfo, string) {
	p := openwrt.PortInfo{Netdev: dev, Kind: openwrt.Copper}
	node := []string{"sys/class/net", dev, "of_node"}
	has := func(prop string) bool { return r.Exists(append(slices.Clone(node), prop)...) }
	modes, err := r.SupportedModes(dev)
	note := ""
	switch {
	case has("sfp"):
		p.Kind = openwrt.SFP
	case has("phy-handle"):
		if err == nil && modes.FIBRE && !modes.TP {
			p.Kind = openwrt.SFP
		} else if modes.FIBRE && modes.TP {
			note = "a combo port (copper and SFP): taken as copper"
		}
	case r.Exists(node...):
		mode := strings.Join(r.Strings(append(slices.Clone(node), "phy-mode")...), "")
		if strings.HasSuffix(mode, "base-x") || strings.HasSuffix(mode, "base-r") {
			p.Kind = openwrt.SFP
		} else {
			note = fmt.Sprintf("no PHY and no SFP cage in the device tree (phy-mode %q): taken as copper", mode)
		}
	case err == nil && modes.FIBRE && !modes.TP:
		p.Kind = openwrt.SFP
	}
	if p.Kind == openwrt.SFP {
		switch {
		case sw.is("realtek,rtl93"):
			p.Speed = 10000
		case sw.is("realtek,rtl83"):
			p.Speed = 1000
		default:
			p.Speed = 1000
			if modes.Fibre >= 10000 {
				p.Speed = 10000
			}
			note = fmt.Sprintf("speed of the SFP cage not known: taken as %d", p.Speed)
		}
		return p, note
	}
	p.Speed = modes.Copper
	if err != nil || p.Speed == 0 {
		p.Speed = 1000
		note = "speed not known: taken as 1000"
	}
	return p, note
}

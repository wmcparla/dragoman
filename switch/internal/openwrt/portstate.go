package openwrt

import (
	"fmt"
	"slices"
	"strconv"
)

// speedOptions sets the speed, duplex and autoneg of one port (docs/openwrt.md, "Port state").
//
// Forced 10/100/1000 on copper and any speed of a cage are autoneg '0'; 2500 and up on copper have no forced mode,
// so they are autoneg '1' with that speed alone advertised. Any other speed is left on auto with a note, and
// everything else is autoneg '1', so a port that was forced comes back to auto.
func speedOptions(s *Section, p *Port, l Layout, idx int, notes *[]string) {
	if p.Keys["autoneg"] != "disabled" || p.Keys["speed"] == "" {
		s.set("autoneg", 1)
		return
	}
	speed, err := strconv.Atoi(p.Keys["speed"])
	if err != nil || !slices.Contains(l.Speeds(idx), speed) {
		*notes = append(*notes, fmt.Sprintf("port %d: speed %s not possible on %s; left on auto", idx, p.Keys["speed"], l.Netdev(idx)))
		s.set("autoneg", 1)
		return
	}
	full := p.Keys["duplex"] == "enabled"
	if !full && speed > 100 {
		*notes = append(*notes, fmt.Sprintf("port %d: half duplex at %d is not possible; full duplex", idx, speed))
		full = true
	}
	forced := !(l.Kind(idx) == Copper && speed > 1000)
	s.set("autoneg", b2i(!forced)).set("speed", speed).set("duplex", b2i(full))
}

// flowOptions sets a port's pause frames both ways (switch.port.N.flowctrl=enabled) or not at all. Left alone, a port uses
// them whenever the other end offers to, so off has to be written too. A copper port offers them to the other end; a cage
// and a forced speed negotiate nothing that can be relied on, so there they are simply on or off.
func flowOptions(s *Section, p *Port, l Layout, idx int) {
	on := b2i(p.Keys["flowctrl"] == "enabled")
	if l.Kind(idx) == Copper && slices.Equal(s.Get("autoneg"), []string{"1"}) {
		s.set("pause", on).set("asym_pause", 0)
		return
	}
	s.set("rxpause", on).set("txpause", on)
}

// PortEnabled says whether the controller has a port enabled.
func PortEnabled(cfg Cfg, l Layout, netdev string) bool {
	idx := l.PortIndex(netdev)
	return idx != 0 && cfg.port(idx).Keys["status"] != "disabled"
}

func b2i(b bool) int {
	if b {
		return 1
	}
	return 0
}

// portSections is one device section per mapped port, in UniFi port order: status=disabled is enabled '0' (netifd
// takes the port down), every other port enabled '1'. isolation=enabled is isolate '1' (the bridge's isolated
// port: it reaches only ports that are not isolated, as UniFi's port isolation), and isolate '0' when the controller
// sends the key otherwise; without the key (a controller that does not see the claim) nothing is written. Every port
// gets the same mtu (portMTU). The port's name has no place in UCI and is not translated.
// A member of an aggregation gets no isolation: the bond is the bridge port, and has it.
func portSections(cfg Cfg, l Layout, lags map[int]LAG, notes *[]string) []Section {
	var out []Section
	power := PoEWanted(cfg, l, notes)
	mtu := portMTU(cfg, l.MaxMTU, notes)
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		s := newSection(l.Netdev(idx), "device").set("name", l.Netdev(idx)).set("enabled", b2i(p.Keys["status"] != "disabled"))
		speedOptions(s, p, l, idx, notes)
		if cfg.FlowControl {
			flowOptions(s, p, l, idx)
		}
		if v, ok := p.Keys["isolation"]; ok && lags[idx].Ports == nil {
			s.set("isolate", b2i(v == "enabled"))
		}
		if on, ok := power[l.Netdev(idx)]; ok && l.Ports[idx-1].PSE {
			s.set("pse", b2i(on))
		}
		if mtu > 0 {
			s.set("mtu", mtu)
		}
		if lags[idx].Ports == nil {
			multicastPort(s, cfg, l, idx, notes)
		}
		if cfg.dot1xMode(idx) != "" {
			s.set("auth", 1) // netifd gives the port no VLAN until the agent, in control of it, says so
		}
		out = append(out, *s)
	}
	return out
}

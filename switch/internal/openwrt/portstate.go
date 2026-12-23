package openwrt

import (
	"fmt"
	"slices"
	"strconv"
)

// speedOptions sets the speed, duplex and autoneg of one port (docs/openwrt.md, "Port state").
//
// Forced 10/100/1000 on copper and 1000/10000 on an SFP+ cage are autoneg '0'; 2500 on copper has no forced mode,
// so it is autoneg '1' with that speed alone advertised. Any other speed is left on auto with a note, and
// everything else is autoneg '1', so a port that was forced comes back to auto.
func speedOptions(s *Section, p *Port, idx int, notes *[]string) {
	kind := Kind(idx)
	if p.Keys["autoneg"] != "disabled" || p.Keys["speed"] == "" {
		s.set("autoneg", 1)
		return
	}
	speed, err := strconv.Atoi(p.Keys["speed"])
	if err != nil || !slices.Contains(Speeds[kind], speed) {
		*notes = append(*notes, fmt.Sprintf("port %d: speed %s not possible on %s; left on auto", idx, p.Keys["speed"], Netdev(idx)))
		s.set("autoneg", 1)
		return
	}
	full := p.Keys["duplex"] == "enabled"
	if !full && speed > 100 {
		*notes = append(*notes, fmt.Sprintf("port %d: half duplex at %d is not possible; full duplex", idx, speed))
		full = true
	}
	forced := !(kind == Copper && speed == 2500)
	s.set("autoneg", b2i(!forced)).set("speed", speed).set("duplex", b2i(full))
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
func portSections(cfg Cfg, notes *[]string) []Section {
	var out []Section
	mtu := portMTU(cfg, notes)
	for idx := 1; idx <= NumPorts; idx++ {
		p := cfg.port(idx)
		s := newSection(Netdev(idx), "device").set("name", Netdev(idx)).set("enabled", b2i(p.Keys["status"] != "disabled"))
		speedOptions(s, p, idx, notes)
		if v, ok := p.Keys["isolation"]; ok {
			s.set("isolate", b2i(v == "enabled"))
		}
		if mtu > 0 {
			s.set("mtu", mtu)
		}
		out = append(out, *s)
	}
	return out
}

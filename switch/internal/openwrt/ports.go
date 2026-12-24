// Package openwrt turns UniFi's system_cfg into `uci batch` text for /etc/config/network, and plans how to get
// from the switch's current network config to it (docs/switch.md).
//
// The translators (cfg, uci, vlan, portstate, stp, network) are a port of agent/openwrt_*.py, with the same
// output for the same input; the tests are ported from tests/test_openwrt.py. The rest (show, plan, features) is the
// on-switch agent's own: reading `uci show network`, the takeover of existing sections and the management check.
package openwrt

// Port kinds.
const (
	Copper = "copper"
	SFP    = "sfp"
)

// PortInfo is one switch port.
type PortInfo struct {
	Netdev string // lan1
	Kind   string // Copper or SFP
	Speed  int    // the fastest it can do, Mbit/s
	PSE    bool   // its PoE is netifd's to switch, by the `pse` option of its device section
}

// Layout is the switch's ports in UniFi port order: port 1 first. It is read from the switch (package detect).
type Layout struct {
	Ports []PortInfo
	// MaxMTU is the largest MTU the driver takes on every port, 0 when not known.
	MaxMTU int
	// Solo is the netdevs that never join an aggregation: the uplinks, when there is a backup uplink.
	Solo []string
}

// NumPorts is the number of UniFi ports.
func (l Layout) NumPorts() int { return len(l.Ports) }

// Netdev is the netdev of UniFi port idx, or "" for an index the switch does not have.
func (l Layout) Netdev(idx int) string {
	if idx < 1 || idx > len(l.Ports) {
		return ""
	}
	return l.Ports[idx-1].Netdev
}

// Kind is Copper or SFP for a port, or "" for an index the switch does not have.
func (l Layout) Kind(idx int) string {
	if idx < 1 || idx > len(l.Ports) {
		return ""
	}
	return l.Ports[idx-1].Kind
}

// Netdevs is every port's netdev, in UniFi port order.
func (l Layout) Netdevs() []string {
	out := make([]string, 0, len(l.Ports))
	for _, p := range l.Ports {
		out = append(out, p.Netdev)
	}
	return out
}

// PortIndex is the UniFi index of a netdev, or 0 for one that is not a port.
func (l Layout) PortIndex(netdev string) int {
	for i, p := range l.Ports {
		if p.Netdev == netdev {
			return i + 1
		}
	}
	return 0
}

// Speeds is what the controller's forced speed can hold a port to (Mbit/s). 2.5G BASE-T and up have no forced mode: they
// are held by advertising that speed alone, with autonegotiation on. A 10G cage is 1000 or 10000: 2.5G in one is not
// offered, as no module has been tried.
func (l Layout) Speeds(idx int) []int {
	if idx < 1 || idx > len(l.Ports) {
		return nil
	}
	p := l.Ports[idx-1]
	steps := []int{10, 100, 1000, 2500, 5000, 10000}
	if p.Kind == SFP {
		steps = []int{1000, 10000}
		if p.Speed == 2500 {
			steps = []int{1000, 2500}
		}
	}
	var out []int
	for _, s := range steps {
		if s <= p.Speed {
			out = append(out, s)
		}
	}
	return out
}

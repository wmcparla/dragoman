// Package openwrt turns UniFi's system_cfg into `uci batch` text for /etc/config/network, and plans how to get
// from the switch's current network config to it (docs/switch.md).
//
// The translators (ports, cfg, uci, vlan, portstate, stp, network) are a port of agent/openwrt_*.py, with the same
// output for the same input; the tests are ported from tests/test_openwrt.py. The rest (show, plan) is the
// on-switch agent's own: reading `uci show network`, the takeover of hand-made sections and the management check.
package openwrt

import "fmt"

// Port kinds.
const (
	Copper = "copper"
	SFP    = "sfp"
)

// NumPorts is the number of UniFi ports: lan1-lan24 copper (2.5G), lan25-lan26 SFP+.
const NumPorts = 26

// Speeds (Mbit/s) a port can be held to by the controller's forced speed. 2.5G BASE-T has no forced mode: it is
// held by advertising that speed alone, with autonegotiation on.
var Speeds = map[string][]int{Copper: {10, 100, 1000, 2500}, SFP: {1000, 10000}}

// Netdev is the netdev of UniFi port idx, or "" for an index the table does not have.
func Netdev(idx int) string {
	if idx < 1 || idx > NumPorts {
		return ""
	}
	return fmt.Sprintf("lan%d", idx)
}

// Kind is Copper or SFP for a port in the table.
func Kind(idx int) string {
	if idx <= 24 {
		return Copper
	}
	return SFP
}

// Netdevs is every netdev in the table, in UniFi port order.
func Netdevs() []string {
	out := make([]string, 0, NumPorts)
	for i := 1; i <= NumPorts; i++ {
		out = append(out, Netdev(i))
	}
	return out
}

// PortIndex is the UniFi index of a netdev, or 0 for one the table does not have.
func PortIndex(netdev string) int {
	for i := 1; i <= NumPorts; i++ {
		if Netdev(i) == netdev {
			return i
		}
	}
	return 0
}

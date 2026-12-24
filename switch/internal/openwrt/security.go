package openwrt

import (
	"fmt"
	"net"
	"slices"
	"strings"
)

// Allowed is the addresses a secured port takes frames from, each in every VLAN of the port.
type Allowed struct {
	MACs  []string // sorted
	VLANs []int    // sorted
}

// SecuredPorts is {netdev: Allowed} of the ports with port security (switch.port.N.port-security=enabled and
// .port-security.mac.K). A port without a usable address takes nothing in. The controller's "port disabled" is
// port security with no address and status=disabled: such a port is down and not in the result. The uplink is never
// secured: everything behind it would need to be on the list, the controller first.
//
// The bridge holds an address on one port per VLAN, so one listed for several ports counts on the first only.
func SecuredPorts(cfg Cfg, l Layout, uplinks []string, notes *[]string) map[string]Allowed {
	out := map[string]Allowed{}
	taken := map[string]int{}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		if p.Keys["port-security"] != "enabled" || p.Keys["status"] == "disabled" || p.Keys["opmode"] == "mirror" {
			continue
		}
		if p.Keys["opmode"] == "aggregate" && cfg.LAG {
			*notes = append(*notes, fmt.Sprintf("port %d: port security not possible in an aggregation", idx))
			continue
		}
		if slices.Contains(uplinks, l.Netdev(idx)) {
			*notes = append(*notes, fmt.Sprintf("port %d: port security not possible on an uplink", idx))
			continue
		}
		var a Allowed
		for k, v := range p.Keys {
			if !strings.HasPrefix(k, "port-security.mac.") {
				continue
			}
			hw, err := net.ParseMAC(v)
			if err != nil || len(hw) != 6 || hw[0]&1 != 0 || hw.String() == "00:00:00:00:00:00" {
				*notes = append(*notes, fmt.Sprintf("port %d: port security: %q is not a station's address", idx, v))
				continue
			}
			mac := hw.String()
			if first, ok := taken[mac]; ok && first != idx {
				*notes = append(*notes, fmt.Sprintf("port %d: port security: %s is allowed on port %d already, and works on one port only", idx, mac, first))
				continue
			}
			taken[mac] = idx
			a.MACs = append(a.MACs, mac)
		}
		slices.Sort(a.MACs)
		a.MACs = slices.Compact(a.MACs)
		native, hasNative, tagged, err := PortVLANs(cfg, idx)
		if err == nil {
			a.VLANs = slices.Clone(tagged)
			if hasNative {
				a.VLANs = append(a.VLANs, native)
			}
			a.VLANs = slices.DeleteFunc(a.VLANs, func(v int) bool { return !vidInRange(v) })
			slices.Sort(a.VLANs)
		}
		out[l.Netdev(idx)] = a
	}
	return out
}

// STPOff is the edge setting of a port without spanning tree: it always forwards and neither sends nor heeds BPDUs.
const STPOff = "off"

// WithoutSTP is the ports the controller has spanning tree off on (switch.port.N.stp.port_mode=disabled), by netdev. An uplink
// keeps it while there is a backup uplink: spanning tree is all that keeps the two from being a loop.
func WithoutSTP(cfg Cfg, l Layout, uplinks []string, notes *[]string) map[string]bool {
	out := map[string]bool{}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		if cfg.port(idx).Keys["stp.port_mode"] != "disabled" || cfg.STP["status"] != "enabled" {
			continue
		}
		if len(uplinks) > 1 && slices.Contains(uplinks, l.Netdev(idx)) {
			*notes = append(*notes, fmt.Sprintf("port %d: spanning tree stays on: without it the uplink and the backup uplink are a loop", idx))
			continue
		}
		out[l.Netdev(idx)] = true
	}
	return out
}

// EdgePorts is {bridge port: auto, enabled, disabled or STPOff} (switch.port.N.stp.edge): auto for a port the config has nothing on.
func EdgePorts(cfg Cfg, l Layout, noSTP map[string]bool) map[string]string {
	out := map[string]string{}
	lags := lagOf(LAGs(cfg, l, new([]string)))
	for idx := 1; idx <= l.NumPorts(); idx++ {
		dev := bridgePort(idx, l, lags)
		if dev == "" {
			continue
		}
		edge := cfg.port(idx).Keys["stp.edge"]
		if edge != "enabled" && edge != "disabled" {
			edge = "auto"
		}
		if noSTP[l.Netdev(idx)] {
			edge = STPOff
		}
		out[dev] = edge
	}
	return out
}

// GuardedPorts is the ports with BPDU guard (switch.port.N.stp.bpdu_guard=enabled) that are not disabled. The uplink is
// never one: the switch above it sends BPDUs.
func GuardedPorts(cfg Cfg, l Layout, uplinks []string, notes *[]string) []string {
	var out []string
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		if p.Keys["stp.bpdu_guard"] != "enabled" || p.Keys["status"] == "disabled" {
			continue
		}
		if p.Keys["opmode"] == "aggregate" && cfg.LAG {
			*notes = append(*notes, fmt.Sprintf("port %d: BPDU guard not possible in an aggregation", idx))
			continue
		}
		if slices.Contains(uplinks, l.Netdev(idx)) {
			*notes = append(*notes, fmt.Sprintf("port %d: BPDU guard not possible on an uplink", idx))
			continue
		}
		out = append(out, l.Netdev(idx))
	}
	return out
}

package openwrt

import (
	"fmt"
	"slices"
	"strconv"
)

const (
	prefLoop  = 48001
	prefBlock = 48002
	prefSnoop = 48003
	prefACL   = 48004
	prefLACP  = 48005
	// tc wants one protocol for a preference, and MAC ACL rules have two (vlanForms).
	prefMACACL    = 48006
	prefMACACLTag = 48007
	ectpType      = "0x9000"            // loopguard.EtherType
	ectpGroup     = "cf:00:00:00:00:00" // loopguard.Group
	notGroup      = "00:00:00:00:00:00/01:00:00:00:00:00"
	anyGroup      = "01:00:00:00:00:00/01:00:00:00:00:00"
	maxBlocked    = 32 // blocked clients: each takes a rule on every port but the uplink, of the 1024 there is room for (chipFilters)
)

// OwnPref says whether a tc filter preference is one the agent's rules use (TCRules, GuardRules, ACLRules, MACACLRules, QoSRules).
func OwnPref(pref int) bool {
	return pref >= prefLoop && pref <= prefMACACLTag || pref >= prefQoS && pref <= prefQoSLast || pref >= prefMirrorIn && pref <= prefStormUcast
}

// GuardRules is the tc rules of blocked clients, DHCP snooping, loop protection and LACP (lagRules) (docs/switch.md). The uplinks get
// none: a rule there could cut the switch off its controller, and it is the port DHCP answers come from.
//
// Blocked clients: a drop of every frame from the client's MAC, on every port.
//
// DHCP snooping (switch.dhcp_snoop.status=enabled): a drop of what a DHCPv4 server sends (UDP from port 67), so only a
// server behind the uplink is heard.
//
// Loop protection (LoopPorts): the probe is trapped to the CPU, whatever the port's spanning tree state.
//
// The chip does not take a rule that could match a broadcast on a port whose broadcasts it limits (storm control). On
// such a port the drops match only frames to a single station, with a note.
func GuardRules(cfg Cfg, l Layout, uplinks []string, blocked []string, notes *[]string) []TCRule {
	var out []TCRule
	if len(blocked) > maxBlocked {
		*notes = append(*notes, fmt.Sprintf("%d blocked clients: only the first %d are blocked here", len(blocked), maxBlocked))
		blocked = blocked[:maxBlocked]
	}
	snoop := cfg.DHCPSnoop == "enabled"
	loop := map[string]bool{}
	for _, dev := range LoopPorts(cfg, l, uplinks, notes) {
		loop[dev] = true
	}
	limited := stormPorts(cfg, l)
	guarded := GuardedDHCPPorts(cfg, l, uplinks)
	for idx := 1; idx <= l.NumPorts(); idx++ {
		dev := l.Netdev(idx)
		if slices.Contains(uplinks, dev) {
			continue
		}
		var to []string
		if limited[dev] && (snoop || guarded[dev] || len(blocked) > 0) {
			to = []string{"dst_mac", notGroup}
			*notes = append(*notes, fmt.Sprintf("port %d: with storm control on, broadcast and multicast frames of blocked "+
				"clients and DHCP servers still pass", idx))
		}
		add := func(match, action []string) {
			args := append(match, to...)
			out = append(out, TCRule{Dev: dev, Hook: "ingress", Args: append(args, action...)})
		}
		if loop[dev] {
			out = append(out, TCRule{Dev: dev, Hook: "ingress", Args: []string{"protocol", ectpType, "pref",
				strconv.Itoa(prefLoop), "flower", "skip_sw", "dst_mac", ectpGroup, "action", "trap"}})
		}
		for _, mac := range blocked {
			add([]string{"pref", strconv.Itoa(prefBlock), "flower", "skip_sw", "src_mac", mac}, []string{"action", "drop"})
		}
		if snoop || guarded[dev] {
			verdict := "drop"
			if guarded[dev] {
				verdict = "trap" // DHCPGuardRules decides
			}
			add([]string{"protocol", "ip", "pref", strconv.Itoa(prefSnoop), "flower", "skip_sw", "ip_proto", "udp",
				"src_port", "67"}, []string{"action", verdict})
		}
	}
	return append(out, lagRules(cfg, l)...)
}

// stormPorts is the ports whose broadcasts the chip limits.
func stormPorts(cfg Cfg, l Layout) map[string]bool {
	out := map[string]bool{}
	for _, r := range TCRules(cfg, l, new([]string)) {
		if r.Args[1] == strconv.Itoa(prefStorm) {
			out[r.Dev] = true
		}
	}
	return out
}

// LoopPorts is the ports with loop protection on (switch.port.N.keepalive=enabled) that are not disabled. The uplink
// is never one: shutting it would cut the switch off its controller.
func LoopPorts(cfg Cfg, l Layout, uplinks []string, notes *[]string) []string {
	var out []string
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		if p.Keys["keepalive"] != "enabled" || p.Keys["status"] == "disabled" {
			continue
		}
		if p.Keys["opmode"] == "aggregate" && cfg.LAG {
			*notes = append(*notes, fmt.Sprintf("port %d: loop protection not possible in an aggregation", idx))
			continue
		}
		if slices.Contains(uplinks, l.Netdev(idx)) {
			*notes = append(*notes, fmt.Sprintf("port %d: loop protection not possible on an uplink", idx))
			continue
		}
		out = append(out, l.Netdev(idx))
	}
	return out
}

// VoicePort is what LLDP-MED tells a phone on one port.
type VoicePort struct {
	VLAN int // the tagged voice VLAN, 0 for none
}

// MEDPorts is {netdev: VoicePort} of the ports with LLDP-MED on (switch.port.N.lldpmed.opmode=enabled), each with its
// voice VLAN (switch.vlan.V.port.N.voice=enabled) if the port carries that VLAN tagged.
func MEDPorts(cfg Cfg, l Layout, notes *[]string) map[string]VoicePort {
	out := map[string]VoicePort{}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		if p.Keys["lldpmed.opmode"] != "enabled" {
			continue
		}
		v := VoicePort{}
		for _, vlan := range cfg.VLANs {
			if !p.Voice[vlan.Index] {
				continue
			}
			id, err := strconv.Atoi(vlan.ID)
			_, _, tagged, terr := PortVLANs(cfg, idx)
			ok := false
			for _, t := range tagged {
				ok = ok || t == id
			}
			if err != nil || terr != nil || !ok {
				*notes = append(*notes, fmt.Sprintf("port %d: voice VLAN %s is not tagged on the port; not advertised", idx, vlan.ID))
				continue
			}
			v.VLAN = id
		}
		out[l.Netdev(idx)] = v
	}
	return out
}

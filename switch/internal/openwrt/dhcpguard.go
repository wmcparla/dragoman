package openwrt

import (
	"fmt"
	"net/netip"
	"slices"
	"strconv"
	"strings"
)

// DHCP guarding (docs/switch.md): a network's switch.dhcp_guard.N names the DHCP servers it may have. The switch chip can
// drop what servers send but cannot tell one server from the rest cheaply, and no tc filter can name the network of an untagged
// frame. So on a port where it matters the chip hands those few frames to the processor, and an nftables ingress chain on the
// port lets the named servers through; the bridge then sends them on.

// GuardTable is the nftables table of the agent, family netdev.
const GuardTable = "dragoman_dhcp"

// dhcpGuards is {VLAN id: its servers} of the enabled guards. One without a server that can be read stays, and allows none.
func dhcpGuards(cfg Cfg, notes *[]string) map[int][]netip.Addr {
	out := map[int][]netip.Addr{}
	for _, g := range cfg.DHCPGuard {
		if g["status"] != "enabled" {
			continue
		}
		vid, err := strconv.Atoi(g["vlan"])
		if err != nil || !vidInRange(vid) {
			*notes = append(*notes, fmt.Sprintf("DHCP guarding of VLAN %q not possible", g["vlan"]))
			continue
		}
		a, err := netip.ParseAddr(g["server"])
		if err != nil || !a.Is4() {
			*notes = append(*notes, fmt.Sprintf("vlan %d: DHCP guarding: %q is not an IPv4 address", vid, g["server"]))
			if out[vid] == nil {
				out[vid] = []netip.Addr{}
			}
			continue
		}
		if !slices.Contains(out[vid], a) {
			out[vid] = append(out[vid], a)
		}
	}
	for _, list := range out {
		slices.SortFunc(list, netip.Addr.Compare)
	}
	return out
}

// GuardedDHCPPorts is the ports whose DHCP answers the processor has to look at: every one but the uplinks that carries a
// network with a guard. What comes in by an uplink is the business of the switch above, as with DHCP snooping.
func GuardedDHCPPorts(cfg Cfg, l Layout, uplinks []string) map[string]bool {
	out := map[string]bool{}
	if !cfg.DHCPGuarding {
		return out
	}
	guards := dhcpGuards(cfg, new([]string))
	for idx := 1; idx <= l.NumPorts(); idx++ {
		native, tagged := portNetworks(cfg, l, idx)
		if slices.Contains(uplinks, l.Netdev(idx)) || cfg.port(idx).Keys["opmode"] == "mirror" {
			continue
		}
		for _, v := range append(slices.Clone(tagged), native) {
			if _, ok := guards[v]; ok {
				out[l.Netdev(idx)] = true
			}
		}
	}
	return out
}

// portNetworks is a port's native VLAN, 0 for none, and its tagged ones. A member of an aggregation has its master's.
func portNetworks(cfg Cfg, l Layout, idx int) (int, []int) {
	if g, ok := lagOf(LAGs(cfg, l, new([]string)))[idx]; ok {
		idx = g.Ports[0]
	}
	native, has, tagged, err := PortVLANs(cfg, idx)
	if err != nil {
		return 0, nil
	}
	if !has || !vidInRange(native) {
		native = 0
	}
	return native, slices.DeleteFunc(tagged, func(v int) bool { return !vidInRange(v) })
}

// DHCPGuardRules is the nftables table, "" when no port needs one. In a chain a tagged frame is judged by its VLAN and an
// untagged one by the port's native network. In a network without a guard DHCP snooping decides, if it is on.
func DHCPGuardRules(cfg Cfg, l Layout, uplinks []string, notes *[]string) string {
	if !cfg.DHCPGuarding {
		return ""
	}
	guards := dhcpGuards(cfg, notes)
	ports := GuardedDHCPPorts(cfg, l, uplinks)
	if len(ports) == 0 {
		return ""
	}
	snoop := cfg.DHCPSnoop == "enabled"
	var b strings.Builder
	fmt.Fprintf(&b, "table netdev %s {\n", GuardTable)
	verdict := func(match string, vid int) {
		servers, ok := guards[vid]
		if ok && len(servers) > 0 {
			names := make([]string, len(servers))
			for i, s := range servers {
				names[i] = s.String()
			}
			fmt.Fprintf(&b, "\t\t%s udp sport 67 ip saddr { %s } accept\n", match, strings.Join(names, ", "))
		}
		if ok {
			fmt.Fprintf(&b, "\t\t%s udp sport 67 counter drop\n", match)
		}
	}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		dev := l.Netdev(idx)
		if !ports[dev] {
			continue
		}
		native, tagged := portNetworks(cfg, l, idx)
		fmt.Fprintf(&b, "\tchain %s {\n\t\ttype filter hook ingress device \"%s\" priority 0; policy accept;\n", dev, dev)
		for _, v := range tagged {
			verdict(fmt.Sprintf("vlan id %d", v), v)
		}
		// Every tagged frame is decided on here, so what follows sees only untagged ones.
		rest := "accept"
		if snoop {
			rest = "counter drop"
		}
		fmt.Fprintf(&b, "\t\tvlan type ip udp sport 67 %s\n", rest)
		if native != 0 {
			verdict("meta protocol ip", native)
		}
		fmt.Fprintf(&b, "\t\tmeta protocol ip udp sport 67 %s\n", rest)
		b.WriteString("\t}\n")
	}
	b.WriteString("}\n")
	return b.String()
}

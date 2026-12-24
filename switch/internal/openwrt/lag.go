package openwrt

import (
	"fmt"
	"maps"
	"slices"
	"strconv"
	"strings"
)

// Link aggregation (docs/switch.md): switch.port.N.opmode=aggregate with .lag=K on every member becomes a bonding device
// bondK, 802.3ad, that takes the members' place in the bridge.

const (
	// MaxLAGs is what is claimed as max_aggregate_sessions: the fewest trunks a Realtek family has (the RTL838x's 8).
	MaxLAGs = 8
	// maxLAGPorts is the members a trunk of the chip can have.
	maxLAGPorts = 8
	slowProto   = "0x8809"            // the slow protocols' EtherType: LACP
	slowGroup   = "01:80:c2:00:00:02" // and their address
)

// LAG is one aggregation: its members' port indexes, lowest first. The lowest is the master, whose networks and settings
// are the aggregation's.
type LAG struct {
	ID    int
	Ports []int
}

// Dev is the bonding device's name.
func (g LAG) Dev() string { return "bond" + strconv.Itoa(g.ID) }

// LAGs is the aggregations of a config that can be made, by id. The ports of one that cannot stay ports of their own, and
// spanning tree keeps all but one of their cables blocked.
func LAGs(cfg Cfg, l Layout, notes *[]string) []LAG {
	if !cfg.LAG {
		return nil
	}
	byID := map[int][]int{}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		if p.Keys["opmode"] != "aggregate" {
			continue
		}
		id, err := strconv.Atoi(p.Keys["lag"])
		if err != nil || id < 1 || id > 999 {
			*notes = append(*notes, fmt.Sprintf("port %d: aggregation %q not possible; it stays a port of its own", idx, p.Keys["lag"]))
			continue
		}
		byID[id] = append(byID[id], idx)
	}
	var out []LAG
	for id, ports := range byID {
		out = append(out, LAG{ID: id, Ports: ports})
	}
	slices.SortFunc(out, func(a, b LAG) int { return a.ID - b.ID })
	kept := out[:0]
	for _, g := range out {
		why := ""
		switch {
		case len(g.Ports) > maxLAGPorts:
			why = fmt.Sprintf("%d ports, and the switch chip bundles at most %d", len(g.Ports), maxLAGPorts)
		case len(kept) == MaxLAGs:
			why = fmt.Sprintf("only %d aggregations", MaxLAGs)
		case slices.ContainsFunc(g.Ports, func(i int) bool { return slices.Contains(l.Solo, l.Netdev(i)) }):
			why = "not with an uplink while there is a backup uplink"
		}
		if why != "" {
			*notes = append(*notes, fmt.Sprintf("aggregation %d not made: %s; its ports stay ports of their own", g.ID, why))
			continue
		}
		kept = append(kept, g)
	}
	return kept
}

// lagOf is {member's port index: its aggregation}.
func lagOf(lags []LAG) map[int]LAG {
	out := map[int]LAG{}
	for _, g := range lags {
		for _, i := range g.Ports {
			out[i] = g
		}
	}
	return out
}

// bridgePort is the bridge port that stands for UniFi port idx: its own netdev, the bond for the master of an aggregation,
// and "" for its other members.
func bridgePort(idx int, l Layout, lags map[int]LAG) string {
	g, ok := lags[idx]
	switch {
	case !ok:
		return l.Netdev(idx)
	case g.Ports[0] == idx:
		return g.Dev()
	}
	return ""
}

// lagSections is a bonding device per aggregation. The transmit hash is one the driver can do in the chip on every
// family, and a member without a link is found within 100 ms.
func lagSections(cfg Cfg, l Layout, lags []LAG, mtu int, notes *[]string) []Section {
	var out []Section
	for _, g := range lags {
		members := make([]string, 0, len(g.Ports))
		for _, i := range g.Ports {
			members = append(members, l.Netdev(i))
		}
		s := newSection(g.Dev(), "device").set("name", g.Dev()).set("type", "bonding").set("policy", "802.3ad").
			set("xmit_hash_policy", "layer2+3").set("monitor_interval", 100).list("ports", members)
		if v, ok := cfg.port(g.Ports[0]).Keys["isolation"]; ok {
			s.set("isolate", b2i(v == "enabled"))
		}
		if mtu > 0 {
			s.set("mtu", mtu)
		}
		multicastPort(s, cfg, l, g.Ports[0], notes)
		out = append(out, *s)
	}
	return out
}

// lagRules traps the members' LACP frames to the CPU, where the bonding driver answers them: the switch driver sets no
// trap for them of its own.
func lagRules(cfg Cfg, l Layout) []TCRule {
	var out []TCRule
	for _, g := range LAGs(cfg, l, new([]string)) {
		for _, i := range g.Ports {
			out = append(out, TCRule{Dev: l.Netdev(i), Hook: "ingress", Args: []string{"protocol", slowProto, "pref",
				strconv.Itoa(prefLACP), "flower", "skip_sw", "dst_mac", slowGroup, "action", "trap"}})
		}
	}
	return out
}

// Bonds is {member netdev: bonding device} of the switch's network config, whoever wrote it.
func (sh Show) Bonds() map[string]string {
	out := map[string]string{}
	for _, name := range sh.Order {
		if s := sh.Sections[name]; s.Type == "device" && s.Get("type") == "bonding" {
			for _, dev := range s.Options["ports"] {
				out[dev] = s.Get("name")
			}
		}
	}
	return out
}

// Masters is the device each port belongs in, whoever wrote the config: {netdev: its bonding device, or the bridge}.
func (sh Show) Masters() map[string]string {
	out := map[string]string{}
	for _, name := range sh.Order {
		s := sh.Sections[name]
		if (s.Type == "bridge-vlan" && s.Get("device") == BridgeDevice) || (s.Type == "device" && s.Get("name") == BridgeDevice) {
			for _, p := range s.ports() {
				dev, _, _ := strings.Cut(p, ":")
				out[dev] = BridgeDevice
			}
		}
	}
	maps.Copy(out, sh.Bonds())
	return out
}

// ports is the words of the option or list `ports`.
func (s *ShowSection) ports() []string { return strings.Fields(strings.Join(s.Options["ports"], " ")) }

// TakeOut is the `uci batch` text that takes ports out of every bridge, VLAN and bonding device of the config.
func (sh Show) TakeOut(ports []string) (string, error) {
	out := ""
	for _, name := range sh.Order {
		s := sh.Sections[name]
		if s.Type != "device" && s.Type != "bridge-vlan" {
			continue
		}
		have := s.ports()
		keep := slices.DeleteFunc(slices.Clone(have), func(p string) bool {
			dev, _, _ := strings.Cut(p, ":")
			return slices.Contains(ports, dev)
		})
		if len(keep) == len(have) {
			continue
		}
		key := Config + "." + name + ".ports"
		out += "delete " + key + "\n"
		for _, p := range keep {
			q, err := Quote(p)
			if err != nil {
				return "", err
			}
			out += "add_list " + key + "=" + q + "\n"
		}
	}
	return out, nil
}

// Bond is what the kernel says about a bonding device.
type Bond struct {
	Partner string          // the partner's system id, "" when none has answered
	Active  map[string]bool // the members LACP has bundled
}

// ParseBond reads /proc/net/bonding/<dev>. A member is bundled when it is in the active aggregator, which has its id at the
// top, and the partner there is a real one.
func ParseBond(text string) Bond {
	b := Bond{Active: map[string]bool{}}
	active, member := "", ""
	for _, line := range strings.Split(text, "\n") {
		key, value, _ := strings.Cut(strings.TrimSpace(line), ": ")
		value = strings.TrimSpace(value)
		switch {
		case key == "Slave Interface":
			member = value
		case key == "Aggregator ID" && member == "":
			active = value
		case key == "Aggregator ID" && active != "":
			b.Active[member] = value == active
		case key == "MII Status" && member != "" && value != "up":
			member = "" // down: not bundled, whatever aggregator it was in
		case key == "Partner Mac Address" && value != "00:00:00:00:00:00":
			b.Partner = value
		}
	}
	if b.Partner == "" {
		b.Active = map[string]bool{}
	}
	return b
}

// LAGID is the aggregation a bonding device of the agent's is, 0 for another.
func LAGID(dev string) int {
	id, _ := strconv.Atoi(strings.TrimPrefix(dev, "bond"))
	return id
}

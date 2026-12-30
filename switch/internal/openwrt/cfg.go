package openwrt

import (
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

// VLAN is one enabled network of switch.vlan.N.*.
type VLAN struct {
	Index int
	ID    string
	Mode  string
	// Routers is its multicast router ports as sent, "port 9" or "lag 1" (igmp_mroute_*).
	Routers []string
	IGMP    map[string]string // switch.vlan.N.igmp_* and .forward_unknown_multicast, keys without the prefix
}

// Port is switch.port.N.* (keys without the prefix) and the per-network modes switch.vlan.V.port.N.mode.
type Port struct {
	Keys      map[string]string
	VLANModes map[int]string
	Voice     map[int]bool // switch.vlan.V.port.N.voice=enabled
}

// Cfg is the part of a system_cfg the translators read.
type Cfg struct {
	// VLANs in the order their first line appears: the last untagged network of a
	// port wins, so the order matters.
	VLANs []VLAN
	Ports map[int]*Port
	// STP holds switch.stp.status, .version and .priority when present, keyed "status", "version", "priority".
	STP map[string]string
	// Multicast holds switch.multicast.* (keys without the prefix).
	Multicast map[string]string
	// IGMPAdvanced: fast leave and router ports are translated (Features.IGMPAdvanced).
	IGMPAdvanced bool
	// Jumbo is switch.jumboframes ("enabled", "disabled", "" when absent) and MTU switch.mtu, as sent.
	Jumbo, MTU string
	// DHCPSnoop is switch.dhcp_snoop.status, as sent.
	DHCPSnoop string
	// DHCPGuard is the switch.dhcp_guard.N groups in order (server, vlan, status), DHCPGuarding whether the switch does it.
	DHCPGuard    []map[string]string
	DHCPGuarding bool
	// StormMcast and StormUcast: the chip limits multicast and unknown unicast too (Features.StormMulticast, StormUnicast).
	StormMcast, StormUcast bool
	// QoS is the profiles by id, nil when there are none.
	QoS map[string]QoSProfile
	// ACL is the switch.acl.ip.N groups in order.
	ACL []ACLRule
	// MACACL is the switch.acl.mac.N groups in order.
	MACACL []ACLRule
	// FlowControl: the ports' pause frames follow the config (Features.FlowControl). The controller sends
	// switch.port.N.flowctrl=enabled where it is on and nothing where it is off.
	FlowControl bool
	// LAG: aggregations are made (Features.LAG).
	LAG bool
	// L3 is what the switch routes, and L3Processor keeps all of it out of the chip (the setting l3_offload).
	L3          L3
	L3Processor bool
	dot1x       dot1xCfg
}

var (
	reVLAN     = regexp.MustCompile(`^switch\.vlan\.(\d+)\.(id|mode|status)$`)
	rePort     = regexp.MustCompile(`^switch\.port\.(\d+)\.([\w.\-]+)$`)
	reVLANPort = regexp.MustCompile(`^switch\.vlan\.(\d+)\.port\.(\d+)\.mode$`)
	reVoice    = regexp.MustCompile(`^switch\.vlan\.(\d+)\.port\.(\d+)\.voice$`)
	reVLANIGMP = regexp.MustCompile(`^switch\.vlan\.(\d+)\.(igmp_\w+|forward_unknown_multicast)$`)
	reGuard    = regexp.MustCompile(`^switch\.dhcp_guard\.(\d+)\.(server|vlan|status)$`)
	reMroute   = regexp.MustCompile(`^switch\.vlan\.(\d+)\.igmp_mroute_(port|lag)\.\d+$`)
	reACL      = regexp.MustCompile(`^switch\.acl\.(ip|mac)\.(\d+)\.([\w.]+)$`)
	reMcast    = regexp.MustCompile(`^switch\.multicast\.(\w+)$`)
)

// ParseCfg reads a system_cfg text. The later line of a key wins; disabled VLANs and VLANs without an id are left
// out.
func ParseCfg(text string) Cfg {
	kv := map[string]string{}
	var order []string
	for _, line := range strings.Split(text, "\n") {
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		k, v = strings.TrimSpace(k), strings.TrimSpace(v)
		if _, seen := kv[k]; !seen {
			order = append(order, k)
		}
		kv[k] = v
	}
	cfg := Cfg{Ports: map[int]*Port{}, STP: map[string]string{}, Multicast: map[string]string{}}
	igmp := map[int]map[string]string{}
	vlans := map[int]map[string]string{}
	acl := map[string]map[int]map[string]string{"ip": {}, "mac": {}}
	guard := map[int]map[string]string{}
	routers := map[int][]string{}
	var vlanOrder []int
	port := func(idx int) *Port {
		if cfg.Ports[idx] == nil {
			cfg.Ports[idx] = &Port{Keys: map[string]string{}, VLANModes: map[int]string{}, Voice: map[int]bool{}}
		}
		return cfg.Ports[idx]
	}
	for _, k := range order {
		v := kv[k]
		if m := reVLAN.FindStringSubmatch(k); m != nil {
			i, _ := strconv.Atoi(m[1])
			if vlans[i] == nil {
				vlans[i] = map[string]string{}
				vlanOrder = append(vlanOrder, i)
			}
			vlans[i][m[2]] = v
		}
		if m := rePort.FindStringSubmatch(k); m != nil {
			i, _ := strconv.Atoi(m[1])
			port(i).Keys[m[2]] = v
		}
		if m := reVLANIGMP.FindStringSubmatch(k); m != nil {
			i, _ := strconv.Atoi(m[1])
			if igmp[i] == nil {
				igmp[i] = map[string]string{}
			}
			igmp[i][m[2]] = v
		}
		if m := reGuard.FindStringSubmatch(k); m != nil {
			i, _ := strconv.Atoi(m[1])
			if guard[i] == nil {
				guard[i] = map[string]string{}
			}
			guard[i][m[2]] = v
		}
		if m := reMroute.FindStringSubmatch(k); m != nil {
			i, _ := strconv.Atoi(m[1])
			routers[i] = append(routers[i], m[2]+" "+v)
		}
		if m := reACL.FindStringSubmatch(k); m != nil {
			i, _ := strconv.Atoi(m[2])
			if acl[m[1]][i] == nil {
				acl[m[1]][i] = map[string]string{}
			}
			acl[m[1]][i][m[3]] = v
		}
		if m := reMcast.FindStringSubmatch(k); m != nil {
			cfg.Multicast[m[1]] = v
		}
		if m := reVLANPort.FindStringSubmatch(k); m != nil {
			vi, _ := strconv.Atoi(m[1])
			pi, _ := strconv.Atoi(m[2])
			port(pi).VLANModes[vi] = v
		}
		if m := reVoice.FindStringSubmatch(k); m != nil {
			vi, _ := strconv.Atoi(m[1])
			pi, _ := strconv.Atoi(m[2])
			port(pi).Voice[vi] = v == "enabled"
		}
	}
	for _, i := range vlanOrder {
		d := vlans[i]
		status, ok := d["status"]
		if (ok && status != "enabled") || d["id"] == "" {
			continue
		}
		cfg.VLANs = append(cfg.VLANs, VLAN{Index: i, ID: d["id"], Mode: d["mode"], IGMP: igmp[i], Routers: routers[i]})
	}
	for _, i := range slices.Sorted(maps.Keys(guard)) {
		cfg.DHCPGuard = append(cfg.DHCPGuard, guard[i])
	}
	for _, i := range slices.Sorted(maps.Keys(acl["ip"])) {
		cfg.ACL = append(cfg.ACL, ACLRule{Index: i, Keys: acl["ip"][i]})
	}
	for _, i := range slices.Sorted(maps.Keys(acl["mac"])) {
		cfg.MACACL = append(cfg.MACACL, ACLRule{Index: i, Keys: acl["mac"][i]})
	}
	cfg.L3 = parseL3(kv)
	cfg.QoS = parseQoS(kv)
	cfg.DHCPSnoop = kv["switch.dhcp_snoop.status"]
	cfg.dot1x = parseDot1X(kv)
	cfg.Jumbo, cfg.MTU = kv["switch.jumboframes"], kv["switch.mtu"]
	for _, name := range []string{"status", "version", "priority"} {
		if v, ok := kv["switch.stp."+name]; ok {
			cfg.STP[name] = v
		}
	}
	return cfg
}

// portIndexes is the port indexes of cfg.Ports, sorted.
func (c Cfg) portIndexes() []int {
	out := make([]int, 0, len(c.Ports))
	for i := range c.Ports {
		out = append(out, i)
	}
	slices.Sort(out)
	return out
}

// Silent is the ports 1 to n the config has no line about. The controller has lines for every port of the model it shows, so
// these are ports the model does not have, and nothing is asked of them. None when the config names no port at all.
func (c Cfg) Silent(n int) []int {
	var out []int
	for i := 1; i <= n && len(c.Ports) > 0; i++ {
		if c.Ports[i] == nil {
			out = append(out, i)
		}
	}
	return out
}

// SilentNote is the note about such ports.
func SilentNote(ports []int) string {
	return fmt.Sprintf("UniFi has no settings for ports %s, which its model does not have; they stay as they are on the switch",
		strings.Trim(strings.Join(strings.Fields(fmt.Sprint(ports)), ", "), "[]"))
}

// port is cfg.Ports[idx], or an empty port.
func (c Cfg) port(idx int) *Port {
	if p := c.Ports[idx]; p != nil {
		return p
	}
	return &Port{Keys: map[string]string{}, VLANModes: map[int]string{}}
}

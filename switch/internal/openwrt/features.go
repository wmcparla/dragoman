package openwrt

import (
	"fmt"
	"maps"
	"slices"
)

// Features is what this switch does beyond VLANs, port state and spanning tree. Only these are claimed to the
// controller and translated (docs/switch.md, "Which features").
type Features struct {
	Isolation    bool // port isolation
	StormControl bool // broadcast storm control
	// The other two kinds of storm control, which need a driver patch and StormControl.
	StormMulticast bool
	StormUnicast   bool // unknown unicast
	QoS            bool // QoS profiles
	EgressLimit    bool // egress rate limits
	Mirroring      bool // port mirroring
	IGMPSnooping   bool
	IGMPAdvanced   bool // fast leave and multicast router ports
	Jumbo          bool // jumbo frames
	// The filters of GuardRules.
	BlockedClients bool
	DHCPSnooping   bool
	DHCPGuarding   bool // DHCP servers by name (DHCPGuardRules)
	LoopProtection bool
	PortSecurity   bool // locked ports
	ACL            bool // IPv4 ACL rules (ACLRules)
	MACACL         bool // MAC ACL rules (MACACLRules), which need a driver patch
	LAG            bool // link aggregation
	FlowControl    bool // pause frames as the controller says (flowOptions)
	Routing        bool // networks routed on the switch
	PortSTP        bool // a spanning tree daemon that can leave a port out
	EdgePorts      bool // a spanning tree daemon that takes the ports' edge setting
	Dot1X          bool // 802.1X
}

// Limit is cfg without the settings of features the switch does not do. The controller can send them all the same (it
// sends the jumbo keys to a device that does not claim them). One that was turned on is noted; notes may be nil.
func (c Cfg) Limit(f Features, notes *[]string) Cfg {
	note := func(format string, a ...any) {
		if notes != nil {
			*notes = append(*notes, fmt.Sprintf(format, a...))
		}
	}
	if !f.Jumbo {
		if c.Jumbo == "enabled" {
			note("jumbo frames: not available on this switch")
		}
		c.Jumbo, c.MTU = "", ""
	}
	if !f.IGMPSnooping {
		c.VLANs = slices.Clone(c.VLANs)
		for i, v := range c.VLANs {
			if v.IGMP["igmp_snooping"] == "true" {
				note("vlan %s: IGMP snooping not available on this switch", v.ID)
			}
			c.VLANs[i].IGMP = nil
		}
		c.Multicast = nil
	}
	if !f.DHCPSnooping {
		if c.DHCPSnoop == "enabled" {
			note("DHCP snooping not available on this switch")
		}
		c.DHCPSnoop = ""
	}
	if !f.ACL {
		if len(c.ACL) > 0 {
			note("NO ACL RULE IS APPLIED: not available on this switch")
		}
		c.ACL = nil
	}
	if !f.MACACL {
		if len(c.MACACL) > 0 {
			note("NO MAC ACL RULE IS APPLIED: not available on this switch")
		}
		c.MACACL = nil
	}
	c.FlowControl, c.LAG = f.FlowControl, f.LAG
	c.StormMcast, c.StormUcast = f.StormMulticast, f.StormUnicast
	if !f.Routing {
		if c.L3.Enabled {
			note("routing not available on this switch")
		}
		c.L3 = L3{}
	}
	if !f.Dot1X {
		if c.dot1x.Status == "enabled" {
			note("802.1X not available on this switch: every port is open")
		}
		c.dot1x = dot1xCfg{}
	}
	c.DHCPGuarding = f.DHCPGuarding
	if !f.DHCPGuarding && len(c.DHCPGuard) > 0 {
		note("DHCP guarding is not on (option dhcp_guarding)")
		c.DHCPGuard = nil
	}
	c.IGMPAdvanced = f.IGMPAdvanced
	ports := map[int]*Port{}
	for _, idx := range c.portIndexes() {
		p := *c.Ports[idx]
		p.Keys = maps.Clone(p.Keys)
		drop := func(on bool, what string, keys ...string) {
			if on {
				note("port %d: %s not available on this switch", idx, what)
			}
			for _, k := range keys {
				delete(p.Keys, k)
			}
		}
		if !f.Isolation {
			drop(p.Keys["isolation"] == "enabled", "port isolation", "isolation")
		}
		if !f.StormControl {
			drop(p.Keys["stormctrl.status"] == "enabled", "storm control", "stormctrl.status")
		}
		if !f.QoS {
			drop(c.QoS != nil && p.Keys["qos"] != "", "its QoS profile (set feature qos)", "qos")
		}
		if !f.EgressLimit {
			drop(p.Keys["egress_rate_limit_kbps"] != "", "an egress rate limit", "egress_rate_limit_kbps")
		}
		if !f.LoopProtection {
			drop(p.Keys["keepalive"] == "enabled", "loop protection", "keepalive")
		}
		if !f.FlowControl {
			drop(p.Keys["flowctrl"] == "enabled", "flow control (set feature flow_control)", "flowctrl")
		}
		if !f.PortSecurity {
			drop(p.Keys["port-security"] == "enabled" && p.Keys["status"] != "disabled", "port security", "port-security")
		}
		if !f.LAG && p.Keys["opmode"] == "aggregate" {
			drop(true, "link aggregation (set feature lag)", "opmode", "lag")
		}
		if !f.Mirroring && p.Keys["opmode"] == "mirror" {
			drop(true, "mirroring", "opmode", "mirror_port")
		}
		ports[idx] = &p
	}
	c.Ports = ports
	return c
}

package agent

import (
	"encoding/hex"
	"fmt"
	"maps"
	"math"
	"net"
	"net/netip"
	"net/url"
	"strconv"
	"strings"
	"time"

	"oddparts.dev/unifi-emu/catalog/capbits"
	"oddparts.dev/unifi-emu/inform"

	"github.com/wmcparla/dragoman/switch/internal/identity"
	"github.com/wmcparla/dragoman/switch/internal/lldp"
	"github.com/wmcparla/dragoman/switch/internal/loopguard"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// mediaOf is a port's media and speed_caps as real UniFi switches report them (docs/protocol.md, "Informs"): the names GE,
// 2P5GE and SFP+ and their caps were read from one; the others follow the same bits and are not checked against one.
func mediaOf(p openwrt.PortInfo) (string, int) {
	if p.Kind == openwrt.SFP {
		caps := capbits.SpeedCapAutoNeg | capbits.SpeedCapFull1000
		if p.Speed >= 2500 {
			caps |= capbits.SpeedCapFull2P5G
		}
		if p.Speed >= 10000 {
			return "SFP+", caps | capbits.SpeedCapFull10G
		}
		return "SFP", caps
	}
	caps := capbits.SpeedCapAutoNeg | capbits.SpeedCapHalf10 | capbits.SpeedCapFull10 | capbits.SpeedCapHalf100 |
		capbits.SpeedCapFull100
	media := "FE"
	for _, s := range []struct {
		speed, bit int
		media      string
	}{{1000, capbits.SpeedCapFull1000, "GE"}, {2500, capbits.SpeedCapFull2P5G, "2P5GE"},
		{5000, capbits.SpeedCapFull5G, "5GE"}, {10000, capbits.SpeedCapFull10G, "10GE"}} {
		if p.Speed >= s.speed {
			media, caps = s.media, caps|s.bit
		}
	}
	return media, caps
}

// The stp_caps bits (agent/capabilities.py): BPDU guard, and the ports' edge setting (switch.port.N.stp.edge).
const (
	stpCapBPDUGuard = 1
	stpCapAutoEdge  = 2
)

// switchCaps is the capability claims: only what the translators do, removal included, and this switch takes
// (docs/switch.md, "What is claimed"). STP (switch.stp.*) and VLANs as access and tagged ports (vlan_caps 6, what a USW
// Flex 2.5G claims) are the bridge's own, and LLDP-MED (switch.port.N.lldpmed.opmode,
// switch.vlan.N.port.N.voice) is the agent's, and so is BPDU guard (switch.port.N.stp.bpdu_guard). By feature: port isolation (switch.port.N.isolation), storm control
// (switch.port.N.stormctrl.*, in packets per second: storm_control_caps has no IN_PERCENTAGE), IGMP snooping
// (switch.vlan.N.igmp_*, the basic claim, not IGMP_SNOOPING_ADVANCED), jumbo frames (switch.jumboframes, switch.mtu),
// egress rate limits (switch.port.N.egress_rate_limit_kbps), DHCP snooping (switch.dhcp_snoop.status), loop protection
// (switch.port.N.keepalive, and the port-recovery command), port security (switch.port.N.port-security), 802.1X (switch.dot1x.*) and one mirror session (max_mirror_sessions,
// switch.port.N.opmode=mirror), and IPv4 and MAC ACL rules (max_custom_ip_acls, max_custom_mac_acls, switch.acl.*). Blocked clients, flow control, port enable and forced speed have no bit. Nothing in fw_caps but unifi-emu's
// placeholder bit, which nothing reads. Routing (switch.routing_interface.N.*) comes with its two limits.
func switchCaps(f openwrt.Features) map[string]any {
	caps, mirrors := capbits.SwitchCapSTP|capbits.SwitchCapLLDPMED, 0
	for _, c := range []struct {
		on  bool
		bit int
	}{{f.Isolation, capbits.SwitchCapPortIsolation}, {f.StormControl, capbits.SwitchCapStormControl},
		{f.EgressLimit, capbits.SwitchCapEgressRateLimit}, {f.IGMPSnooping, capbits.SwitchCapIGMPSnooping},
		{f.IGMPSnooping && f.IGMPAdvanced, capbits.SwitchCapIGMPSnoopingAdvanced},
		{f.Jumbo, capbits.SwitchCapJumbo}, {f.DHCPSnooping, capbits.SwitchCapDHCPSnooping},
		{f.LoopProtection, capbits.SwitchCapKeepaliveLoopProtection}, {f.LAG, capbits.SwitchCapLACP}, {f.PortSecurity, capbits.SwitchCapPortSecurity},
		{f.Dot1X, capbits.SwitchCapDot1X}, {f.QoS, capbits.SwitchCapProAVQoS}} {
		if c.on {
			caps |= c.bit
		}
	}
	stp := stpCapBPDUGuard
	if f.EdgePorts {
		stp |= stpCapAutoEdge
	}
	if f.Mirroring {
		mirrors = openwrt.MaxMirrorSessions
	}
	out := map[string]any{
		"feature_caps":        caps,
		"feature_caps2":       0,
		"stp_caps":            stp,
		"storm_control_caps":  0,
		"vlan_caps":           capbits.SwitchVLANCapAccess | capbits.SwitchVLANCapTagging,
		"igmp_snoop_caps":     0,
		"max_mirror_sessions": mirrors,
	}
	if f.QoS {
		out["max_qos_profiles"], out["max_class_maps"] = openwrt.MaxQoSProfiles, openwrt.MaxQoSPolicies
	}
	if f.LAG {
		out["max_aggregate_sessions"] = openwrt.MaxLAGs
	}
	if f.ACL {
		out["max_custom_ip_acls"] = openwrt.MaxACLRules // the count is the claim: there is no bit
	}
	if f.MACACL {
		out["max_custom_mac_acls"] = openwrt.MaxMACACLRules
	}
	if f.Routing {
		out["feature_caps"] = caps | capbits.SwitchCapL3Routing
		out["max_l3_intf"], out["max_static_routes"] = openwrt.MaxRoutedNetworks, openwrt.MaxStaticRoutes
	}
	return out
}

// descriptor is the identity the Session reports, and the port layout.
func descriptor(l openwrt.Layout, mac, model, display, version, hostname, ip, uplink string) inform.Descriptor {
	d := inform.Descriptor{MAC: mac, Serial: serial(mac), Model: model, ModelDisplay: display, Version: version,
		IP: ip, Hostname: hostname, Type: "usw", FWCaps: inform.PlaceholderFWCaps}
	for i, p := range l.Ports {
		idx, dev := i+1, p.Netdev
		media, _ := mediaOf(p)
		d.Ports = append(d.Ports, inform.Port{IfName: dev, Name: fmt.Sprintf("Port %d", idx), PortIdx: idx, Media: media,
			IsUplink: dev == uplink})
	}
	return d
}

// serial is the MAC in the form real devices report it: twelve upper-case hex digits.
func serial(mac string) string {
	hw, _ := net.ParseMAC(mac)
	return fmt.Sprintf("%X", []byte(hw))
}

// fill is the Session's payload hook: the switch's own readings over the Descriptor's fixed tables. A reading that
// fails is left out (and logged) rather than replaced by a made-up one.
func (a *Agent) fill(m map[string]any, now time.Time, st inform.SessionState) {
	ip, mask := a.localAddress(st.InformURL)
	if ip != "" {
		m["ip"] = ip
	}
	if mask != "" {
		m["netmask"] = mask
	}
	m["locating"] = false // no locate LED is driven
	if a.cfg.SysID != 0 {
		m["sysid"] = a.cfg.SysID
	}
	m["hw_caps"], m["fw2_caps"], m["fw3_caps"] = 0, 0, 0
	m["sys_error_caps"] = capbits.SysErrorCapOverheating // overheating comes from the switch's own sensor
	m["switch_caps"] = switchCaps(a.features)

	sys, err := a.tel.System()
	if err != nil {
		a.logOnce("system", "system figures not read: %v", err)
	} else {
		m["uptime"] = a.uptime(sys.Uptime, now)
	}
	up, _ := m["uptime"].(int64)
	maps.Copy(m, identity.Common(a.cfg.MAC, ip, a.tel.File("proc/sys/kernel/random/boot_id"), now, up))
	maps.Copy(m, identity.Model(a.cfg.Model))
	route := a.tel.DefaultRoute()
	if route.Gateway != "" {
		m["gateway_ip"] = route.Gateway
	}
	if route.MAC != "" {
		m["gateway_mac"] = route.MAC
	}
	m["ipv6"] = a.tel.IPv6(route.Netdev)
	// The Session's stand-ins for what is read here: replaced below, or left out if the read fails.
	delete(m, "port_table")
	delete(m, "sys_stats")
	if err == nil {
		m["sys_stats"] = map[string]any{"loadavg_1": sys.Load[0], "loadavg_5": sys.Load[1], "loadavg_15": sys.Load[2],
			"mem_total": sys.MemTotal, "mem_used": sys.MemUsed, "mem_buffer": sys.MemBuffer}
		cpu := telemetry.CPUPercent(a.cpuBefore, sys.CPU)
		a.cpuBefore = sys.CPU
		m["system-stats"] = map[string]any{"cpu": fmt.Sprintf("%.1f", cpu),
			"mem": fmt.Sprintf("%.1f", 100*float64(sys.MemUsed)/float64(sys.MemTotal)), "uptime": fmt.Sprint(m["uptime"])}
	}
	if t, err := a.tel.Temperature(); err != nil {
		a.logOnce("temperature", "temperature not read: %v", err)
	} else {
		a.logOnce("temperature", "")
		m["has_temperature"], m["general_temperature"] = true, t.Celsius
		m["overheating"] = t.Critical > 0 && t.Celsius >= t.Critical-overheatMargin
	}
	rows, uplinkSpeed, err := a.portTable(now)
	if err != nil {
		a.logOnce("ports", "port table not read: %v", err)
		return
	}
	m["port_table"] = rows
	m["satisfaction"], m["satisfaction_reason"] = switchSatisfaction(rows), 0
	a.spanningTree(m, rows)
	m["has_fan"], m["total_max_power"] = false, 0 // no fan is read
	if a.PoE != nil {
		a.poeTotals(m)
	}
	if a.nb != nil {
		m["lldp_table"] = lldpTable(a.layout, a.nb.Neighbours())
	}
	// The management interface, as the Python agent reports it: the controller resolves "uplink" in if_table.
	m["uplink"] = "eth0"
	cnt := a.tel.Counters(route.Netdev)
	m["if_table"] = []map[string]any{{"name": "eth0", "mac": a.cfg.MAC, "ip": ip, "netmask": mask, "up": true,
		"full_duplex": true, "num_port": a.layout.NumPorts(), "speed": uplinkSpeed,
		"rx_bytes": cnt.RxBytes, "rx_packets": cnt.RxPackets, "rx_errors": cnt.RxErrors, "rx_dropped": cnt.RxDropped,
		"rx_multicast": cnt.RxMulticast, "tx_bytes": cnt.TxBytes, "tx_packets": cnt.TxPackets,
		"tx_errors": cnt.TxErrors, "tx_dropped": cnt.TxDropped}}
}

// uptime is the switch's, or the time since a pretended upgrade if that is shorter.
func (a *Agent) uptime(sys int64, now time.Time) int64 {
	if !a.restartedAt.IsZero() {
		if since := int64(now.Sub(a.restartedAt).Seconds()); since < sys {
			return since
		}
	}
	return sys
}

// portTable is one row per UniFi port, and the uplink port's speed.
func (a *Agent) portTable(now time.Time) ([]map[string]any, int, error) {
	ports, err := a.tel.Ports(a.layout.Netdevs())
	if err != nil {
		return nil, 0, err
	}
	if a.fdbAt.IsZero() || now.Sub(a.fdbAt) >= fdbEvery {
		fdb, err := a.tel.FDB()
		if err != nil {
			a.logOnce("fdb", "MAC table not read: %v", err)
		} else {
			a.logOnce("fdb", "")
		}
		a.fdb, a.fdbAt = fdb, now
	}
	if a.modulesAt.IsZero() || now.Sub(a.modulesAt) >= fdbEvery {
		a.readModules()
		a.modulesAt = now
	}
	pvids := a.show.PVIDs()
	bonds := a.bonds()
	macs := a.macTables(bonds.onMaster(a.fdb), bonds.pvids(pvids), now)
	uplinkSpeed := 0
	var shut map[string]int
	if a.Loops != nil {
		shut = a.Loops.Down()
	}
	rows := make([]map[string]any, 0, len(ports))
	for i, p := range ports {
		idx := i + 1
		media, caps := mediaOf(a.layout.Ports[i])
		stp := p.STPState
		if bond := bonds.of[p.Netdev]; bond != "" {
			stp = a.tel.STPState(bond)
		}
		if stp == "" {
			stp = "disabled"
		}
		if p.Netdev == a.cfg.Uplink {
			uplinkSpeed = p.Speed
		}
		cnt := a.sinceReset(p)
		table := macs[p.Netdev]
		if table == nil {
			table = []map[string]any{}
		}
		row := map[string]any{
			"port_idx": idx, "media": media, "speed_caps": caps, "is_uplink": p.Netdev == a.cfg.Uplink,
			"enable": p.Enabled, "up": p.Up, "speed": p.Speed, "full_duplex": p.FullDuplex,
			"autoneg":  a.show.DeviceOption(p.Netdev, "autoneg") != "0",
			"rx_bytes": cnt.RxBytes, "tx_bytes": cnt.TxBytes, "rx_packets": cnt.RxPackets, "tx_packets": cnt.TxPackets,
			"rx_errors": cnt.RxErrors, "tx_errors": cnt.TxErrors, "rx_dropped": cnt.RxDropped, "tx_dropped": cnt.TxDropped,
			"rx_multicast": cnt.RxMulticast, "stp_state": stp,
			"mac_table": table, "mac_table_count": len(table),
			"dot1x_mode": "unknown", "dot1x_status": "disabled", "anomalies": 0,
			"jumbo": p.MTU > 1500, "link_down_count": p.LinkDowns,
		}
		row["satisfaction"], row["satisfaction_reason"] = satisfaction(cnt)
		if a.PoE == nil {
			row["port_poe"], row["poe_caps"] = false, 0
		}
		if a.features.Dot1X {
			row["dot1x_mode"], row["dot1x_status"] = a.dot1xWords(p.Netdev)
		}
		if a.PoE != nil {
			poeRow(row, a.poe, p.Netdev)
		}
		if a.Backup != nil && p.Netdev == a.cfg.Backup && a.Backup.Down() {
			row["enable"], row["error_disabled"], row["error_disabled_reason"] = true, true, loopguard.Loop
		}
		if reason, ok := shut[p.Netdev]; ok {
			// Down because the agent shut it, not by the controller's word.
			row["enable"], row["error_disabled"], row["error_disabled_reason"] = true, true, reason
		}
		if a.layout.Kind(idx) == openwrt.SFP {
			mod, found := a.modules[p.Netdev]
			row["sfp_found"] = found
			if found {
				row["sfp_vendor"], row["sfp_part"], row["sfp_serial"], row["sfp_rev"] = mod.Vendor, mod.Part, mod.Serial, mod.Revision
				if mod.Compliance != "" {
					row["sfp_compliance"] = mod.Compliance
				}
				if d := mod.Diag; d != nil {
					row["sfp_temperature"], row["sfp_current"] = round(d.Celsius, 1), round(d.BiasMA, 2)
					row["sfp_txpower"], row["sfp_rxpower"] = round(d.TxDBm, 2), round(d.RxDBm, 2)
				}
			}
		}
		rows = append(rows, row)
	}
	bonds.annotate(rows, a.layout)
	return rows, uplinkSpeed, nil
}

// satisfaction is how a UniFi switch scores a port, as satisfaction() in agent/dragoman.py: 100, less 10 (reason bit 1)
// for drops, less 15 (bit 2) for errors.
func satisfaction(c telemetry.Counters) (score, reason int) {
	score = 100
	if c.RxDropped+c.TxDropped > 0 {
		score, reason = score-10, reason|1
	}
	if c.RxErrors+c.TxErrors > 0 {
		score, reason = score-15, reason|2
	}
	return score, reason
}

// switchSatisfaction is the mean of the ports in use, 100 with none.
func switchSatisfaction(rows []map[string]any) int {
	sum, n := 0, 0
	for _, row := range rows {
		if row["up"] == true {
			sum, n = sum+row["satisfaction"].(int), n+1
		}
	}
	if n == 0 {
		return 100
	}
	return int(math.Round(float64(sum) / float64(n)))
}

// spanningTree is the bridge's own priority, the root it sees and the ports' path costs, left out while they cannot be
// read. The kernel knows the root and the costs only while it runs spanning tree itself (stp_state 1): with ustpd
// (2) it names this switch as the root whatever the real one. A bridge id reads 8000.0200000000ab.
func (a *Agent) spanningTree(m map[string]any, rows []map[string]any) {
	for _, port := range a.layout.Netdevs() {
		br := a.tel.Master(port)
		n, err := strconv.Atoi(a.tel.File("sys/class/net", br, "bridge/priority"))
		if br == "" || err != nil {
			continue
		}
		m["stp_priority"] = n
		if a.tel.File("sys/class/net", br, "bridge/stp_state") != "1" {
			return
		}
		_, root, _ := strings.Cut(a.tel.File("sys/class/net", br, "bridge/root_id"), ".")
		if b, err := hex.DecodeString(root); err == nil && len(b) == 6 {
			m["root_switch"] = net.HardwareAddr(b).String()
		}
		for i, row := range rows {
			if cost, err := strconv.Atoi(a.tel.File("sys/class/net", a.layout.Netdev(i+1), "brport/path_cost")); err == nil {
				row["stp_pathcost"] = cost
			}
		}
		return
	}
}

// round is v to n decimals.
func round(v float64, n int) float64 {
	p := math.Pow10(n)
	return math.Round(v*p) / p
}

// readModules reads the module in each SFP+ cage (an I2C read of up to 512 bytes, so seldom: with the MAC
// tables). A cage whose module cannot be read is reported empty, and the error logged once.
func (a *Agent) readModules() {
	a.modules = map[string]telemetry.SFPModule{}
	for idx := 1; idx <= a.layout.NumPorts(); idx++ {
		if a.layout.Kind(idx) != openwrt.SFP {
			continue
		}
		dev := a.layout.Netdev(idx)
		mod, found, err := a.tel.Module(dev)
		if err != nil {
			a.logOnce("sfp "+dev, "%s: SFP module not read: %v", dev, err)
			continue
		}
		a.logOnce("sfp "+dev, "")
		if found {
			a.modules[dev] = mod
		}
	}
}

// macTables is each port's MAC table. "uptime" is how long the agent has seen the address on that port and VLAN
// (since its own start at most), "age" the time since the address's last frame when the kernel knows it. An entry
// without a VLAN is put on the port's native one. "1x_identity" is the user name of a host 802.1X let in, as a UniFi switch sends it.
func (a *Agent) macTables(fdb []telemetry.FDBEntry, pvids map[string]int, now time.Time) map[string][]map[string]any {
	seen := make(map[string]time.Time, len(fdb))
	out := map[string][]map[string]any{}
	for _, e := range fdb {
		vlan := e.VLAN
		if vlan == 0 {
			vlan = pvids[e.Netdev]
		}
		if vlan == 0 {
			vlan = 1
		}
		key := e.MAC + "|" + e.Netdev + "|" + strconv.Itoa(vlan)
		first, ok := a.learned[key]
		if !ok {
			first = now
		}
		seen[key] = first
		up := int(now.Sub(first).Seconds())
		up = max(up, e.Age)
		entry := map[string]any{"mac": e.MAC, "vlan": vlan, "static": e.Static, "age": e.Age, "uptime": up}
		if a.features.Dot1X && a.Dot1X != nil {
			if user := a.Dot1X.Users(e.Netdev)[e.MAC]; user != "" {
				entry["1x_identity"] = user
			}
		}
		out[e.Netdev] = append(out[e.Netdev], entry)
	}
	a.learned = seen
	return out
}

// lldpTable is the neighbours as a UniFi switch reports them, the entries the Python agent sends (agent/cisco.py):
// the controller places this switch under the device whose MAC is an entry's chassis_id, on its port_id. A
// neighbour whose chassis ID is not a MAC is left out, as it cannot be a UniFi device.
func lldpTable(l openwrt.Layout, heard []lldp.Heard) []map[string]any {
	out := []map[string]any{}
	for _, h := range heard {
		idx := l.PortIndex(h.Port)
		if !h.ChassisMAC || idx == 0 {
			continue
		}
		out = append(out, map[string]any{"chassis_id": strings.ToUpper(h.ChassisID), "is_wired": true,
			"local_port_idx": idx, "local_port_name": fmt.Sprintf("Port %d", idx), "port_descr": h.PortDescr,
			"port_id": h.PortID})
	}
	return out
}

// localAddress is the address to report and its netmask: the configured one, or the switch's own source address
// toward the controller (a UDP connect sends nothing).
func (a *Agent) localAddress(informURL string) (string, string) {
	ip := a.cfg.IP
	if ip == "" {
		u, err := url.Parse(informURL)
		if err != nil {
			return "", ""
		}
		port := u.Port()
		if port == "" {
			port = "8080"
		}
		c, err := net.Dial("udp", net.JoinHostPort(u.Hostname(), port))
		if err != nil {
			return "", ""
		}
		ip = c.LocalAddr().(*net.UDPAddr).IP.String()
		_ = c.Close()
	}
	return ip, netmask(ip)
}

// netmask is the mask of the interface address ip, or "".
func netmask(ip string) string {
	want, err := netip.ParseAddr(ip)
	if err != nil {
		return ""
	}
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return ""
	}
	for _, addr := range addrs {
		n, ok := addr.(*net.IPNet)
		if !ok {
			continue
		}
		mask := n.Mask
		if len(mask) == net.IPv6len {
			mask = mask[12:]
		}
		if a, ok := netip.AddrFromSlice(n.IP); ok && a.Unmap() == want && len(mask) == net.IPv4len {
			return net.IP(mask).String()
		}
	}
	return ""
}

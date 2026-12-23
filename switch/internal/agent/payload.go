package agent

import (
	"fmt"
	"net"
	"net/netip"
	"net/url"
	"strconv"
	"strings"
	"time"

	"oddparts.dev/unifi-emu/catalog/capbits"
	"oddparts.dev/unifi-emu/inform"

	"github.com/wmcparla/dragoman/switch/internal/lldp"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// Port media and speed capabilities as real UniFi switches report them (docs/protocol.md, "Informs").
const (
	mediaCopper = "2P5GE"
	capsCopper  = 1048687
	mediaSFP    = "SFP+"
	capsSFP     = 1048928
)

// Capability claims: only what the translators do, removal included (docs/switch.md, "What is claimed"). STP
// (switch.stp.*), port isolation (switch.port.N.isolation), storm control (switch.port.N.stormctrl.*, in packets per
// second: storm_control_caps has no IN_PERCENTAGE), IGMP snooping (switch.vlan.N.igmp_*, the basic claim, not
// IGMP_SNOOPING_ADVANCED), jumbo frames (switch.jumboframes, switch.mtu), egress rate limits
// (switch.port.N.egress_rate_limit_kbps), LLDP-MED (switch.port.N.lldpmed.opmode, switch.vlan.N.port.N.voice), DHCP
// snooping (switch.dhcp_snoop.status), loop protection (switch.port.N.keepalive, and the port-recovery command), one mirror session (max_mirror_sessions,
// switch.port.N.opmode=mirror) and VLANs as access and tagged ports (vlan_caps 6, what a USW Flex 2.5G claims). Port
// enable and forced speed have no bit. Nothing in fw_caps but unifi-emu's placeholder bit, which nothing reads.
var switchCaps = map[string]any{
	"feature_caps": capbits.SwitchCapSTP | capbits.SwitchCapPortIsolation | capbits.SwitchCapStormControl |
		capbits.SwitchCapLLDPMED | capbits.SwitchCapDHCPSnooping | capbits.SwitchCapKeepaliveLoopProtection |
		capbits.SwitchCapEgressRateLimit | capbits.SwitchCapIGMPSnooping | capbits.SwitchCapJumbo,
	"feature_caps2":       0,
	"stp_caps":            0,
	"storm_control_caps":  0,
	"vlan_caps":           capbits.SwitchVLANCapAccess | capbits.SwitchVLANCapTagging,
	"igmp_snoop_caps":     0,
	"max_mirror_sessions": openwrt.MaxMirrorSessions,
}

// descriptor is the identity the Session reports, and the port layout behind its ethernet_table.
func descriptor(mac, model, display, version, hostname, ip, uplink string) inform.Descriptor {
	d := inform.Descriptor{MAC: mac, Serial: serial(mac), Model: model, ModelDisplay: display, Version: version,
		IP: ip, Hostname: hostname, Type: "usw", FWCaps: inform.PlaceholderFWCaps}
	for idx := 1; idx <= openwrt.NumPorts; idx++ {
		media := mediaCopper
		if openwrt.Kind(idx) == openwrt.SFP {
			media = mediaSFP
		}
		dev := openwrt.Netdev(idx)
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
	m["switch_caps"] = switchCaps

	sys, err := a.tel.System()
	if err != nil {
		a.logOnce("system", "system figures not read: %v", err)
	} else {
		m["uptime"] = a.uptime(sys.Uptime, now)
	}
	if !st.Adopted {
		return // a pending device reports its identity only, as the Session's own payload does
	}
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
		m["kernel_version"] = sys.Kernel
	}
	m["architecture"] = "mips"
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
	if a.nb != nil {
		m["lldp_table"] = lldpTable(a.nb.Neighbours())
	}
	// The management interface, as the Python agent reports it: the controller resolves "uplink" in if_table.
	m["uplink"] = "eth0"
	m["if_table"] = []map[string]any{{"name": "eth0", "mac": a.cfg.MAC, "ip": ip, "netmask": mask, "up": true,
		"full_duplex": true, "num_port": openwrt.NumPorts, "speed": uplinkSpeed}}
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
	ports, err := a.tel.Ports(openwrt.Netdevs())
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
	macs := a.macTables(a.fdb, pvids, now)
	uplinkSpeed := 0
	var looped map[string]bool
	if a.Loops != nil {
		looped = a.Loops.Down()
	}
	rows := make([]map[string]any, 0, len(ports))
	for i, p := range ports {
		idx := i + 1
		media, caps := mediaCopper, capsCopper
		if openwrt.Kind(idx) == openwrt.SFP {
			media, caps = mediaSFP, capsSFP
		}
		stp := p.STPState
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
		}
		if looped[p.Netdev] {
			// Down because the agent shut it, not by the controller's word. Reason 1 is a loop found by keepalive.
			row["enable"], row["error_disabled"], row["error_disabled_reason"] = true, true, 1
		}
		if openwrt.Kind(idx) == openwrt.SFP {
			mod, found := a.modules[p.Netdev]
			row["sfp_found"] = found
			if found {
				row["sfp_vendor"], row["sfp_part"], row["sfp_serial"], row["sfp_rev"] = mod.Vendor, mod.Part, mod.Serial, mod.Revision
				if mod.Compliance != "" {
					row["sfp_compliance"] = mod.Compliance
				}
			}
		}
		rows = append(rows, row)
	}
	return rows, uplinkSpeed, nil
}

// readModules reads the ID page of the module in each SFP+ cage (an I2C read of 256 bytes, so seldom: with the MAC
// tables). A cage whose module cannot be read is reported empty, and the error logged once.
func (a *Agent) readModules() {
	a.modules = map[string]telemetry.SFPModule{}
	for idx := 1; idx <= openwrt.NumPorts; idx++ {
		if openwrt.Kind(idx) != openwrt.SFP {
			continue
		}
		dev := openwrt.Netdev(idx)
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
// without a VLAN is put on the port's native one.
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
		out[e.Netdev] = append(out[e.Netdev], map[string]any{"mac": e.MAC, "vlan": vlan, "static": e.Static,
			"age": e.Age, "uptime": up})
	}
	a.learned = seen
	return out
}

// lldpTable is the neighbours as a UniFi switch reports them, the entries the Python agent sends (agent/cisco.py):
// the controller places this switch under the device whose MAC is an entry's chassis_id, on its port_id. A
// neighbour whose chassis ID is not a MAC is left out, as it cannot be a UniFi device.
func lldpTable(heard []lldp.Heard) []map[string]any {
	out := []map[string]any{}
	for _, h := range heard {
		idx := openwrt.PortIndex(h.Port)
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

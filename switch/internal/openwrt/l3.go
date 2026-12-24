package openwrt

import (
	"fmt"
	"net"
	"net/netip"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

// The other UCI configs routing needs a share of, and the services that read them.
const (
	FirewallConfig = "firewall"
	DHCPConfig     = "dhcp"
)

const (
	// MaxRoutedNetworks and MaxStaticRoutes are the limits claimed: what a USW was seen to be given (docs/protocol.md).
	MaxRoutedNetworks = 64
	MaxStaticRoutes   = 256

	maxLease     = 365 * 86400 // seconds
	defaultLease = 86400
	minLease     = 120 // dnsmasq's
)

// RoutedDevicePrefix begins the name of the device section of each network the switch routes.
const RoutedDevicePrefix = Prefix + "l3dev_"

// L3 is the layer 3 part of a system_cfg: switch.routing_enabled and switch.routing_interface.N.*.
type L3 struct {
	Enabled  bool
	Networks []RoutedNetwork // by N
}

// RoutedNetwork is one switch.routing_interface.N: a network the switch is the router of, or the transit to the gateway
// that the controller makes itself (no Type).
type RoutedNetwork struct {
	Keys   map[string]string // id, name, vlan, ip, mask, type, opmode, purpose, dhcp_server.*
	Routes []StaticRoute     // by K
	Relay  []string          // dhcp_relay.K.ip
	DNS    []string          // dhcp_server.dns.K
	N      int
}

// StaticRoute is one route.K of a routed network.
type StaticRoute struct {
	Keys map[string]string // name, prefix, mask, gateway, interface
	K    int
}

var (
	reRouted    = regexp.MustCompile(`^switch\.routing_interface\.(\d+)\.(.+)$`)
	reRoute     = regexp.MustCompile(`^route\.(\d+)\.(\w+)$`)
	reRelay     = regexp.MustCompile(`^dhcp_relay\.(\d+)\.ip$`)
	reServerDNS = regexp.MustCompile(`^dhcp_server\.dns\.(\d+)$`)
)

func parseL3(kv map[string]string) L3 {
	type raw struct {
		keys       map[string]string
		routes     map[int]map[string]string
		relay, dns map[int]string
	}
	nets := map[int]*raw{}
	for k, v := range kv {
		m := reRouted.FindStringSubmatch(k)
		if m == nil {
			continue
		}
		n, _ := strconv.Atoi(m[1])
		r := nets[n]
		if r == nil {
			r = &raw{map[string]string{}, map[int]map[string]string{}, map[int]string{}, map[int]string{}}
			nets[n] = r
		}
		if s := reRoute.FindStringSubmatch(m[2]); s != nil {
			i, _ := strconv.Atoi(s[1])
			if r.routes[i] == nil {
				r.routes[i] = map[string]string{}
			}
			r.routes[i][s[2]] = v
		} else if s := reRelay.FindStringSubmatch(m[2]); s != nil {
			i, _ := strconv.Atoi(s[1])
			r.relay[i] = v
		} else if s := reServerDNS.FindStringSubmatch(m[2]); s != nil {
			i, _ := strconv.Atoi(s[1])
			r.dns[i] = v
		} else {
			r.keys[m[2]] = v
		}
	}
	out := L3{Enabled: kv["switch.routing_enabled"] == "true"}
	for _, n := range sortedKeys(nets) {
		r := nets[n]
		net := RoutedNetwork{N: n, Keys: r.keys}
		for _, k := range sortedKeys(r.routes) {
			net.Routes = append(net.Routes, StaticRoute{K: k, Keys: r.routes[k]})
		}
		for _, k := range sortedKeys(r.relay) {
			net.Relay = append(net.Relay, r.relay[k])
		}
		for _, k := range sortedKeys(r.dns) {
			net.DNS = append(net.DNS, r.dns[k])
		}
		out.Networks = append(out.Networks, net)
	}
	return out
}

func sortedKeys[V any](m map[int]V) []int {
	out := make([]int, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	slices.Sort(out)
	return out
}

// L3Env is what routing depends on besides the controller's config.
type L3Env struct {
	Network    Show           // the switch's network config: what others made in it is left alone
	Firewall   Show           // the switch's firewall config
	Controller netip.Addr     // the address informed
	Management []netip.Prefix // the management interface's own networks
	Gateway    netip.Addr     // the management interface's next hop toward the controller, if the controller is not on-link
	Default    netip.Addr     // the management interface's default gateway, if it has one
	NoDHCP     string         // why DHCP cannot be served or relayed, "" when it can
}

// L3Sections is what routing puts in each config.
type L3Sections struct {
	Network, Firewall, DHCP []Section
}

// routed is a network that passed the checks.
type routed struct {
	RoutedNetwork
	vid     int
	addr    netip.Prefix // the switch's address in it
	iface   string
	transit bool
	guest   bool
	dhcp    bool // served or relayed
}

func (r routed) device() string { return fmt.Sprintf("%s.%d", BridgeDevice, r.vid) }

func (r routed) zone() string {
	switch {
	case r.transit:
		return Prefix + "transit"
	case r.guest:
		return fmt.Sprintf("%sguest%d", Prefix, r.vid)
	}
	return Prefix + "routed"
}

// RenderL3 is the networks the switch routes, their static routes, DHCP and firewall (docs/switch.md, "Routing"), and
// notes on what was left out. A network or route that would touch the management interface, or what somebody made by
// hand, is left out and noted, never written over it.
func RenderL3(cfg Cfg, env L3Env) (L3Sections, []string) {
	var out L3Sections
	var notes []string
	note := func(format string, a ...any) { notes = append(notes, fmt.Sprintf(format, a...)) }
	if !cfg.L3.Enabled {
		return out, nil
	}
	for _, name := range env.Firewall.Order {
		if s := env.Firewall.Sections[name]; s.Type == "defaults" && strings.EqualFold(s.Get("forward"), "accept") {
			note("routing: the firewall forwards by default (firewall defaults, option forward ACCEPT), so networks could " +
				"not be kept apart; nothing is routed until that is REJECT or DROP")
			return out, notes
		}
	}
	nets := env.networks(cfg, note)
	if len(nets) == 0 {
		return out, notes
	}
	for i := range nets {
		n := &nets[i]
		out.Network = append(out.Network,
			// No IPv6 on it: the controller routes IPv4 only, and an IPv6 packet a host sends to the switch's MAC goes nowhere.
			*n.deviceSection(cfg.L3Processor),
			*newSection(fmt.Sprintf("l3_%d", n.vid), "interface").set("device", n.device()).set("proto", "static").
				set("ipaddr", n.addr).set("delegate", 0))
		var dhcp []Section
		dhcp, n.dhcp = n.dhcpSections(env, note)
		out.DHCP = append(out.DHCP, dhcp...)
	}
	out.Network = append(out.Network, env.routes(nets, note)...)
	out.Network = append(out.Network, env.answers()...)
	out.Firewall = firewallSections(nets)
	return out, notes
}

// deviceSection is a routed network's device. An isolated one checks the way back to a packet's source: nothing in the chip
// can, so the driver leaves its packets to the kernel, and with them the firewall that isolates it. processor is that for
// every network, loosely, as the transit may bring packets from anywhere.
func (r routed) deviceSection(processor bool) *Section {
	s := newSection(fmt.Sprintf("l3dev_%d", r.vid), "device").set("name", r.device()).set("ipv6", 0)
	switch {
	case r.guest:
		s.set("rpfilter", "strict")
	case processor:
		s.set("rpfilter", "loose")
	}
	return s
}

// networks is the routed networks that can be made.
func (env L3Env) networks(cfg Cfg, note func(string, ...any)) []routed {
	var out []routed
	management := env.Network.ManagementDevice()
	for _, n := range cfg.L3.Networks {
		what := fmt.Sprintf("routed network %q", n.Keys["name"])
		addr, ok := parsePrefix(n.Keys["ip"], n.Keys["mask"])
		vid, err := strconv.Atoi(n.Keys["vlan"])
		if !ok || err != nil || !vidInRange(vid) || addr.Bits() < 8 || addr.Bits() > 30 ||
			!addr.Addr().IsGlobalUnicast() || addr.Addr() == addr.Masked().Addr() || addr.Addr() == lastAddr(addr) {
			note("%s: no usable VLAN or address (VLAN %q, %q %q); not routed", what, n.Keys["vlan"], n.Keys["ip"], n.Keys["mask"])
			continue
		}
		r := routed{RoutedNetwork: n, vid: vid, addr: addr, iface: fmt.Sprintf("%sl3_%d", Prefix, vid),
			transit: n.Keys["type"] == "", guest: n.Keys["purpose"] == "guest"}
		switch {
		case r.device() == management:
			note("%s: VLAN %d is the switch's management network, which the agent never touches; not routed", what, vid)
			continue
		case !slices.ContainsFunc(cfg.VLANs, func(v VLAN) bool { return v.ID == strconv.Itoa(vid) }):
			note("%s: the config has no VLAN %d; not routed", what, vid)
			continue
		}
		if by := env.Network.handMadeOn(r.device(), vid); by != "" {
			note("%s: network.%s already uses VLAN %d and is not the agent's; left as it is, and the network is not routed "+
				"(remove it by hand to let UniFi route it)", what, by, vid)
			continue
		}
		if with := env.overlap(addr, out); with != "" {
			note("%s: %s overlaps %s; not routed", what, addr.Masked(), with)
			continue
		}
		if slices.ContainsFunc(out, func(o routed) bool { return o.vid == vid }) {
			note("%s: VLAN %d is routed already; not routed twice", what, vid)
			continue
		}
		out = append(out, r)
	}
	return out
}

// overlap names what a new network's addresses clash with, or "".
func (env L3Env) overlap(p netip.Prefix, others []routed) string {
	for _, m := range env.Management {
		if m.Overlaps(p) {
			return "the management network"
		}
	}
	for _, name := range env.Network.Order {
		s := env.Network.Sections[name]
		if s.Type != "interface" || strings.HasPrefix(name, Prefix) {
			continue
		}
		for _, ip := range s.Options["ipaddr"] {
			have, ok := parsePrefix(ip, s.Get("netmask"))
			if !ok {
				have, _ = netip.ParsePrefix(ip)
			}
			if have.IsValid() && have.Overlaps(p) {
				return "network." + name
			}
		}
	}
	for _, o := range others {
		if o.addr.Overlaps(p) {
			return fmt.Sprintf("routed network %q", o.Keys["name"])
		}
	}
	return ""
}

// routes is the static routes, and the one that keeps the agent's own way to the controller.
//
// The transit's default route is written as its two halves, 0.0.0.0/1 and 128.0.0.0/1. The management interface may have
// a default route of its own, and two of the same metric replace each other in the kernel: which one is left would depend
// on the order netifd sets them. The halves win over it without touching it. They would also take the agent's informs, if
// the controller is behind a gateway, so it gets a host route by the management interface's gateway.
func (env L3Env) routes(nets []routed, note func(string, ...any)) []Section {
	var out []Section
	taken := map[netip.Prefix]bool{}
	onLink := func(a netip.Addr) bool {
		return slices.ContainsFunc(env.Management, func(m netip.Prefix) bool { return m.Contains(a) })
	}
	pinned := false
	inside := slices.ContainsFunc(nets, func(n routed) bool { return n.addr.Contains(env.Controller) })
	if env.Controller.Is4() && !onLink(env.Controller) && !inside {
		host := netip.PrefixFrom(env.Controller, 32)
		if env.Gateway.IsValid() {
			out = append(out, *newSection("l3_controller", "route").set("interface", ManagementInterface).
				set("target", host).set("gateway", env.Gateway))
			taken[host], pinned = true, true
		}
	}
	for _, n := range nets {
		for _, r := range n.Routes {
			what := fmt.Sprintf("route %q", r.Keys["name"])
			dst, ok := parsePrefix(r.Keys["prefix"], r.Keys["mask"])
			if !ok {
				note("%s: no valid prefix (%q %q); left out", what, r.Keys["prefix"], r.Keys["mask"])
				continue
			}
			dst = dst.Masked()
			s := newSection(fmt.Sprintf("route_%d_%d", n.N, r.K), "route")
			gw := r.Keys["gateway"]
			switch {
			case gw == "Null0":
				s.set("interface", n.iface).set("type", "blackhole")
			case gw != "":
				hop, err := netip.ParseAddr(gw)
				i := slices.IndexFunc(nets, func(o routed) bool { return err == nil && o.addr.Contains(hop) && o.addr.Addr() != hop })
				if i < 0 {
					note("%s: next hop %q is in no network this switch routes; left out", what, gw)
					continue
				}
				s.set("interface", nets[i].iface).set("gateway", hop)
			default:
				i := slices.IndexFunc(nets, func(o routed) bool { return o.id() == r.Keys["interface"] })
				if i < 0 {
					note("%s: interface %q is not a network this switch routes; left out", what, r.Keys["interface"])
					continue
				}
				s.set("interface", nets[i].iface)
			}
			halves := []netip.Prefix{dst}
			if dst.Bits() == 0 {
				halves = []netip.Prefix{netip.MustParsePrefix("0.0.0.0/1"), netip.MustParsePrefix("128.0.0.0/1")}
			}
			switch {
			case slices.ContainsFunc(env.Management, func(m netip.Prefix) bool { return m.Overlaps(dst) && dst.Bits() >= m.Bits() }):
				note("%s: %s is in the management network; left out", what, dst)
				continue
			case slices.ContainsFunc(halves, func(p netip.Prefix) bool { return taken[p] }):
				note("%s: there is a route to %s already; left out", what, dst)
				continue
			case dst.Contains(env.Controller) && !onLink(env.Controller) && !inside && !pinned:
				note("%s: it would take the agent's way to the controller, whose gateway on the management network is not known; left out", what)
				continue
			}
			for i, p := range halves {
				h := Section{Name: s.Name, Type: s.Type, Options: slices.Clone(s.Options)}
				if len(halves) > 1 {
					h.Name += string(rune('a' + i))
				}
				taken[p] = true
				out = append(out, *h.set("target", p))
			}
		}
	}
	return out
}

// answersTable is the routing table of answers, and the priorities of its rules.
const answersTable = 210

// answers keeps what the switch says from its management address on the management network's own way. Without it the
// transit's default route takes the answers to somebody who asked from behind the management gateway, such as an SSH session, and
// they come out somewhere else than they went in. Its rules are for what the switch itself sends (in loopback), which the
// realtek driver knows; any other rule would take routing out of the chip.
func (env L3Env) answers() []Section {
	if !env.Default.Is4() || len(env.Management) == 0 {
		return nil
	}
	rule := func(name string, priority int) *Section {
		return newSection(name, "rule").set("in", "loopback").set("src", env.Management[0]).set("priority", priority)
	}
	return []Section{
		*newSection("l3_answers", "route").set("interface", ManagementInterface).set("target", "0.0.0.0/0").
			set("gateway", env.Default).set("table", answersTable),
		// Everything the main table knows better than by a default route, then the default of its own.
		*rule("l3_answers_near", answersTable).set("lookup", 254).set("suppress_prefixlength", 1),
		*rule("l3_answers_far", answersTable+1).set("lookup", answersTable),
	}
}

func (r routed) id() string {
	if id := r.Keys["id"]; id != "" {
		return id
	}
	return strconv.Itoa(r.N)
}

// dhcpSections is a network's DHCP server or relay, for dnsmasq. It is given only to the networks the controller asks it for.
func (r routed) dhcpSections(env L3Env, note func(string, ...any)) ([]Section, bool) {
	mode := r.Keys["opmode"]
	switch mode {
	case "", "manual":
		return nil, false
	case "dhcp_server", "dhcp_relay":
	default:
		note("vlan %d: DHCP mode %q not translated", r.vid, mode)
		return nil, false
	}
	if env.NoDHCP != "" {
		note("vlan %d: no DHCP here: %s", r.vid, env.NoDHCP)
		return nil, false
	}
	if mode == "dhcp_relay" {
		var out []Section
		for i, server := range r.Relay {
			a, err := netip.ParseAddr(server)
			if err != nil || !a.Is4() {
				note("vlan %d: DHCP server %q to relay to is not an IPv4 address; left out", r.vid, server)
				continue
			}
			out = append(out, *newSection(fmt.Sprintf("relay_%d_%d", r.vid, i+1), "relay").
				set("local_addr", r.addr.Addr()).set("server_addr", a))
		}
		return out, len(out) > 0
	}
	first, err1 := netip.ParseAddr(r.Keys["dhcp_server.ipstart"])
	last, err2 := netip.ParseAddr(r.Keys["dhcp_server.ipend"])
	if err1 != nil || err2 != nil || !r.addr.Contains(first) || !r.addr.Contains(last) || last.Less(first) ||
		first == r.addr.Masked().Addr() || last == lastAddr(r.addr) {
		note("vlan %d: DHCP range %q to %q is not in %s; no DHCP server", r.vid, r.Keys["dhcp_server.ipstart"],
			r.Keys["dhcp_server.ipend"], r.addr.Masked())
		return nil, false
	}
	gw := r.addr.Addr()
	if v := r.Keys["dhcp_server.gateway"]; v != "" {
		if a, err := netip.ParseAddr(v); err == nil && a.Is4() {
			gw = a
		} else {
			note("vlan %d: DHCP gateway %q is not an IPv4 address; the switch's own %s given out", r.vid, v, gw)
		}
	}
	lease := defaultLease
	if v := r.Keys["dhcp_server.leasetime"]; v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 && n <= maxLease {
			lease = max(n, minLease)
		} else {
			note("vlan %d: DHCP lease time %q not possible; one day given", r.vid, v)
		}
	}
	// Without servers dnsmasq would name itself, and the firewall lets nobody ask it: an empty option 6 names none.
	dns := "6"
	for _, d := range r.DNS {
		if a, err := netip.ParseAddr(d); err == nil && a.Is4() {
			dns += "," + d
		} else {
			note("vlan %d: DNS server %q is not an IPv4 address; left out", r.vid, d)
		}
	}
	base := toUint(r.addr.Masked().Addr())
	s := newSection(fmt.Sprintf("dhcp_%d", r.vid), "dhcp").set("interface", r.iface).set("start", toUint(first)-base).
		set("limit", toUint(last)-toUint(first)+1).set("leasetime", lease).set("force", 1).set("dhcpv4", "server").
		set("dhcpv6", "disabled").set("ra", "disabled").list("dhcp_option", []string{"3," + gw.String(), dns})
	return []Section{*s}, true
}

// firewallSections keeps the routed networks apart as the controller means it: the ordinary ones reach each other and the
// transit, an isolated one (Isolate Network) the transit alone, where the gateway decides. No zone of the switch's own
// is given a way in or out, so nothing is routed to or from the management network past the gateway's rules. Of the switch
// itself a routed network reaches ping, and DHCP where that is served.
func firewallSections(nets []routed) []Section {
	var zones []string
	devices := map[string][]string{}
	dhcp := map[string]bool{}
	for _, n := range nets {
		z := n.zone()
		if devices[z] == nil {
			zones = append(zones, z)
		}
		devices[z] = append(devices[z], n.device())
		dhcp[z] = dhcp[z] || n.dhcp
	}
	const transit = Prefix + "transit"
	short := func(z string) string { return strings.TrimPrefix(z, Prefix) }
	var out []Section
	for _, z := range zones {
		forward := "REJECT"
		if z == Prefix+"routed" {
			forward = "ACCEPT" // between its own networks
		}
		out = append(out, *newSection("zone_"+short(z), "zone").set("name", z).set("input", "REJECT").
			set("output", "ACCEPT").set("forward", forward).list("device", devices[z]))
		out = append(out, *newSection("ping_"+short(z), "rule").set("name", "UniFi ping "+short(z)).set("src", z).
			set("family", "ipv4").set("proto", "icmp").set("icmp_type", "echo-request").set("target", "ACCEPT"))
		if dhcp[z] {
			out = append(out, *newSection("dhcp_"+short(z), "rule").set("name", "UniFi DHCP "+short(z)).set("src", z).
				set("family", "ipv4").set("proto", "udp").set("dest_port", 67).set("target", "ACCEPT"))
		}
		if z != transit && devices[transit] != nil {
			for _, d := range [][2]string{{z, transit}, {transit, z}} {
				out = append(out, *newSection("fwd_"+short(d[0])+"_"+short(d[1]), "forwarding").set("src", d[0]).set("dest", d[1]))
			}
		}
	}
	return out
}

// ManagementDevice is the netdev the management interface is on, or "".
func (sh Show) ManagementDevice() string {
	if s := sh.Sections[ManagementInterface]; s != nil {
		return s.Get("device")
	}
	return ""
}

// RoutedDevices is the netdevs of the networks the switch routes for the controller, as its network config has them.
func (sh Show) RoutedDevices() []string {
	var out []string
	for _, name := range sh.Order {
		if strings.HasPrefix(name, RoutedDevicePrefix) {
			out = append(out, sh.Sections[name].Get("name"))
		}
	}
	return out
}

// Isolated says whether a routed network's device is an isolated network's (deviceSection).
func (sh Show) Isolated(device string) bool {
	return slices.ContainsFunc(sh.Order, func(name string) bool {
		s := sh.Sections[name]
		return strings.HasPrefix(name, RoutedDevicePrefix) && s.Get("name") == device && s.Get("rpfilter") == "strict"
	})
}

// handMadeOn is a section that is not the agent's and uses a VLAN of the bridge as a layer 3 device, or "".
func (sh Show) handMadeOn(device string, vid int) string {
	for _, name := range sh.Order {
		s := sh.Sections[name]
		if strings.HasPrefix(name, Prefix) || s.Type != "device" {
			continue
		}
		if s.Get("name") == device || s.Get("ifname") == BridgeDevice && s.Get("vid") == strconv.Itoa(vid) {
			return name
		}
	}
	for _, name := range sh.Order {
		s := sh.Sections[name]
		if strings.HasPrefix(name, Prefix) || s.Type != "interface" {
			continue
		}
		for _, key := range []string{"device", "ifname"} {
			for _, v := range s.Options[key] {
				if slices.ContainsFunc(strings.Fields(v), func(d string) bool { return d == device }) {
					return name
				}
			}
		}
	}
	return ""
}

// parsePrefix reads an IPv4 address and a dotted mask.
func parsePrefix(ip, mask string) (netip.Prefix, bool) {
	a, err1 := netip.ParseAddr(ip)
	m, err2 := netip.ParseAddr(mask)
	if err1 != nil || err2 != nil || !a.Is4() || !m.Is4() {
		return netip.Prefix{}, false
	}
	ones, bits := net.IPMask(m.AsSlice()).Size()
	return netip.PrefixFrom(a, ones), bits == 32 // 0 bits: the ones are not all in front
}

func toUint(a netip.Addr) uint32 {
	b := a.As4()
	return uint32(b[0])<<24 | uint32(b[1])<<16 | uint32(b[2])<<8 | uint32(b[3])
}

// lastAddr is a network's broadcast address.
func lastAddr(p netip.Prefix) netip.Addr {
	n := toUint(p.Masked().Addr()) | uint32(1<<(32-p.Bits())-1)
	return netip.AddrFrom4([4]byte{byte(n >> 24), byte(n >> 16), byte(n >> 8), byte(n)})
}

// ConfigPlan is how to get the agent's sections in another config than network to what they should be.
type ConfigPlan struct {
	Config  string
	Changed []string // sections written or deleted, as <config>.<section>
	Batch   string   // "" when nothing changes
}

// PlanConfig compares the agent's sections with a config. No section of anybody else is touched.
func PlanConfig(config string, desired []Section, cur Show) (ConfigPlan, error) {
	p := ConfigPlan{Config: config}
	var lines []string
	for _, name := range cur.Order {
		if strings.HasPrefix(name, Prefix) && !slices.ContainsFunc(desired, func(s Section) bool { return s.Name == name }) {
			p.Changed = append(p.Changed, config+"."+name)
			lines = append(lines, "delete "+config+"."+name)
		}
	}
	for _, s := range desired {
		have := cur.Sections[s.Name]
		if have != nil && same(s, have) {
			continue
		}
		l, err := s.linesIn(config)
		if err != nil {
			return p, err
		}
		if have == nil {
			l = l[1:] // nothing to delete
		}
		p.Changed = append(p.Changed, config+"."+s.Name)
		lines = append(lines, l...)
	}
	if len(lines) > 0 {
		p.Batch = strings.Join(lines, "\n") + "\n"
	}
	return p, nil
}

package openwrt

import (
	"net/netip"
	"slices"
	"strings"
	"testing"
)

const handmadeNetwork = `network.lan=interface
network.lan.device='switch.1'
network.lan.proto='static'
network.lan.ipaddr='192.0.2.10/28'
network.lan.gateway='192.0.2.1'
`

func l3Env(t *testing.T, network, controller string) L3Env {
	t.Helper()
	show, err := ParseShow(network)
	if err != nil {
		t.Fatal(err)
	}
	fw, err := ParseShowOf(FirewallConfig, "firewall.@defaults[0]=defaults\nfirewall.@defaults[0].forward='REJECT'\n")
	if err != nil {
		t.Fatal(err)
	}
	return L3Env{Network: show, Firewall: fw, Controller: netip.MustParseAddr(controller),
		Management: []netip.Prefix{netip.MustParsePrefix("192.0.2.0/28")}, Gateway: netip.MustParseAddr("192.0.2.1")}
}

// text is sections as batch lines without the deletes.
func text(t *testing.T, config string, sections []Section) string {
	t.Helper()
	p, err := PlanConfig(config, sections, Show{})
	if err != nil {
		t.Fatal(err)
	}
	return p.Batch
}

func has(t *testing.T, got string, lines ...string) {
	t.Helper()
	for _, l := range lines {
		if !strings.Contains(got, l+"\n") {
			t.Errorf("no %q in\n%s", l, got)
		}
	}
}

func TestRoutedNetworks(t *testing.T) {
	out, notes := RenderL3(cfgWith(t, "system_cfg_l3_dhcp_server.txt", nil), l3Env(t, handmadeNetwork, "192.0.2.5"))
	// 192.0.2.0/24 by interface: shorter than the management /28, which stays reachable.
	if len(notes) != 0 {
		t.Errorf("notes %q", notes)
	}
	net := text(t, Config, out.Network)
	has(t, net, "set network.unifi_l3dev_3913.name='switch.3913'", "set network.unifi_l3dev_3913.ipv6='0'",
		"set network.unifi_l3_3913.ipaddr='198.18.13.1/24'", "set network.unifi_l3_4040.ipaddr='198.18.253.2/24'",
		"set network.unifi_route_1_1a.target='0.0.0.0/1'", "set network.unifi_route_1_1b.target='128.0.0.0/1'",
		"set network.unifi_route_1_1b.gateway='198.18.253.1'", "set network.unifi_route_1_1b.interface='unifi_l3_4040'",
		"set network.unifi_route_2_1.type='blackhole'", "set network.unifi_route_2_1.target='203.0.113.128/25'",
		"set network.unifi_route_2_2.gateway='198.18.13.10'", "set network.unifi_route_2_3.interface='unifi_l3_3913'")
	if strings.Contains(net, "l3_controller") || strings.Contains(net, "network.lan") || strings.Contains(net, "'0.0.0.0/0'") {
		t.Errorf("the management interface's own way is touched:\n%s", net)
	}
	has(t, text(t, DHCPConfig, out.DHCP), "set dhcp.unifi_dhcp_3913.start='100'", "set dhcp.unifi_dhcp_3913.limit='100'",
		"set dhcp.unifi_dhcp_3913.leasetime='3600'", "add_list dhcp.unifi_dhcp_3913.dhcp_option='3,198.18.13.1'",
		"add_list dhcp.unifi_dhcp_3913.dhcp_option='6,198.18.13.53'", "set dhcp.unifi_dhcp_3913.interface='unifi_l3_3913'")
	has(t, text(t, FirewallConfig, out.Firewall), "add_list firewall.unifi_zone_routed.device='switch.3913'",
		"set firewall.unifi_zone_transit.forward='REJECT'", "set firewall.unifi_zone_routed.input='REJECT'",
		"set firewall.unifi_fwd_routed_transit.dest='unifi_transit'", "set firewall.unifi_dhcp_routed.dest_port='67'")
	if strings.Contains(text(t, FirewallConfig, out.Firewall), "unifi_dhcp_transit") {
		t.Error("DHCP let in from the transit")
	}
}

func TestAControllerBehindAGatewayKeepsItsWay(t *testing.T) {
	cfg := cfgWith(t, "system_cfg_l3_dhcp_server.txt", nil)
	env := l3Env(t, handmadeNetwork, "203.0.113.5")
	out, _ := RenderL3(cfg, env)
	has(t, text(t, Config, out.Network), "set network.unifi_l3_controller.interface='lan'",
		"set network.unifi_l3_controller.target='203.0.113.5/32'", "set network.unifi_l3_controller.gateway='192.0.2.1'")
	env.Gateway = netip.Addr{}
	out, notes := RenderL3(cfg, env)
	if net := text(t, Config, out.Network); strings.Contains(net, "/1'") || !strings.Contains(net, "unifi_route_2_2") {
		t.Errorf("default route without a way back to the controller:\n%s", net)
	}
	if len(notes) != 1 || !strings.Contains(notes[0], "the agent's way to the controller") {
		t.Errorf("notes %q", notes)
	}
}

func TestIsolatedNetworksReachTheTransitAlone(t *testing.T) {
	cfg := cfgWith(t, "system_cfg_l3_relay_acl_qos.txt", []string{"switch.vlan.90.id=3920", "switch.vlan.90.mode=tagged",
		"switch.routing_interface.3.id=3", "switch.routing_interface.3.name=other", "switch.routing_interface.3.type=vlan",
		"switch.routing_interface.3.vlan=3920", "switch.routing_interface.3.ip=198.18.20.1", "switch.routing_interface.3.mask=255.255.255.0",
		"switch.routing_interface.3.opmode=manual"})
	out, _ := RenderL3(cfg, l3Env(t, handmadeNetwork, "192.0.2.5"))
	var pairs []string
	for _, s := range out.Firewall {
		if s.Type == "forwarding" {
			pairs = append(pairs, s.Get("src")[0]+">"+s.Get("dest")[0])
		}
		if s.Type == "zone" && s.Get("name")[0] != "unifi_routed" && s.Get("forward")[0] != "REJECT" {
			t.Errorf("%v forwards", s.Get("name"))
		}
	}
	slices.Sort(pairs)
	if want := []string{"unifi_guest3913>unifi_transit", "unifi_routed>unifi_transit", "unifi_transit>unifi_guest3913",
		"unifi_transit>unifi_routed"}; !slices.Equal(pairs, want) {
		t.Errorf("%q", pairs)
	}
	has(t, text(t, DHCPConfig, out.DHCP), "set dhcp.unifi_relay_3913_1.local_addr='198.18.13.1'")
}

func TestWhatIsNotRouted(t *testing.T) {
	const n2 = "switch.routing_interface.2."
	for name, c := range map[string]struct {
		extra   []string
		network string
		change  func(*L3Env)
		note    string
		gone    string // what must not be in the network sections
	}{
		"management VLAN":     {extra: []string{n2 + "vlan=1"}, note: "which the agent never touches", gone: "switch.1'"},
		"management subnet":   {extra: []string{n2 + "ip=192.0.2.2", n2 + "mask=255.255.255.240"}, note: "overlaps the management network", gone: "3913"},
		"hand-made interface": {network: "network.iot=interface\nnetwork.iot.device='switch.3913'\n", note: "network.iot already uses VLAN 3913", gone: "3913"},
		"hand-made device": {network: "network.v=device\nnetwork.v.type='8021q'\nnetwork.v.ifname='switch'\nnetwork.v.vid='3913'\nnetwork.v.name='iot'\n",
			note: "network.v already uses VLAN 3913", gone: "3913"},
		"hand-made subnet": {network: "network.x=interface\nnetwork.x.device='switch.7'\nnetwork.x.ipaddr='198.18.13.9'\nnetwork.x.netmask='255.255.255.0'\n",
			note: "overlaps network.x", gone: "3913"},
		"a mask with holes":     {extra: []string{n2 + "mask=255.0.255.0"}, note: "no usable VLAN or address", gone: "3913"},
		"no such VLAN":          {extra: []string{n2 + "vlan=77"}, note: "the config has no VLAN 77", gone: "switch.77"},
		"twice the VLAN":        {extra: []string{n2 + "vlan=4040"}, note: "routed already", gone: "198.18.13.1/24"},
		"route into management": {extra: []string{n2 + "route.3.prefix=192.0.2.0", n2 + "route.3.mask=255.255.255.248"}, note: "in the management network", gone: "route_2_3"},
		"next hop nowhere":      {extra: []string{n2 + "route.2.gateway=10.9.9.9"}, note: "in no network this switch routes", gone: "10.9.9.9"},
		"quote in an address":   {extra: []string{n2 + "route.2.gateway=198.18.13.10'x"}, note: "in no network this switch routes", gone: "'x"},
		"a firewall that lets all through": {change: func(e *L3Env) {
			e.Firewall, _ = ParseShowOf(FirewallConfig, "firewall.d=defaults\nfirewall.d.forward='ACCEPT'\n")
		}, note: "forwards by default", gone: "network."},
	} {
		env := l3Env(t, handmadeNetwork+c.network, "192.0.2.5")
		if c.change != nil {
			c.change(&env)
		}
		out, notes := RenderL3(cfgWith(t, "system_cfg_l3_dhcp_server.txt", c.extra), env)
		if !slices.ContainsFunc(notes, func(n string) bool { return strings.Contains(n, c.note) }) {
			t.Errorf("%s: notes %q", name, notes)
		}
		if net := text(t, Config, out.Network); strings.Contains(net, c.gone) {
			t.Errorf("%s: %q in\n%s", name, c.gone, net)
		}
	}
}

func TestDHCPThatCannotBeServed(t *testing.T) {
	const d = "switch.routing_interface.2.dhcp_server."
	for _, c := range []struct {
		extra  []string
		noDHCP string
		note   string
		served bool
	}{
		{noDHCP: "dnsmasq is not installed", note: "no DHCP here: dnsmasq is not installed"},
		{extra: []string{d + "ipend=198.18.14.5"}, note: "is not in 198.18.13.0/24"},
		{extra: []string{d + "leasetime=forever"}, note: "one day given", served: true},
		{extra: []string{d + "gateway=nobody"}, note: "the switch's own 198.18.13.1 given out", served: true},
		{extra: []string{"switch.routing_interface.2.opmode=manual"}},
	} {
		env := l3Env(t, handmadeNetwork, "192.0.2.5")
		env.NoDHCP = c.noDHCP
		out, notes := RenderL3(cfgWith(t, "system_cfg_l3_dhcp_server.txt", c.extra), env)
		if (len(out.DHCP) > 0) != c.served || c.note != "" && !strings.Contains(strings.Join(notes, "\n"), c.note) {
			t.Errorf("%q: %d sections, notes %q", c.extra, len(out.DHCP), notes)
		}
		if !c.served && strings.Contains(text(t, FirewallConfig, out.Firewall), "dhcp") {
			t.Errorf("%q: DHCP let in", c.extra)
		}
	}
}

func TestRoutingOffIsNothing(t *testing.T) {
	out, notes := RenderL3(cfgWith(t, "system_cfg_l3_removed.txt", nil), l3Env(t, handmadeNetwork, "192.0.2.5"))
	if out.Network != nil || out.Firewall != nil || out.DHCP != nil || notes != nil {
		t.Errorf("%+v %q", out, notes)
	}
	notes = nil
	cfg := cfgWith(t, "system_cfg_l3_dhcp_server.txt", nil).Limit(Features{}, &notes)
	if cfg.L3.Enabled || !slices.Contains(notes, "routing not available on this switch") {
		t.Errorf("%+v %q", cfg.L3, notes)
	}
}

// What the switch answers from its management address goes back by the management gateway, not by the transit.
func TestAnswersGoBackTheirWay(t *testing.T) {
	cfg := cfgWith(t, "system_cfg_l3_dhcp_server.txt", nil)
	env := L3Env{Management: []netip.Prefix{netip.MustParsePrefix("192.0.2.0/24")}, Default: netip.MustParseAddr("192.0.2.1")}
	l3, _ := RenderL3(cfg, env)
	batch, err := batchOf(l3.Network)
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"unifi_l3_answers.table='210'", "unifi_l3_answers.gateway='192.0.2.1'",
		"unifi_l3_answers_near.in='loopback'", "unifi_l3_answers_near.src='192.0.2.0/24'", "unifi_l3_answers_near.lookup='254'",
		"unifi_l3_answers_near.suppress_prefixlength='1'", "unifi_l3_answers_near.priority='210'",
		"unifi_l3_answers_far.in='loopback'", "unifi_l3_answers_far.lookup='210'", "unifi_l3_answers_far.priority='211'"} {
		if !strings.Contains(batch, want) {
			t.Errorf("no %s", want)
		}
	}
	env.Default = netip.Addr{}
	if l3, _ = RenderL3(cfg, env); slices.ContainsFunc(l3.Network, func(s Section) bool { return s.Type == "rule" }) {
		t.Error("rules without a gateway to answer by")
	}
}

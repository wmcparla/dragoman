package openwrt

import (
	"fmt"
	"maps"
	"slices"
	"strings"
	"testing"
)

func aggregate(id int, ports ...int) []string {
	var out []string
	for _, p := range ports {
		out = append(out, fmt.Sprintf("switch.port.%d.opmode=aggregate", p), fmt.Sprintf("switch.port.%d.lag=%d", p, id))
	}
	return out
}

func lagged(t *testing.T, extra ...string) Cfg {
	cfg := udm(t, extra...)
	cfg.LAG = true
	return cfg
}

func TestAggregation(t *testing.T) {
	cfg := lagged(t, append(aggregate(3, 9, 10), "switch.port.9.isolation=enabled", "switch.port.10.pvid=99")...)
	batch, notes := render(t, cfg)
	want := []string{"set network.unifi_bond3='device'", "set network.unifi_bond3.name='bond3'", "set network.unifi_bond3.type='bonding'",
		"set network.unifi_bond3.policy='802.3ad'", "set network.unifi_bond3.xmit_hash_policy='layer2+3'",
		"set network.unifi_bond3.monitor_interval='100'", "add_list network.unifi_bond3.ports='lan9'",
		"add_list network.unifi_bond3.ports='lan10'", "set network.unifi_bond3.isolate='1'"}
	got := section(batch, "bond3")
	got[0] = strings.Replace(got[0], "=device", "='device'", 1)
	for _, w := range want {
		if !slices.Contains(got, w) {
			t.Errorf("no %s in %q", w, got)
		}
	}
	if len(notes) != 0 {
		t.Errorf("notes %q", notes)
	}
	bridge := strings.Join(section(batch, "switch"), "\n")
	if !strings.Contains(bridge, "ports='bond3'") || strings.Contains(bridge, "'lan9'") || strings.Contains(bridge, "'lan10'") {
		t.Errorf("bridge %s", bridge)
	}
	// The master's networks count, the other member's (a native VLAN of 99) do not.
	if strings.Contains(batch, "'lan9:") || strings.Contains(batch, "'lan10:") || !strings.Contains(batch, "'bond3:u*'") ||
		strings.Contains(batch, "network.unifi_vlan99=") {
		t.Error("the VLANs are not on the bond alone")
	}
	for _, p := range []string{"lan9", "lan10"} {
		if s := strings.Join(section(batch, p), "\n"); strings.Contains(s, "isolate") || !strings.Contains(s, "enabled='1'") {
			t.Errorf("%s: %s", p, s)
		}
	}
	if strings.Index(batch, "set network.unifi_bond3=") > strings.Index(batch, "set network.unifi_switch=") {
		t.Error("the bridge is written before its bond")
	}
	// Without the feature: two ports, and a note.
	var why []string
	off, _ := render(t, udm(t, aggregate(3, 9, 10)...).Limit(Features{}, &why))
	if strings.Contains(off, "bond") || !strings.Contains(off, "'lan10:") || !slices.Contains(why, "port 9: link aggregation (set feature lag) not available on this switch") {
		t.Errorf("without the feature: %q", why)
	}
}

func TestAggregationNotPossible(t *testing.T) {
	l := first
	l.Solo = []string{"lan26", "lan22"}
	for _, c := range []struct {
		extra []string
		note  string
	}{
		{aggregate(1, 1, 2, 3, 4, 5, 6, 7, 8, 9), "aggregation 1 not made: 9 ports, and the switch chip bundles at most 8"},
		{aggregate(1, 21, 22), "aggregation 1 not made: not with an uplink while there is a backup uplink"},
		{[]string{"switch.port.5.opmode=aggregate", "switch.port.5.lag=x"}, `port 5: aggregation "x" not possible`},
	} {
		var notes []string
		if got := LAGs(lagged(t, c.extra...), l, &notes); len(got) != 0 || len(notes) != 1 || !strings.HasPrefix(notes[0], c.note) {
			t.Errorf("%v %q", got, notes)
		}
	}
	var many []string
	for i := range 9 {
		many = append(many, aggregate(i+1, 2*i+1, 2*i+2)...)
	}
	var notes []string
	if got := LAGs(lagged(t, many...), first, &notes); len(got) != MaxLAGs || len(notes) != 1 {
		t.Errorf("%d aggregations, notes %q", len(got), notes)
	}
}

// The uplink may be a member: the management VLAN is then on the bond.
func TestAggregatedUplinkCarriesManagement(t *testing.T) {
	show := Show{Sections: map[string]*ShowSection{"lan": {Name: "lan", Type: "interface", Options: map[string][]string{"device": {"switch.1"}}}}, Order: []string{"lan"}}
	sections, _, err := Render(lagged(t, aggregate(1, 23, 24)...), first)
	if err != nil {
		t.Fatal(err)
	}
	if p := ManagementProblem(sections, show, "lan24"); p != "" {
		t.Error(p)
	}
	sections, _, _ = Render(lagged(t, append(aggregate(1, 23, 24), "switch.vlan.1.port.23.mode=exclude", "switch.port.23.pvid=")...), first)
	if p := ManagementProblem(sections, show, "lan24"); !strings.Contains(p, "leaves the uplink port lan24 out") {
		t.Errorf("master without the management VLAN: %q", p)
	}
}

func TestAggregationGuards(t *testing.T) {
	cfg := lagged(t, append(aggregate(1, 9, 10), "switch.port.9.keepalive=enabled", "switch.port.9.stp.bpdu_guard=enabled",
		"switch.port.10.port-security=enabled", "switch.port.9.stp.edge=disabled", "switch.port.10.stp.edge=enabled")...)
	var notes []string
	n := 0
	for _, r := range GuardRules(cfg, first, nil, nil, &notes) {
		if strings.Join(r.Args, " ") == "protocol 0x8809 pref 48005 flower skip_sw dst_mac 01:80:c2:00:00:02 action trap" {
			if r.Hook != "ingress" || r.Dev != "lan9" && r.Dev != "lan10" {
				t.Errorf("%+v", r)
			}
			n++
		}
	}
	if n != 2 || !OwnPref(prefLACP) {
		t.Errorf("%d LACP traps", n)
	}
	if got := GuardedPorts(cfg, first, nil, &notes); slices.Contains(got, "lan9") {
		t.Errorf("BPDU guard on %v", got)
	}
	if got := SecuredPorts(cfg, first, nil, &notes); len(got) != 0 {
		t.Errorf("port security on %v", got)
	}
	if len(notes) != 3 {
		t.Errorf("notes %q", notes)
	}
	edges := EdgePorts(cfg, first, nil)
	if _, ok := edges["lan9"]; ok || edges["bond1"] != "disabled" || len(edges) != first.NumPorts()-1 {
		t.Errorf("edges %v", edges)
	}
}

const bondText = `Ethernet Channel Bonding Driver: v6.18.68

Bonding Mode: IEEE 802.3ad Dynamic link aggregation
Transmit Hash Policy: layer2+3 (2)
MII Status: up

802.3ad info
LACP active: on
System MAC address: 02:00:00:00:00:01
Active Aggregator Info:
	Aggregator ID: 1
	Number of ports: 2
	Partner Mac Address: 02:00:00:00:00:09

Slave Interface: lan9
MII Status: up
Speed: 2500 Mbps
Aggregator ID: 1

Slave Interface: lan10
MII Status: up
Aggregator ID: 2

Slave Interface: lan11
MII Status: down
Aggregator ID: 1

Slave Interface: lan12
MII Status: up
Aggregator ID: 1
`

func TestParseBond(t *testing.T) {
	b := ParseBond(bondText)
	if b.Partner != "02:00:00:00:00:09" || !maps.Equal(b.Active, map[string]bool{"lan9": true, "lan10": false, "lan12": true}) {
		t.Errorf("%+v", b)
	}
	alone := ParseBond(strings.Replace(bondText, "02:00:00:00:00:09", "00:00:00:00:00:00", 1))
	if alone.Partner != "" || len(alone.Active) != 0 {
		t.Errorf("no partner: %+v", alone)
	}
	if b := ParseBond(""); b.Partner != "" || len(b.Active) != 0 {
		t.Errorf("no file: %+v", b)
	}
}

func TestTakeOut(t *testing.T) {
	sh, err := ParseShow("network.switch=device\nnetwork.switch.name='switch'\nnetwork.switch.type='bridge'\nnetwork.switch.ports='lan1' 'lan2' 'lan22'\n" +
		"network.b=device\nnetwork.b.name='bond1'\nnetwork.b.type='bonding'\nnetwork.b.ports='lan2' 'lan3'\n" +
		"network.@bridge-vlan[0]=bridge-vlan\nnetwork.@bridge-vlan[0].device='switch'\nnetwork.@bridge-vlan[0].ports='lan1 lan2:u* bond1:t'\n" +
		"network.v2=bridge-vlan\nnetwork.v2.device='switch'\nnetwork.v2.ports='lan2:t'\n" +
		"network.v3=bridge-vlan\nnetwork.v3.device='switch'\nnetwork.v3.ports='lan22:t'\n")
	if err != nil {
		t.Fatal(err)
	}
	got, err := sh.TakeOut([]string{"lan2"})
	want := `delete network.switch.ports
add_list network.switch.ports='lan1'
add_list network.switch.ports='lan22'
delete network.b.ports
add_list network.b.ports='lan3'
delete network.@bridge-vlan[0].ports
add_list network.@bridge-vlan[0].ports='lan1'
add_list network.@bridge-vlan[0].ports='bond1:t'
delete network.v2.ports
`
	if err != nil || got != want {
		t.Fatalf("%v\n%s", err, got)
	}
	if m := sh.Masters(); len(m) != 5 || m["lan2"] != "bond1" || m["lan3"] != "bond1" || m["bond1"] != "switch" || m["lan22"] != "switch" {
		t.Fatalf("%v", m)
	}
}

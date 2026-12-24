package openwrt

import (
	"os"
	"slices"
	"strings"
	"testing"
)

func qosFixture(t *testing.T) string {
	t.Helper()
	b, err := os.ReadFile("../../../tests/fixtures/system_cfg_l3_relay_acl_qos.txt")
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// The preset a controller sent: twelve policies that only choose a queue. Neighbouring ports share a filter.
func TestQoSPreset(t *testing.T) {
	cfg := ParseCfg(qosFixture(t))
	filters, err := cfg.QoS["1"].compile()
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, f := range filters {
		got = append(got, strings.Join(f, " "))
	}
	want := []string{
		"protocol ip pref 48100 flower skip_sw ip_tos 0xe0/0xfc action skbedit priority 7",
		"protocol ipv6 pref 48101 flower skip_sw ip_tos 0xe0/0xfc action skbedit priority 7",
		"protocol ip pref 48102 flower skip_sw ip_tos 0xb8/0xfc action skbedit priority 6",
		"protocol ipv6 pref 48103 flower skip_sw ip_tos 0xb8/0xfc action skbedit priority 6",
		"protocol ip pref 48104 flower skip_sw ip_proto udp dst_port 5353 action skbedit priority 4",
		"protocol ip pref 48104 flower skip_sw ip_proto udp dst_port 8700/0xfffc action skbedit priority 4",
		"protocol ip pref 48104 flower skip_sw ip_proto udp dst_port 8704/0xfffc action skbedit priority 4",
		"protocol ip pref 48104 flower skip_sw ip_proto udp dst_port 8708 action skbedit priority 4",
	}
	for _, w := range want {
		if !slices.Contains(got, w) {
			t.Errorf("no %s", w)
		}
	}
	if len(got) != 12 {
		t.Errorf("%d filters:\n%s", len(got), strings.Join(got, "\n"))
	}
}

func profile(t *testing.T, policies ...string) Cfg {
	lines := []string{"switch.qos.status=true", "switch.qos.65.id=65", "switch.qos.65.mode=custom", "switch.port.3.qos=65"}
	for i, p := range policies {
		for _, kv := range strings.Fields(p) {
			lines = append(lines, "switch.qos.65.policy."+string(rune('1'+i))+"."+kv)
		}
	}
	return udm(t, lines...)
}

func TestQoSPolicies(t *testing.T) {
	for _, c := range []struct {
		policy string
		want   []string
	}{
		{"match.dscp=46 match.protocol=17 match.dstl4port=5004 mark.queue=6 mark.dscp=46", []string{ // the mark it has already
			"protocol ip pref 48100 flower skip_sw ip_proto udp ip_tos 0xb8/0xfc dst_port 5004 action skbedit priority 6",
			"protocol ipv6 pref 48101 flower skip_sw ip_proto udp ip_tos 0xb8/0xfc dst_port 5004 action skbedit priority 6"}},
		{"match.cos=5 mark.queue=5", []string{"protocol 802.1Q pref 48100 flower skip_sw vlan_prio 5 action skbedit priority 5"}},
		{"match.cos=5 match.protocol=6 match.srcl4port=1720 mark.queue=5", []string{
			"protocol 802.1Q pref 48100 flower skip_sw vlan_prio 5 vlan_ethtype ip ip_proto tcp src_port 1720 action skbedit priority 5",
			"protocol 802.1Q pref 48100 flower skip_sw vlan_prio 5 vlan_ethtype ipv6 ip_proto tcp src_port 1720 action skbedit priority 5"}},
		{"match.precedence=3 mark.queue=2", []string{"protocol ip pref 48100 flower skip_sw ip_tos 0x60/0xe0 action skbedit priority 2"}},
		{"mark.queue=1", []string{"protocol all pref 48100 flower skip_sw action skbedit priority 1"}},
	} {
		var notes []string
		got := on(QoSRules(profile(t, c.policy), first, &notes), "lan3")
		for i := range got {
			got[i] = strings.TrimPrefix(got[i], "ingress ")
		}
		if !slices.Equal(got, c.want) || len(notes) != 0 {
			t.Errorf("%s: %q notes %q", c.policy, got, notes)
		}
	}
}

// A profile that cannot be done whole is not done at all, and says so.
func TestQoSNotPossible(t *testing.T) {
	good := "match.dscp=46 mark.queue=6"
	for _, bad := range []string{"match.dscp=46 mark.queue=6 mark.dscp=0", "match.cos=5 mark.cos=4 mark.queue=5",
		"match.dstl4port=5004 mark.queue=5", "match.protocol=47 mark.queue=5", "match.dscp=46", "match.dscp=64 mark.queue=1",
		"match.dscp=1 mark.queue=8", "match.dscp=1 match.cos=1 mark.queue=1", "match.colour=1 mark.queue=1",
		"match.protocol=17 match.dstl4port=x mark.queue=1"} {
		var notes []string
		if got := QoSRules(profile(t, good, bad), first, &notes); len(got) != 0 || len(notes) != 1 ||
			!strings.HasPrefix(notes[0], "QOS PROFILE 65 (custom) IS NOT APPLIED: policy 2: ") {
			t.Errorf("%s: %d rules, notes %q", bad, len(got), notes)
		}
	}
	cfg := profile(t, good)
	cfg.Ports[3].Keys["stormctrl.status"], cfg.Ports[3].Keys["stormctrl.bcast"] = "enabled", "100"
	var notes []string
	if got := QoSRules(cfg, first, &notes); len(got) != 0 || len(notes) != 1 {
		t.Errorf("beside storm control: %q %q", got, notes)
	}
	cfg = profile(t, good)
	cfg.Ports[4].Keys["qos"] = "99"
	notes = nil
	if got := QoSRules(cfg, first, &notes); len(got) != 2 || len(notes) != 1 {
		t.Errorf("a profile that was not sent: %d rules, %q", len(got), notes)
	}
	notes = nil
	if cfg = cfg.Limit(Features{}, &notes); len(QoSRules(cfg, first, new([]string))) != 0 ||
		!slices.Contains(notes, "port 3: its QoS profile (set feature qos) not available on this switch") {
		t.Errorf("without the feature: %q", notes)
	}
}

// The chip's table is shared: a list of ACL rules that does not fit beside the rest is not applied in part.
func TestFitChip(t *testing.T) {
	cfg := ParseCfg(qosFixture(t))
	for idx := 1; idx <= first.NumPorts(); idx++ {
		if cfg.Ports[idx] == nil {
			cfg.Ports[idx] = &Port{Keys: map[string]string{}, VLANModes: map[int]string{}}
		}
		cfg.Ports[idx].Keys["qos"] = "1"
	}
	var notes []string
	qos := QoSRules(cfg, first, &notes)
	if len(qos) != 26*12 || len(notes) != 0 {
		t.Fatalf("the preset on every port: %d rules %q", len(qos), notes)
	}
	big := cfg.QoS["1"]
	for idx := 3; idx <= first.NumPorts(); idx++ {
		delete(cfg.Ports[idx].Keys, "qos")
	}
	few := QoSRules(cfg, first, &notes) // two blocks of the chip's table, one a port
	var blocked []string
	for i := range 20 {
		blocked = append(blocked, "02:00:00:00:01:"+string("0123456789abcdef"[i/16])+string("0123456789abcdef"[i%16]))
	}
	guards := GuardRules(cfg, first, []string{"lan26"}, blocked, &notes)
	acl := ACLRules(cfg, first, nil, Path{}, &notes)
	all := slices.Concat(guards, acl, few)
	if got := FitChip(slices.Concat(acl, few), &notes); len(acl) == 0 || len(got) != len(acl)+len(few) || len(notes) != 0 {
		t.Fatalf("they fit: %d of %d, notes %q", len(got), len(acl)+len(few), notes)
	}
	got := FitChip(all, &notes)
	if len(got) != len(guards)+len(few) || len(notes) != 1 || !strings.HasPrefix(notes[0], "NO ACL RULE IS APPLIED") {
		t.Errorf("%d of %d rules, notes %q", len(got), len(all), notes)
	}
	for _, r := range qos {
		if !r.IsQoS() || !OwnPref(r.Pref()) {
			t.Fatalf("%+v", r)
		}
	}
	// One policy more on every port than there is room for: no port gets half a profile.
	for idx := 1; idx <= first.NumPorts(); idx++ {
		cfg.Ports[idx].Keys["qos"] = "1"
	}
	cfg.QoS["1"] = QoSProfile{Mode: "big", Policies: append(slices.Clone(big.Policies),
		QoSPolicy{K: 13, Match: map[string]string{"dscp": "1"}, Mark: map[string]string{"queue": "1"}},
		QoSPolicy{K: 14, Match: map[string]string{"dscp": "2"}, Mark: map[string]string{"queue": "1"}})}
	notes = nil
	if got := QoSRules(cfg, first, &notes); got != nil || len(notes) != 1 || !strings.HasPrefix(notes[0], "NO QOS PROFILE IS APPLIED") {
		t.Errorf("%d rules, notes %q", len(got), notes)
	}
}

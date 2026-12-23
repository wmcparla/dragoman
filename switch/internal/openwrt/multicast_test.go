package openwrt

import (
	"slices"
	"testing"
)

// full is the UDM fixture with its IGMP keys: snooping on VLAN 1, no querier, unknown multicast to router ports.
func full(t *testing.T, extra ...string) Cfg {
	return cfgWith(t, "system_cfg_us24pro2_udm.txt", extra)
}

func hasAll(t *testing.T, lines []string, want ...string) {
	t.Helper()
	for _, w := range want {
		if !slices.Contains(lines, w) {
			t.Errorf("missing %q in %q", w, lines)
		}
	}
}

func hasNone(t *testing.T, lines []string, keys ...string) {
	t.Helper()
	for _, l := range lines {
		for _, k := range keys {
			if optionKey(l) == k {
				t.Errorf("unexpected %q", l)
			}
		}
	}
}

// optionKey is "igmp_snooping" for "set network.unifi_switch.igmp_snooping='1'".
func optionKey(line string) string {
	for i := len(line) - 1; i >= 0; i-- {
		if line[i] == '=' {
			line = line[:i]
			break
		}
	}
	for i := len(line) - 1; i >= 0; i-- {
		if line[i] == '.' {
			return line[i+1:]
		}
	}
	return ""
}

func TestIGMPSnoopingAsTheUDMSendsIt(t *testing.T) {
	batch, notes := render(t, full(t))
	hasAll(t, section(batch, "switch"),
		"set network.unifi_switch.igmp_snooping='1'", "set network.unifi_switch.multicast_vlan_snooping='1'",
		"set network.unifi_switch.multicast_querier='0'", "set network.unifi_switch.query_interval='12500'",
		"set network.unifi_switch.query_response_interval='1000'")
	hasAll(t, section(batch, "vlan1"), "set network.unifi_vlan1.mcast_snooping='1'", "set network.unifi_vlan1.mcast_querier='0'")
	hasAll(t, section(batch, "vlan30"), "set network.unifi_vlan30.mcast_snooping='0'", "set network.unifi_vlan30.mcast_querier='0'")
	want := []string{"unknown multicast to router ports only not translated: the bridge floods it in snooping VLANs"}
	if !slices.Equal(notes, want) {
		t.Errorf("notes %q", notes)
	}
}

func TestIGMPSnoopingOff(t *testing.T) {
	batch, notes := render(t, full(t, "switch.vlan.1.igmp_snooping=false"))
	sw := section(batch, "switch")
	hasAll(t, sw, "set network.unifi_switch.igmp_snooping='0'")
	hasNone(t, sw, "multicast_vlan_snooping", "query_interval")
	hasNone(t, section(batch, "vlan1"), "mcast_snooping", "mcast_querier")
	if len(notes) != 0 {
		t.Errorf("notes %q", notes)
	}
}

func TestIGMPWithoutTheClaimWritesNothing(t *testing.T) {
	batch, _ := render(t, udm(t)) // the fixture without its IGMP keys
	hasNone(t, section(batch, "switch"), "igmp_snooping", "multicast_vlan_snooping")
	hasNone(t, section(batch, "vlan1"), "mcast_snooping")
}

func TestIGMPQuerierAndTimers(t *testing.T) {
	batch, _ := render(t, full(t, "switch.vlan.1.igmp_querier_status=true", "switch.vlan.1.igmp_maxresponse=20",
		"switch.vlan.1.igmp_groupmembership=300"))
	hasAll(t, section(batch, "switch"), "set network.unifi_switch.query_interval='14000'",
		"set network.unifi_switch.query_response_interval='2000'")
	hasAll(t, section(batch, "vlan1"), "set network.unifi_vlan1.mcast_querier='1'")
}

func TestIGMPTimersThatCannotBe(t *testing.T) {
	batch, notes := render(t, full(t, "switch.vlan.1.igmp_maxresponse=30"))
	hasNone(t, section(batch, "switch"), "query_interval", "query_response_interval")
	if !slices.Contains(notes, "vlan 1: IGMP max response 30 s with membership 260 s not possible; the bridge's defaults kept") {
		t.Errorf("notes %q", notes)
	}
}

func TestIGMPTwoVLANsOneSetOfTimers(t *testing.T) {
	cfg := full(t, "switch.vlan.2.igmp_snooping=true", "switch.vlan.2.igmp_maxresponse=10",
		"switch.vlan.2.igmp_groupmembership=300")
	batch, notes := render(t, cfg)
	hasAll(t, section(batch, "switch"), "set network.unifi_switch.query_interval='12500'")
	vid := cfg.VLANs[1].ID
	hasAll(t, section(batch, "vlan"+vid), "set network.unifi_vlan"+vid+".mcast_snooping='1'")
	if !slices.Contains(notes, "vlan "+vid+": IGMP timers differ from vlan 1's; the bridge has one set, vlan 1's kept") {
		t.Errorf("notes %q", notes)
	}
}

// The multicast lab fixture: snooping on VLAN 30, this switch the querier at 192.0.2.30, fast leave, router ports.
func TestIGMPWhatIsNotTranslated(t *testing.T) {
	batch, notes := render(t, cfgWith(t, "system_cfg_multicast_lab.txt", nil))
	hasAll(t, section(batch, "vlan30"), "set network.unifi_vlan30.mcast_snooping='1'", "set network.unifi_vlan30.mcast_querier='1'")
	for _, want := range []string{"vlan 30: IGMP fast leave not translated",
		"vlan 30: querier address 192.0.2.30 not translated (the bridge queries from 0.0.0.0)"} {
		if !slices.Contains(notes, want) {
			t.Errorf("missing note %q in %q", want, notes)
		}
	}
}

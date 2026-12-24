package openwrt

import (
	"slices"
	"strings"
	"testing"
)

func guards(t *testing.T, blocked []string, extra ...string) ([]string, []string) {
	t.Helper()
	var notes, out []string
	for _, r := range GuardRules(udm(t, extra...), first, []string{"lan24"}, blocked, &notes) {
		out = append(out, r.Dev+" "+r.Hook+" "+strings.Join(r.Args, " "))
	}
	return out, notes
}

func TestDHCPSnooping(t *testing.T) {
	got, notes := guards(t, nil, "switch.dhcp_snoop.status=enabled")
	if len(got) != 25 || len(notes) != 0 ||
		got[0] != "lan1 ingress protocol ip pref 48003 flower skip_sw ip_proto udp src_port 67 action drop" {
		t.Fatalf("%q %q", got, notes)
	}
	for _, r := range got {
		if strings.HasPrefix(r, "lan24 ") {
			t.Fatal("a rule on the uplink")
		}
	}
	for _, off := range []string{"disabled", ""} {
		if got, _ := guards(t, nil, "switch.dhcp_snoop.status="+off); len(got) != 0 {
			t.Fatalf("%q: %q", off, got)
		}
	}
}

// The chip refuses a drop that could match a broadcast beside the broadcast limiter.
func TestDropsBesideStormControl(t *testing.T) {
	got, notes := guards(t, []string{"02:00:00:00:00:aa"}, "switch.dhcp_snoop.status=enabled",
		"switch.port.13.stormctrl.status=enabled", "switch.port.13.stormctrl.bcast=100")
	n := 0
	for _, r := range got {
		if strings.Contains(r, notGroup) != strings.HasPrefix(r, "lan13 ") {
			t.Errorf("%q", r)
		}
		if strings.HasPrefix(r, "lan13 ") {
			n++
		}
	}
	if n != 2 || len(notes) != 1 || !strings.HasPrefix(notes[0], "port 13:") {
		t.Fatalf("%d rules on lan13, notes %q", n, notes)
	}
}

func TestLoopPorts(t *testing.T) {
	got, notes := guards(t, nil, "switch.dhcp_snoop.status=disabled", "switch.port.5.keepalive=enabled",
		"switch.port.6.keepalive=enabled", "switch.port.6.status=disabled", "switch.port.24.keepalive=enabled")
	want := []string{"lan5 ingress protocol 0x9000 pref 48001 flower skip_sw dst_mac cf:00:00:00:00:00 action trap"}
	if !slices.Equal(got, want) || !slices.Equal(notes, []string{"port 24: loop protection not possible on an uplink"}) {
		t.Fatalf("%q %q", got, notes)
	}
}

func TestTooManyBlocked(t *testing.T) {
	got, notes := guards(t, make([]string, maxBlocked+1), "switch.dhcp_snoop.status=disabled")
	if len(got) != 25*maxBlocked || len(notes) != 1 {
		t.Fatalf("%d rules, notes %q", len(got), notes)
	}
}

func TestMEDPorts(t *testing.T) {
	cfg := ParseCfg(strings.Join([]string{
		"switch.vlan.1.id=1", "switch.vlan.1.mode=untagged", "switch.vlan.1.status=enabled",
		"switch.vlan.2.id=30", "switch.vlan.2.mode=tagged", "switch.vlan.2.status=enabled",
		"switch.port.5.lldpmed.opmode=enabled", "switch.vlan.2.port.5.voice=enabled",
		"switch.port.6.lldpmed.opmode=enabled",
		"switch.port.7.lldpmed.opmode=enabled", "switch.vlan.2.port.7.voice=enabled", "switch.vlan.2.port.7.mode=exclude",
		"switch.port.8.lldpmed.opmode=disabled", "switch.vlan.2.port.8.voice=enabled",
	}, "\n"))
	var notes []string
	got := MEDPorts(cfg, first, &notes)
	if len(got) != 3 || got["lan5"].VLAN != 30 || got["lan6"].VLAN != 0 || got["lan7"].VLAN != 0 {
		t.Fatalf("%v", got)
	}
	if !slices.Equal(notes, []string{"port 7: voice VLAN 30 is not tagged on the port; not advertised"}) {
		t.Errorf("%q", notes)
	}
}

// A backup uplink must take DHCP answers too: the server is behind it once the main one is gone.
func TestNoRulesOnABackupUplink(t *testing.T) {
	var notes []string
	rules := GuardRules(udm(t, "switch.dhcp_snoop.status=enabled"), first, []string{"lan25", "lan22"}, []string{"02:00:00:00:00:aa"}, &notes)
	for _, r := range rules {
		if r.Dev == "lan25" || r.Dev == "lan22" {
			t.Fatalf("%+v", r)
		}
	}
	if len(rules) != 2*24 {
		t.Fatalf("%d rules", len(rules))
	}
}

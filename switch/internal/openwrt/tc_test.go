package openwrt

import (
	"slices"
	"strings"
	"testing"
)

func rulesOf(t *testing.T, extra ...string) ([]string, []string) {
	t.Helper()
	var notes []string
	var out []string
	for _, r := range TCRules(udm(t, extra...), first, &notes) {
		out = append(out, r.Dev+" "+r.Hook+" "+strings.Join(r.Args, " "))
	}
	return out, notes
}

func TestMirror(t *testing.T) {
	got, notes := rulesOf(t, "switch.port.11.opmode=mirror", "switch.port.11.mirror_port=12")
	want := []string{
		"lan12 ingress pref 49001 matchall skip_sw action mirred egress mirror dev lan11",
		"lan12 egress pref 49002 matchall skip_sw action mirred egress mirror dev lan11",
	}
	if !slices.Equal(got, want) || len(notes) != 0 {
		t.Fatalf("got %q notes %q", got, notes)
	}
	// The destination carries no VLAN while it mirrors.
	batch, _ := render(t, udm(t, "switch.port.11.opmode=mirror", "switch.port.11.mirror_port=12"))
	if strings.Contains(batch, "'lan11:") {
		t.Error("the mirror destination is still in a VLAN")
	}
}

func TestMirrorNotPossible(t *testing.T) {
	for _, c := range []struct {
		extra []string
		note  string
	}{
		{[]string{"switch.port.11.opmode=mirror", "switch.port.11.mirror_port=11"}, `port 11: mirror of port "11" not possible`},
		{[]string{"switch.port.11.opmode=mirror", "switch.port.11.mirror_port=x"}, `port 11: mirror of port "x" not possible`},
		{[]string{"switch.port.11.opmode=mirror", "switch.port.11.mirror_port=12", "switch.port.13.opmode=mirror",
			"switch.port.13.mirror_port=14"}, "port 13: only 1 mirror session; not mirrored"},
	} {
		_, notes := rulesOf(t, c.extra...)
		if !slices.Contains(notes, c.note) {
			t.Errorf("%v: notes %q", c.extra, notes)
		}
	}
}

func TestStormControl(t *testing.T) {
	got, notes := rulesOf(t, "switch.port.13.stormctrl.status=enabled", "switch.port.13.stormctrl.type=rate",
		"switch.port.13.stormctrl.bcast=100", "switch.port.14.stormctrl.status=enabled",
		"switch.port.14.stormctrl.bcast=100000", "switch.port.14.stormctrl.mcast=50")
	want := []string{
		"lan13 ingress pref 49003 flower skip_sw dst_mac ff:ff:ff:ff:ff:ff action police pkts_rate 100 pkts_burst 100 conform-exceed drop",
		"lan14 ingress pref 49003 flower skip_sw dst_mac ff:ff:ff:ff:ff:ff action police pkts_rate 100000 pkts_burst 65535 conform-exceed drop",
	}
	if !slices.Equal(got, want) {
		t.Fatalf("got %q", got)
	}
	if !slices.Equal(notes, []string{"port 14: storm control of multicast (50) not translated: the chip limits broadcast only"}) {
		t.Errorf("notes %q", notes)
	}
}

func TestStormControlNotPossible(t *testing.T) {
	for _, c := range []struct {
		extra []string
		note  string
	}{
		{[]string{"switch.port.13.stormctrl.status=enabled", "switch.port.13.stormctrl.type=level", "switch.port.13.stormctrl.bcast=10"},
			"port 13: storm control type level not translated (packets per second only)"},
		{[]string{"switch.port.13.stormctrl.status=enabled", "switch.port.13.stormctrl.bcast=0"}, `port 13: broadcast storm rate "0" not possible`},
		{[]string{"switch.port.11.opmode=mirror", "switch.port.11.mirror_port=12", "switch.port.12.stormctrl.status=enabled",
			"switch.port.12.stormctrl.bcast=100"}, "port 12: broadcast storm control and mirroring on one port not possible; not limited"},
	} {
		got, notes := rulesOf(t, c.extra...)
		if !slices.Contains(notes, c.note) {
			t.Errorf("%v: notes %q", c.extra, notes)
		}
		for _, r := range got {
			if strings.Contains(r, "police") {
				t.Errorf("%v: police rule %q", c.extra, r)
			}
		}
	}
	if got, _ := rulesOf(t, "switch.port.13.stormctrl.status=disabled", "switch.port.13.stormctrl.bcast=100"); len(got) != 0 {
		t.Errorf("storm control off: %q", got)
	}
}

package openwrt

import (
	"slices"
	"strings"
	"testing"
)

func TestEgressRate(t *testing.T) {
	got, notes := rulesOf(t, "switch.port.7.egress_rate_limit_kbps=100000", "switch.port.8.egress_rate_limit_kbps=1000",
		"switch.port.9.egress_rate_limit_kbps=10")
	want := []string{
		"lan7 egress pref 49004 flower skip_sw action police rate 100000kbit burst 64k conform-exceed drop",
		"lan8 egress pref 49004 flower skip_sw action police rate 992kbit burst 64k conform-exceed drop",
	}
	if !slices.Equal(got, want) {
		t.Fatalf("got %q", got)
	}
	if !slices.Equal(notes, []string{`port 9: egress rate "10" kbit/s not possible (at least 16)`}) {
		t.Errorf("notes %q", notes)
	}
}

func TestPortNames(t *testing.T) {
	long := strings.Repeat("é", 200) // 400 bytes
	got := PortNames(udm(t, "switch.port.1.name=Desk\tPC", "switch.port.2.name="+long), first)
	if got["lan1"] != "DeskPC" || got["lan3"] != "Port 3" || len(got["lan2"]) != 254 || !strings.HasPrefix(long, got["lan2"]) {
		t.Fatalf("lan1 %q lan2 %d bytes", got["lan1"], len(got["lan2"]))
	}
}

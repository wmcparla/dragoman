package openwrt

import (
	"net/netip"
	"strings"
	"testing"
)

// Routing goes by the VLAN device of the bridge, so an aggregation under it changes nothing, and the uplink may be one.
func TestRoutingOverAnAggregatedUplink(t *testing.T) {
	cfg := cfgWith(t, "system_cfg_l3_dhcp_server.txt", aggregate(1, 23, 24))
	cfg.LAG = true
	sections, _, err := Render(cfg, first)
	if err != nil {
		t.Fatal(err)
	}
	lan := &ShowSection{Name: "lan", Type: "interface", Options: map[string][]string{"device": {"switch.1"}}}
	show := Show{Sections: map[string]*ShowSection{"lan": lan}, Order: []string{"lan"}}
	l3, notes := RenderL3(cfg, L3Env{Network: show, Management: []netip.Prefix{netip.MustParsePrefix("192.0.2.0/24")}})
	if len(l3.Network) == 0 || len(l3.Firewall) == 0 {
		t.Fatalf("nothing routed: %q", notes)
	}
	if p := ManagementProblem(append(sections, l3.Network...), show, "lan24"); p != "" {
		t.Error(p)
	}
	batch, err := batchOf(append(sections, l3.Network...))
	if err != nil || strings.Contains(batch, "'lan24:") || !strings.Contains(batch, "'bond1:t'") {
		t.Errorf("the routed VLAN is not on the bond: %v", err)
	}
}

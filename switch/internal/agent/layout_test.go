package agent

import (
	"fmt"
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

var allFeatures = openwrt.Features{Isolation: true, StormControl: true, EgressLimit: true, Mirroring: true, IGMPSnooping: true,
	Jumbo: true, BlockedClients: true, DHCPSnooping: true, LoopProtection: true, PortSecurity: true, EdgePorts: true, Dot1X: true}

func layout(copper, copperSpeed, cages, cageSpeed int) openwrt.Layout {
	l := openwrt.Layout{MaxMTU: 12258}
	for i := range copper + cages {
		p := openwrt.PortInfo{Netdev: fmt.Sprintf("lan%d", i+1), Kind: openwrt.Copper, Speed: copperSpeed}
		if i >= copper {
			p.Kind, p.Speed = openwrt.SFP, cageSpeed
		}
		l.Ports = append(l.Ports, p)
	}
	return l
}

// firstBoard is the RTL9302D switch the agent was written on.
func firstBoard() openwrt.Layout { return layout(24, 2500, 2, 10000) }

func TestMedia(t *testing.T) {
	for _, c := range []struct {
		kind  string
		speed int
		media string
		caps  int
	}{ // GE, 2P5GE and SFP+ with these caps are what real switches report (docs/protocol.md)
		{openwrt.Copper, 1000, "GE", 1048623}, {openwrt.Copper, 2500, "2P5GE", 1048687}, {openwrt.SFP, 10000, "SFP+", 1048928},
		{openwrt.SFP, 1000, "SFP", 1048608}, {openwrt.Copper, 100, "FE", 1048591}, {openwrt.Copper, 10000, "10GE", 1049071},
	} {
		if m, caps := mediaOf(openwrt.PortInfo{Kind: c.kind, Speed: c.speed}); m != c.media || caps != c.caps {
			t.Errorf("%s %d: %s %d, want %s %d", c.kind, c.speed, m, caps, c.media, c.caps)
		}
	}
}

func TestSwitchCapsFollowTheFeatures(t *testing.T) {
	none := switchCaps(openwrt.Features{})
	if none["feature_caps"] != 80 || none["max_mirror_sessions"] != 0 {
		t.Errorf("%v", none)
	}
	if all := switchCaps(allFeatures); all["feature_caps"] != 1573886 || all["max_mirror_sessions"] != 1 {
		t.Errorf("%v", all)
	}
	if f := switchCaps(openwrt.Features{Jumbo: true}); f["feature_caps"].(int)-none["feature_caps"].(int) != 524288 {
		t.Errorf("%v", f)
	}
}

// A client the controller blocks takes rules only on a switch whose driver has them.
func TestBlockedClientsNeedTheFeature(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(map[string]any{"_type": "setparam", "blocked_sta": "02:00:00:00:00:99"})
	r.cycle(t)
	if got := r.a.blocked(); len(got) != 1 {
		t.Fatalf("blocked %q", got)
	}
	r.a.features.BlockedClients = false
	if got := r.a.blocked(); got != nil {
		t.Fatalf("blocked %q without the feature", got)
	}
	r.logged(t, "1 blocked clients: not available on this switch")
}

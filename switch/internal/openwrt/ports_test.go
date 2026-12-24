package openwrt

import (
	"fmt"
	"slices"
	"strings"
	"testing"
)

// made is a switch of lan1 up: copper ports, then cages.
func made(copper, copperSpeed, cages, cageSpeed, maxMTU int) Layout {
	l := Layout{MaxMTU: maxMTU}
	for i := range copper + cages {
		p := PortInfo{Netdev: fmt.Sprintf("lan%d", i+1), Kind: Copper, Speed: copperSpeed}
		if i >= copper {
			p.Kind, p.Speed = SFP, cageSpeed
		}
		l.Ports = append(l.Ports, p)
	}
	return l
}

// first is the first switch the agent ran on: RTL9302D, 24 x 2.5G and two SFP+ cages.
var first = made(24, 2500, 2, 10000, 12258)

func TestSpeeds(t *testing.T) {
	eq(t, first.Speeds(1), []int{10, 100, 1000, 2500})
	eq(t, first.Speeds(25), []int{1000, 10000})
	eq(t, first.Speeds(27), []int(nil))
	eq(t, made(8, 1000, 2, 1000, 0).Speeds(8), []int{10, 100, 1000})
	eq(t, made(8, 1000, 2, 1000, 0).Speeds(9), []int{1000})
	eq(t, made(8, 10000, 0, 0, 0).Speeds(1), []int{10, 100, 1000, 2500, 5000, 10000})
}

// The same config on switches of other sizes: a section per port and no other, every port in the bridge, and the forced
// speeds each kind takes.
func TestOtherSizes(t *testing.T) {
	for _, c := range []struct {
		l     Layout
		ports int
	}{{made(8, 1000, 0, 0, 9970), 8}, {made(8, 1000, 2, 1000, 9970), 10}, {made(24, 1000, 4, 1000, 9970), 28},
		{made(48, 1000, 4, 1000, 12258), 52}} {
		batch, notes, err := RenderBatch(udm(t, "switch.port.1.speed=2500", "switch.port.1.autoneg=disabled"), c.l)
		if err != nil {
			t.Fatal(err)
		}
		n := strings.Count(batch, "=device\n") - 1 // less the bridge
		inBridge := strings.Count(batch, "add_list network.unifi_switch.ports=")
		if n != c.ports || inBridge != c.ports || strings.Contains(batch, fmt.Sprintf("lan%d", c.ports+1)) {
			t.Errorf("%d ports: %d sections, %d in the bridge", c.ports, n, inBridge)
		}
		if !slices.Contains(notes, "port 1: speed 2500 not possible on lan1; left on auto") {
			t.Errorf("%d ports: %q", c.ports, notes)
		}
	}
}

func TestLimitLeavesOutWhatTheSwitchDoesNotDo(t *testing.T) {
	cfg := full(t, "switch.port.1.isolation=enabled", "switch.port.5.opmode=mirror", "switch.port.5.mirror_port=8",
		"switch.port.6.stormctrl.status=enabled", "switch.port.6.stormctrl.bcast=100",
		"switch.port.7.egress_rate_limit_kbps=50000", "switch.jumboframes=enabled", "switch.mtu=9216",
		"switch.dhcp_snoop.status=enabled", "switch.port.8.keepalive=enabled")
	var notes []string
	limited := cfg.Limit(Features{}, &notes)
	batch, _, err := RenderBatch(limited, first)
	if err != nil {
		t.Fatal(err)
	}
	for _, word := range []string{"isolate", "mtu", "igmp", "mcast", "multicast"} {
		if strings.Contains(batch, word) {
			t.Errorf("the batch has %s", word)
		}
	}
	if !strings.Contains(batch, "ports='lan5:u*'") {
		t.Error("a port that was to mirror has no VLAN")
	}
	if rules := TCRules(limited, first, &notes); len(rules)+len(GuardRules(limited, first, []string{"lan24"}, nil, &notes)) != 0 {
		t.Errorf("rules %v", rules)
	}
	for _, want := range []string{"jumbo frames", "IGMP snooping", "port 1: port isolation", "port 5: mirroring",
		"port 6: storm control", "port 7: an egress rate limit", "DHCP snooping",
		"port 8: loop protection"} {
		if !slices.ContainsFunc(notes, func(n string) bool { return strings.Contains(n, want) }) {
			t.Errorf("no note on %s: %q", want, notes)
		}
	}
	// The config itself is untouched, and with every feature nothing is left out.
	all := Features{Isolation: true, StormControl: true, EgressLimit: true, Mirroring: true, IGMPSnooping: true, Jumbo: true,
		BlockedClients: true, DHCPSnooping: true, LoopProtection: true, PortSecurity: true}
	a, _, _ := RenderBatch(cfg, first)
	b, _, _ := RenderBatch(cfg.Limit(all, nil), first)
	if a != b || !strings.Contains(a, "isolate") {
		t.Error("Limit changed a config the switch can do")
	}
}

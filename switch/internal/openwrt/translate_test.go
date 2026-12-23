package openwrt

// Ported from tests/test_openwrt.py, case for case, so the Go and Python translators give the same batch for the
// same system_cfg. The fixtures are the Python tests' own. IGMP snooping, port isolation and MTU are the Go
// translators' alone (the Python OpenWrt backend has none of them), so these tests read the fixtures without those
// keys (goOnly); multicast_test.go, isolation_test.go and mtu_test.go cover them.

import (
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
)

const fixtures = "../../../tests/fixtures"

// goOnly is the key prefixes only the Go translators read.
var goOnly = []string{"switch.multicast.", "switch.vlan.1.igmp_", "switch.vlan.1.forward_unknown_multicast",
	"switch.jumboframes", "switch.mtu"}

// cfgWith is a fixture system_cfg with lines added, and the lines starting with any drop prefix removed; the later
// line of a key wins.
func cfgWith(t *testing.T, name string, extra []string, drop ...string) Cfg {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(fixtures, name))
	if err != nil {
		t.Fatal(err)
	}
	var keep []string
	for _, l := range strings.Split(string(b), "\n") {
		if !slices.ContainsFunc(drop, func(p string) bool { return strings.HasPrefix(l, p) }) {
			keep = append(keep, l)
		}
	}
	return ParseCfg(strings.Join(keep, "\n") + "\n" + strings.Join(extra, "\n") + "\n")
}

func udm(t *testing.T, extra ...string) Cfg {
	return cfgWith(t, "system_cfg_us24pro2_udm.txt", extra, goOnly...)
}

func agg(t *testing.T, extra ...string) Cfg {
	return cfgWith(t, "system_cfg_usaggpro_lab.txt", extra, goOnly...)
}

func render(t *testing.T, cfg Cfg) (string, []string) {
	t.Helper()
	batch, notes, err := RenderBatch(cfg, first)
	if err != nil {
		t.Fatal(err)
	}
	return batch, notes
}

// section is the lines of one section of a batch, set and add_list, without the delete.
func section(batch, name string) []string {
	var out []string
	for _, l := range strings.Split(strings.TrimSpace(batch), "\n") {
		_, rest, _ := strings.Cut(l, " ")
		if strings.HasPrefix(rest, "network.unifi_"+name+"=") || strings.HasPrefix(rest, "network.unifi_"+name+".") {
			if !strings.HasPrefix(l, "delete ") {
				out = append(out, l)
			}
		}
	}
	return out
}

// short is section without the "set network." / "add_list network." prefix.
func short(lines []string) []string {
	out := make([]string, len(lines))
	for i, l := range lines {
		_, out[i], _ = strings.Cut(l, ".")
	}
	return out
}

func portsOf(batch string, vid int) []string {
	re := regexp.MustCompile(`add_list network\.unifi_vlan` + itoa(vid) + `\.ports='([^']+)'`)
	var out []string
	for _, m := range re.FindAllStringSubmatch(batch, -1) {
		out = append(out, m[1])
	}
	return out
}

var itoa = strconv.Itoa

func eq(t *testing.T, got, want any) {
	t.Helper()
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got  %#v\nwant %#v", got, want)
	}
}

func TestPortMap(t *testing.T) {
	eq(t, first.Netdev(1), "lan1")
	eq(t, first.Netdev(24), "lan24")
	eq(t, first.Netdev(26), "lan26")
	eq(t, first.Netdev(27), "")
	eq(t, []string{first.Kind(24), first.Kind(25)}, []string{Copper, SFP})
	eq(t, len(first.Netdevs()), 26)
}

func TestSectionReplacesWhole(t *testing.T) {
	s := newSection("x", "device").set("a", 1).list("l", []string{"p", "q"})
	lines, err := s.Lines()
	if err != nil {
		t.Fatal(err)
	}
	eq(t, lines, []string{"delete network.unifi_x", "set network.unifi_x=device", "set network.unifi_x.a='1'",
		"add_list network.unifi_x.l='p'", "add_list network.unifi_x.l='q'"})
}

func TestQuoteRefusesAQuote(t *testing.T) {
	if _, err := Quote("a'b"); err == nil {
		t.Fatal("a quote was accepted")
	}
}

func TestStaleNamesOnlyTheAgentsOwnSections(t *testing.T) {
	batch, _ := render(t, udm(t))
	eq(t, Stale(batch, []string{"unifi_vlan20", "unifi_vlan999", "unifi_lan1", "wan", "lan"}),
		[]string{"delete network.unifi_vlan999"})
}

func TestDefaultPortIsUntaggedVLAN1WithTheRestTagged(t *testing.T) {
	native, ok, tagged, err := PortVLANs(udm(t), 1)
	if err != nil || !ok {
		t.Fatal(err, ok)
	}
	eq(t, native, 1)
	eq(t, tagged, []int{20, 25, 30, 40, 50, 70, 80})
}

func TestPVIDPortIsNativeOnThatVLAN(t *testing.T) {
	// Port 11 of the fixture: pvid 20, VLAN 1 and the rest tagged.
	native, _, tagged, _ := PortVLANs(udm(t), 11)
	eq(t, native, 20)
	eq(t, tagged, []int{1, 25, 30, 40, 50, 70, 80})
}

func TestBridgeVLANSyntax(t *testing.T) {
	batch, notes := render(t, udm(t))
	eq(t, notes, []string{})
	eq(t, section(batch, "vlan20")[:5], []string{
		"set network.unifi_vlan20=bridge-vlan", "set network.unifi_vlan20.device='switch'",
		"set network.unifi_vlan20.vlan='20'", "add_list network.unifi_vlan20.ports='lan1:t'",
		"add_list network.unifi_vlan20.ports='lan2:t'"})
	if !slices.Contains(portsOf(batch, 20), "lan11:u*") || !slices.Contains(portsOf(batch, 1), "lan11:t") ||
		!slices.Contains(portsOf(batch, 1), "lan1:u*") || slices.Contains(portsOf(batch, 1), "lan11:u*") {
		t.Fatal(batch)
	}
}

func TestEveryPortUntaggedInExactlyOneVLAN(t *testing.T) {
	batch, _ := render(t, udm(t))
	seen := map[string]bool{}
	n := 0
	for _, vid := range []int{1, 20, 25, 30, 40, 50, 70, 80} {
		for _, p := range portsOf(batch, vid) {
			if strings.HasSuffix(p, ":u*") {
				dev, _, _ := strings.Cut(p, ":")
				if seen[dev] {
					t.Fatalf("%s untagged twice", dev)
				}
				seen[dev] = true
				n++
			}
		}
	}
	eq(t, n, 26)
}

func TestBlockAllLeavesAPortInNoVLAN(t *testing.T) {
	var extra []string
	for i := 1; i <= 8; i++ {
		extra = append(extra, "switch.vlan."+itoa(i)+".port.3.mode=exclude")
	}
	batch, _ := render(t, udm(t, extra...))
	if strings.Contains(batch, "'lan3:") {
		t.Fatal(batch)
	}
}

func TestAllowAllIsEveryNetworkTagged(t *testing.T) {
	// Native VLAN 30, every other network tagged: what Allow All is on a port with a native network.
	batch, _ := render(t, udm(t, "switch.port.4.pvid=30", "switch.vlan.1.port.4.mode=tagged", "switch.vlan.4.port.4.mode=untagged"))
	if !slices.Contains(portsOf(batch, 30), "lan4:u*") {
		t.Fatal(batch)
	}
	for _, vid := range []int{1, 20, 25, 40, 50, 70, 80} {
		if !slices.Contains(portsOf(batch, vid), "lan4:t") {
			t.Fatalf("lan4 not tagged in %d", vid)
		}
	}
}

func lan(batch, dev string) []string {
	var out []string
	for _, l := range strings.Split(batch, "\n") {
		if strings.Contains(l, "'"+dev+":") {
			out = append(out, l)
		}
	}
	return out
}

func TestNativeOnlyPort(t *testing.T) {
	// Native VLAN 30, nothing tagged: the controller excludes VLAN 1 and the rest.
	extra := []string{"switch.port.4.pvid=30", "switch.vlan.1.port.4.mode=exclude", "switch.vlan.4.port.4.mode=untagged"}
	for _, i := range []int{2, 3, 5, 6, 7, 8} {
		extra = append(extra, "switch.vlan."+itoa(i)+".port.4.mode=exclude")
	}
	batch, _ := render(t, udm(t, extra...))
	eq(t, lan(batch, "lan4"), []string{"add_list network.unifi_vlan30.ports='lan4:u*'"})
}

func TestTaggedOnlyPortHasNoPVID(t *testing.T) {
	batch, _ := render(t, udm(t, "switch.vlan.1.port.5.mode=exclude"))
	for _, vid := range []int{1, 20, 25, 30, 40, 50, 70, 80} {
		if slices.Contains(portsOf(batch, vid), "lan5:u*") {
			t.Fatal(batch)
		}
	}
	if !slices.Contains(portsOf(batch, 20), "lan5:t") {
		t.Fatal(batch)
	}
}

func TestDisabledNetworkIsNotAVLAN(t *testing.T) {
	batch, _ := render(t, udm(t, "switch.vlan.8.status=disabled"))
	if strings.Contains(batch, "unifi_vlan80") {
		t.Fatal(batch)
	}
}

func TestVLANWithNoPortsIsStillWritten(t *testing.T) {
	extra := []string{"switch.vlan.9.id=90", "switch.vlan.9.mode=tagged", "switch.vlan.9.status=enabled"}
	for i := 1; i <= 26; i++ {
		extra = append(extra, "switch.vlan.9.port."+itoa(i)+".mode=exclude")
	}
	batch, _ := render(t, udm(t, extra...))
	eq(t, section(batch, "vlan90"), []string{"set network.unifi_vlan90=bridge-vlan",
		"set network.unifi_vlan90.device='switch'", "set network.unifi_vlan90.vlan='90'"})
}

func TestPVIDOnAnUnknownNetworkStillGetsItsVLAN(t *testing.T) {
	batch, _ := render(t, udm(t, "switch.port.6.pvid=99"))
	eq(t, portsOf(batch, 99), []string{"lan6:u*"})
	if slices.Contains(portsOf(batch, 1), "lan6:u*") {
		t.Fatal(batch)
	}
}

func TestVLANIDOutOfRangeIsNoted(t *testing.T) {
	_, notes := render(t, udm(t, "switch.vlan.9.id=4095", "switch.vlan.9.mode=tagged"))
	eq(t, notes, []string{"VLAN 4095: OpenWrt takes 1-4094; left out"})
}

func TestPortOutsideTheMapIsNoted(t *testing.T) {
	_, notes := render(t, udm(t, "switch.vlan.1.port.40.mode=exclude"))
	eq(t, notes, []string{"port 40: not in the port map; VLANs not translated"})
}

func TestSFPCagesFollowTheNetworksDefault(t *testing.T) {
	batch, _ := render(t, udm(t))
	if !slices.Contains(portsOf(batch, 1), "lan25:u*") || !slices.Contains(portsOf(batch, 20), "lan26:t") {
		t.Fatal(batch)
	}
}

func TestAVLANIDThatIsNotANumberRefusesTheConfig(t *testing.T) {
	if _, _, err := RenderBatch(udm(t, "switch.vlan.2.id=x"), first); err == nil {
		t.Fatal("a VLAN id x was rendered")
	}
}

func device(t *testing.T, port int, extra ...string) ([]string, []string) {
	t.Helper()
	batch, notes := render(t, udm(t, extra...))
	return short(section(batch, "lan"+itoa(port))), notes
}

func TestPortState(t *testing.T) {
	last3 := func(l []string) []string { return l[len(l)-3:] }
	cases := []struct {
		name  string
		port  int
		extra []string
		check func(t *testing.T, lines, notes []string)
	}{
		{"default port is enabled on auto", 9, nil, func(t *testing.T, lines, notes []string) {
			eq(t, lines, []string{"unifi_lan9=device", "unifi_lan9.name='lan9'", "unifi_lan9.enabled='1'", "unifi_lan9.autoneg='1'"})
			eq(t, notes, []string{})
		}},
		{"disabled port", 9, []string{"switch.port.9.status=disabled"}, func(t *testing.T, lines, _ []string) {
			if !slices.Contains(lines, "unifi_lan9.enabled='0'") {
				t.Fatal(lines)
			}
		}},
		{"other port stays enabled", 10, []string{"switch.port.9.status=disabled"}, func(t *testing.T, lines, _ []string) {
			if !slices.Contains(lines, "unifi_lan10.enabled='1'") {
				t.Fatal(lines)
			}
		}},
		{"forced 100 full", 9, []string{"switch.port.9.speed=100", "switch.port.9.autoneg=disabled", "switch.port.9.duplex=enabled"},
			func(t *testing.T, lines, _ []string) {
				eq(t, last3(lines), []string{"unifi_lan9.autoneg='0'", "unifi_lan9.speed='100'", "unifi_lan9.duplex='1'"})
			}},
		{"forced half duplex at 10", 9, []string{"switch.port.9.speed=10", "switch.port.9.autoneg=disabled", "switch.port.9.duplex=disabled"},
			func(t *testing.T, lines, _ []string) {
				eq(t, last3(lines), []string{"unifi_lan9.autoneg='0'", "unifi_lan9.speed='10'", "unifi_lan9.duplex='0'"})
			}},
		{"forced 2500 is an advertised speed", 9, []string{"switch.port.9.speed=2500", "switch.port.9.autoneg=disabled", "switch.port.9.duplex=enabled"},
			func(t *testing.T, lines, notes []string) {
				eq(t, last3(lines), []string{"unifi_lan9.autoneg='1'", "unifi_lan9.speed='2500'", "unifi_lan9.duplex='1'"})
				eq(t, notes, []string{})
			}},
		{"half duplex above 100 becomes full", 9, []string{"switch.port.9.speed=1000", "switch.port.9.autoneg=disabled", "switch.port.9.duplex=disabled"},
			func(t *testing.T, lines, notes []string) {
				if !slices.Contains(lines, "unifi_lan9.duplex='1'") {
					t.Fatal(lines)
				}
				eq(t, notes, []string{"port 9: half duplex at 1000 is not possible; full duplex"})
			}},
		{"speed the port cannot do stays on auto", 9, []string{"switch.port.9.speed=10000", "switch.port.9.autoneg=disabled"},
			func(t *testing.T, lines, notes []string) {
				eq(t, lines[len(lines)-1], "unifi_lan9.autoneg='1'")
				if slices.ContainsFunc(lines, func(l string) bool { return strings.Contains(l, ".speed=") }) {
					t.Fatal(lines)
				}
				eq(t, notes, []string{"port 9: speed 10000 not possible on lan9; left on auto"})
			}},
		{"sfp forced 10g", 25, []string{"switch.port.25.speed=10000", "switch.port.25.autoneg=disabled", "switch.port.25.duplex=enabled"},
			func(t *testing.T, lines, _ []string) {
				eq(t, last3(lines), []string{"unifi_lan25.autoneg='0'", "unifi_lan25.speed='10000'", "unifi_lan25.duplex='1'"})
			}},
		{"speed without autoneg off is ignored", 9, []string{"switch.port.9.speed=100", "switch.port.9.autoneg=enabled"},
			func(t *testing.T, lines, _ []string) {
				eq(t, lines[len(lines)-1], "unifi_lan9.autoneg='1'")
				if slices.ContainsFunc(lines, func(l string) bool { return strings.Contains(l, ".speed=") }) {
					t.Fatal(lines)
				}
			}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			lines, notes := device(t, c.port, c.extra...)
			c.check(t, lines, notes)
		})
	}
}

func TestPortNameIsNotTranslated(t *testing.T) {
	// Port 11 is named "Server" in the fixture; nothing of it reaches the batch.
	batch, _ := render(t, udm(t))
	if strings.Contains(batch, "Server") || strings.Contains(batch, "description") {
		t.Fatal(batch)
	}
}

func bridge(t *testing.T, cfg Cfg) ([]string, []string) {
	t.Helper()
	batch, notes := render(t, cfg)
	return short(section(batch, "switch")), notes
}

func TestSTP(t *testing.T) {
	ports := func() []string {
		var out []string
		for i := 1; i <= 26; i++ {
			out = append(out, "unifi_switch.ports='lan"+itoa(i)+"'")
		}
		return out
	}
	hasPrefix := func(lines []string, sub string) bool {
		return slices.ContainsFunc(lines, func(l string) bool { return strings.Contains(l, sub) })
	}
	t.Run("enabled with priority", func(t *testing.T) {
		lines, notes := bridge(t, udm(t))
		want := append([]string{"unifi_switch=device", "unifi_switch.name='switch'", "unifi_switch.type='bridge'",
			"unifi_switch.vlan_filtering='1'"}, ports()...)
		want = append(want, "unifi_switch.stp='1'", "unifi_switch.stp_proto='rstp'", "unifi_switch.priority='32768'")
		eq(t, lines, want)
		eq(t, notes, []string{})
	})
	t.Run("priority change", func(t *testing.T) {
		lines, _ := bridge(t, udm(t, "switch.stp.priority=4096"))
		if !slices.Contains(lines, "unifi_switch.priority='4096'") {
			t.Fatal(lines)
		}
	})
	t.Run("priority rstp cannot take", func(t *testing.T) {
		lines, notes := bridge(t, udm(t, "switch.stp.priority=5000"))
		if hasPrefix(lines, ".priority=") {
			t.Fatal(lines)
		}
		eq(t, notes, []string{"stp priority 5000 not possible on a bridge; left as is"})
	})
	t.Run("stp off", func(t *testing.T) {
		lines, _ := bridge(t, udm(t, "switch.stp.status=disabled"))
		eq(t, lines[len(lines)-1], "unifi_switch.stp='0'")
		if hasPrefix(lines, "priority") || hasPrefix(lines, "stp_proto") {
			t.Fatal(lines)
		}
	})
	t.Run("stp status absent is off", func(t *testing.T) {
		lines, _ := bridge(t, cfgWith(t, "system_cfg_us24pro2_udm.txt", nil, append(goOnly, "switch.stp.status")...))
		if !slices.Contains(lines, "unifi_switch.stp='0'") {
			t.Fatal(lines)
		}
	})
	t.Run("unknown version is noted", func(t *testing.T) {
		lines, notes := bridge(t, udm(t, "switch.stp.version=mstp"))
		if hasPrefix(lines, "stp_proto") {
			t.Fatal(lines)
		}
		eq(t, notes, []string{"stp version mstp not translated; left as the bridge's default"})
	})
}

func TestSTPPriorityHelper(t *testing.T) {
	var notes []string
	prio := func(raw string, set bool) (int, bool) {
		c := Cfg{STP: map[string]string{}}
		if set {
			c.STP["priority"] = raw
		}
		return STPPriority(c, &notes)
	}
	if n, ok := prio("61440", true); !ok || n != 61440 {
		t.Fatal(n, ok)
	}
	for _, raw := range []string{"61441", "x"} {
		if _, ok := prio(raw, true); ok {
			t.Fatal(raw)
		}
	}
	if _, ok := prio("", false); ok {
		t.Fatal("absent")
	}
	eq(t, len(notes), 2)
}

func TestSameInputSameText(t *testing.T) {
	a, _ := render(t, udm(t))
	b, _ := render(t, udm(t))
	eq(t, a, b)
}

func TestEverySectionIsDeletedBeforeItIsSet(t *testing.T) {
	batch, _ := render(t, udm(t))
	lines := strings.Split(batch, "\n")
	for _, name := range Owned(batch) {
		del := slices.Index(lines, "delete network."+name)
		set := slices.IndexFunc(lines, func(l string) bool { return strings.HasPrefix(l, "set network."+name+"=") })
		if del < 0 || del+1 != set {
			t.Fatalf("%s: delete at %d, set at %d", name, del, set)
		}
	}
}

func TestOwnedSections(t *testing.T) {
	batch, _ := render(t, udm(t))
	names := Owned(batch)
	eq(t, len(names), 26+1+8) // port devices, the bridge, eight networks
	if !slices.Contains(names, "unifi_switch") {
		t.Fatal(names)
	}
	for _, n := range names {
		if !strings.HasPrefix(n, "unifi_") {
			t.Fatal(n)
		}
	}
}

func TestARemovedNetworkIsStale(t *testing.T) {
	before, _ := render(t, udm(t))
	after, _ := render(t, udm(t, "switch.vlan.8.status=disabled"))
	eq(t, Stale(after, Owned(before)), []string{"delete network.unifi_vlan80"})
}

func TestBridgeComesAfterItsPortsAndBeforeItsVLANs(t *testing.T) {
	batch, _ := render(t, agg(t))
	var names []string
	for _, l := range strings.Split(batch, "\n") {
		if strings.HasPrefix(l, "set network.") && strings.Count(l, ".") == 1 {
			name, _, _ := strings.Cut(strings.TrimPrefix(l, "set network."), "=")
			names = append(names, name)
		}
	}
	if !(slices.Index(names, "unifi_lan26") < slices.Index(names, "unifi_switch") &&
		slices.Index(names, "unifi_switch") < slices.Index(names, "unifi_vlan1")) {
		t.Fatal(names)
	}
}

func TestBatchOnlyHasUCIBatchLines(t *testing.T) {
	batch, _ := render(t, udm(t, "switch.port.9.status=disabled"))
	re := regexp.MustCompile(`^(delete network\.unifi_\w+|set network\.unifi_\w+(\.\w+)?=('[^']*'|[\w-]+)` +
		`|add_list network\.unifi_\w+\.\w+='[^']*')$`)
	for _, l := range strings.Split(strings.TrimSuffix(batch, "\n"), "\n") {
		if !re.MatchString(l) {
			t.Fatal(l)
		}
	}
}

func TestA12PortAggFixture(t *testing.T) {
	// The aggregation switch's config has ports 1-12 and one extra network; ports 13-26 follow the defaults.
	batch, notes := render(t, agg(t))
	eq(t, notes, []string{})
	if !slices.Contains(portsOf(batch, 1), "lan1:u*") || !slices.Contains(portsOf(batch, 30), "lan1:t") ||
		!slices.Contains(portsOf(batch, 1), "lan26:u*") {
		t.Fatal(batch)
	}
}

// TestSameBatchAsPython compares the whole batch with the Python translators' output for the same fixture, kept in
// testdata/ (tests/test_openwrt.py checks the same files against agent/openwrt_network.py). To regenerate after a
// deliberate change to both: render each fixture with agent/openwrt_network.render and write the batch text.
func TestSameBatchAsPython(t *testing.T) {
	for _, name := range []string{"system_cfg_us24pro2_udm", "system_cfg_usaggpro_lab"} {
		t.Run(name, func(t *testing.T) {
			want, err := os.ReadFile(filepath.Join("testdata", name+".batch"))
			if err != nil {
				t.Fatal(err)
			}
			got, _ := render(t, cfgWith(t, name+".txt", nil, goOnly...))
			if got != string(want) {
				t.Fatalf("batch differs from testdata/%s.batch:\n%s", name, got)
			}
		})
	}
}

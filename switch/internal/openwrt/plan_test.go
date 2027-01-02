package openwrt

import (
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/ucisim"
)

func handmade(t *testing.T, extra ...string) Show {
	t.Helper()
	b, err := os.ReadFile("testdata/uci-show-handmade.txt")
	if err != nil {
		t.Fatal(err)
	}
	sh, err := ParseShow(string(b) + strings.Join(extra, "\n"))
	if err != nil {
		t.Fatal(err)
	}
	return sh
}

// runBatch runs a batch on a config with the model of uci, as the switch would, and reads the result back.
func runBatch(t *testing.T, sh Show, batch string) Show {
	t.Helper()
	n, err := ucisim.Parse(showText(sh))
	if err == nil {
		err = n.Batch(batch)
	}
	if err != nil {
		t.Fatal(err)
	}
	out, err := ParseShow(n.Show())
	if err != nil {
		t.Fatal(err)
	}
	return out
}

// showText prints a parsed config as uci show does.
func showText(sh Show) string {
	var b strings.Builder
	for _, name := range sh.Order {
		s := sh.Sections[name]
		b.WriteString("network." + name + "=" + s.Type + "\n")
		keys := make([]string, 0, len(s.Options))
		for k := range s.Options {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		for _, k := range keys {
			b.WriteString("network." + name + "." + k + "='" + strings.Join(s.Options[k], "' '") + "'\n")
		}
	}
	return b.String()
}

func planFor(t *testing.T, cfg Cfg, sh Show) Plan {
	t.Helper()
	sections, _, err := Render(cfg, first)
	if err != nil {
		t.Fatal(err)
	}
	plan, err := MakePlan(sections, first, nil, sh)
	if err != nil {
		t.Fatal(err)
	}
	return plan
}

func TestTakeoverDeletesTheHandMadeSectionsAndKeepsTheMAC(t *testing.T) {
	sh := handmade(t)
	plan := planFor(t, udm(t), sh)
	want := []string{"switch", "lan_vlan", "trusted_vlan"}
	for i := 1; i <= 26; i++ {
		want = append(want, "port_lan"+itoa(i))
	}
	eq(t, plan.TakenOver, want)
	lines := strings.Split(plan.Batch, "\n")
	for i, name := range want {
		eq(t, lines[i], "delete network."+name)
	}
	for _, l := range []string{"set network.unifi_switch.macaddr='02:00:00:00:00:01'",
		"set network.unifi_lan1.macaddr='02:00:00:00:00:01'", "set network.unifi_lan26.macaddr='02:00:00:00:00:01'"} {
		if !slices.Contains(lines, l) {
			t.Fatalf("%s missing", l)
		}
	}
	if slices.Contains(lines, "delete network.unifi_lan1") {
		t.Fatal("delete of a section that is not there yet")
	}
	if strings.Contains(plan.Batch, "network.lan.") || strings.Contains(plan.Batch, "network.lan=") {
		t.Fatal("the management interface was written")
	}

	after := runBatch(t, sh, plan.Batch)
	again := planFor(t, udm(t), after)
	if !again.Empty() {
		t.Fatalf("a second plan is not empty:\n%s", again.Batch)
	}
	eq(t, after.Sections["unifi_switch"].Get("macaddr"), "02:00:00:00:00:01")
	eq(t, after.Sections["lan"].Get("device"), "switch.1")
}

func TestOnlyChangedSectionsAreWritten(t *testing.T) {
	sh := runBatch(t, handmade(t), planFor(t, udm(t), handmade(t)).Batch)
	plan := planFor(t, udm(t, "switch.port.9.status=disabled"), sh)
	eq(t, plan.Changed, []string{"unifi_lan9"})
	eq(t, plan.Batch, "delete network.unifi_lan9\nset network.unifi_lan9=device\nset network.unifi_lan9.name='lan9'\n"+
		"set network.unifi_lan9.enabled='0'\nset network.unifi_lan9.autoneg='1'\n"+
		"set network.unifi_lan9.macaddr='02:00:00:00:00:01'\n")
}

func TestARemovedNetworkIsDeleted(t *testing.T) {
	sh := runBatch(t, handmade(t), planFor(t, udm(t), handmade(t)).Batch)
	plan := planFor(t, udm(t, "switch.vlan.8.status=disabled"), sh)
	eq(t, plan.Stale, []string{"unifi_vlan80"})
	if !strings.Contains(plan.Batch, "delete network.unifi_vlan80\n") {
		t.Fatal(plan.Batch)
	}
}

func TestAnEmptyVLANIsNotADifference(t *testing.T) {
	extra := []string{"switch.vlan.9.id=90", "switch.vlan.9.mode=tagged", "switch.vlan.9.status=enabled"}
	for i := 1; i <= 26; i++ {
		extra = append(extra, "switch.vlan.9.port."+itoa(i)+".mode=exclude")
	}
	sh := runBatch(t, handmade(t), planFor(t, udm(t, extra...), handmade(t)).Batch)
	if p := planFor(t, udm(t, extra...), sh); !p.Empty() {
		t.Fatal(p.Batch)
	}
}

func TestAClashingSectionOutsideTheTakeoverListIsRefused(t *testing.T) {
	for _, extra := range [][]string{
		{"network.mine=device", "network.mine.name='lan5'"},
		{"network.@device[0]=device", "network.@device[0].name='switch'"},
		{"network.guest_vlan=bridge-vlan", "network.guest_vlan.device='switch'", "network.guest_vlan.vlan='40'"},
	} {
		sections, _, _ := Render(udm(t), first)
		_, err := MakePlan(sections, first, nil, handmade(t, extra...))
		if err == nil || !strings.Contains(err.Error(), "not in its takeover list") {
			t.Fatalf("%v: %v", extra, err)
		}
	}
}

func TestASectionThatDoesNotClashIsLeftAlone(t *testing.T) {
	plan := planFor(t, udm(t), handmade(t, "network.wan=interface", "network.wan.device='lan20'"))
	if strings.Contains(plan.Batch, "network.wan") {
		t.Fatal(plan.Batch)
	}
}

func TestManagementCheck(t *testing.T) {
	sh := handmade(t)
	check := func(cfg Cfg, sh Show) string {
		sections, _, err := Render(cfg, first)
		if err != nil {
			t.Fatal(err)
		}
		return ManagementProblem(sections, sh, "lan24")
	}
	eq(t, check(udm(t), sh), "")
	eq(t, check(udm(t, "switch.vlan.1.port.24.mode=exclude"), sh),
		"the config leaves the uplink port lan24 out of VLAN 1, the management VLAN")
	eq(t, check(udm(t, "switch.vlan.1.port.24.mode=tagged"), sh), "") // tagged is still in it
	eq(t, check(udm(t, "switch.port.24.status=disabled"), sh), "the config disables the uplink port lan24")
	eq(t, check(udm(t, "switch.vlan.1.status=disabled"), sh),
		"the config has no VLAN 1, the management VLAN (network.lan on switch.1)")
	sh.Sections["lan"].Options["device"] = []string{"br-lan"}
	eq(t, check(udm(t), sh), `network.lan.device is "br-lan", not switch.<vlan id>; the management VLAN is unknown`)
	delete(sh.Sections, "lan")
	eq(t, check(udm(t), sh), "network.lan does not exist; the agent needs it to know the management VLAN")
}

func TestParseShow(t *testing.T) {
	sh, err := ParseShow("network.a=interface\nnetwork.a.x='it'\\''s'\nnetwork.a.l='p' 'q r'\nnetwork.a.o='lan1 lan2'\n")
	if err != nil {
		t.Fatal(err)
	}
	eq(t, sh.Sections["a"].Options["x"], []string{"it's"})
	eq(t, sh.Sections["a"].Options["l"], []string{"p", "q r"})
	eq(t, sh.Sections["a"].Options["o"], []string{"lan1 lan2"})
	for _, bad := range []string{"system.a=x\n", "network.a.x='y'\n", "network.a=b\nnetwork.a.x='y\n"} {
		if _, err := ParseShow(bad); err == nil {
			t.Fatalf("%q was read", bad)
		}
	}
}

func TestPVIDs(t *testing.T) {
	pvids := handmade(t).PVIDs()
	eq(t, pvids["lan1"], 30)
	eq(t, pvids["lan24"], 1)
	eq(t, pvids["lan26"], 30)
	// An option of ports without flags, as OpenWrt's default config writes it.
	sh, _ := ParseShow("network.v=bridge-vlan\nnetwork.v.device='switch'\nnetwork.v.vlan='1'\nnetwork.v.ports='lan1 lan2'\n")
	eq(t, sh.PVIDs(), map[string]int{"lan1": 1, "lan2": 1})
}

// netifd does not notice that the option is gone, so it is turned off, and stays so.
func TestAPortIsReleasedFrom8021X(t *testing.T) {
	sections, _, err := Render(udm(t), first)
	if err != nil {
		t.Fatal(err)
	}
	batch, err := batchOf(sections)
	if err != nil {
		t.Fatal(err)
	}
	show := func(extra string) Show {
		n, err := ucisim.Parse("")
		if err == nil {
			var set []string
			for _, l := range strings.Split(strings.TrimSpace(batch), "\n") {
				if !strings.HasPrefix(l, "delete ") {
					set = append(set, l)
				}
			}
			err = n.Batch(strings.Join(set, "\n") + "\n" + extra)
		}
		if err != nil {
			t.Fatal(err)
		}
		sh, err := ParseShow(n.Show())
		if err != nil {
			t.Fatal(err)
		}
		return sh
	}
	p, err := MakePlan(sections, first, nil, show("set network.unifi_lan7.auth='1'"))
	if err != nil || !strings.Contains(p.Batch, "set network.unifi_lan7.auth='0'") || len(p.Changed) != 1 {
		t.Fatalf("%v %q", err, p.Batch)
	}
	if p, _ = MakePlan(sections, first, nil, show("set network.unifi_lan7.auth='0'")); !p.Empty() {
		t.Errorf("written again: %q", p.Batch)
	}
	if p, _ = MakePlan(sections, first, nil, show("set network.unifi_lan7.name='lan7'")); !p.Empty() {
		t.Errorf("a port that never had it: %q", p.Batch)
	}
}

// nameless is handmade with VLAN 30 and the sections of lan3 and lan4 made without a name, as LuCI does.
func nameless(t *testing.T) Show {
	t.Helper()
	text := strings.NewReplacer("network.trusted_vlan", "network.@bridge-vlan[1]", "network.port_lan3", "network.@device[3]",
		"network.port_lan4", "network.@device[4]", "name='lan3'\n", "name='lan3'\nnetwork.@device[3].mtu='1400'\n").Replace(showText(handmade(t)))
	sh, err := ParseShow(text)
	if err != nil {
		t.Fatal(err)
	}
	return sh
}

func TestSectionsTheSettingsGiveAreTakenOver(t *testing.T) {
	sh := nameless(t)
	sections, _, err := Render(udm(t), first)
	if err != nil {
		t.Fatal(err)
	}
	_, err = MakePlan(sections, first, []string{"device lan3"}, sh)
	if err == nil || !strings.Contains(err.Error(), "network.@bridge-vlan[1] (vlan 30), network.@device[4] (device lan4)") ||
		!strings.Contains(err.Error(), "list takeover 'vlan 30', list takeover 'device lan4'") || strings.Contains(err.Error(), "lan3") {
		t.Fatalf("refusal: %v", err)
	}

	plan, err := MakePlan(sections, first, []string{"vlan 30", "device lan3", "device lan4"}, sh)
	if err != nil {
		t.Fatal(err)
	}
	if want := "delete network.@device[4]\ndelete network.@device[3]\ndelete network.@bridge-vlan[1]\ndelete network.switch\n"; !strings.HasPrefix(plan.Batch, want) {
		t.Fatalf("batch starts:\n%.300s", plan.Batch)
	}
	after := runBatch(t, sh, plan.Batch)
	for _, name := range after.Order {
		if s := after.Sections[name]; (s.Type == "device" || s.Type == "bridge-vlan") && !strings.HasPrefix(name, Prefix) {
			t.Errorf("%s (%s) is left", name, Claim(s))
		}
	}
	eq(t, after.Sections["unifi_lan3"].Get("macaddr"), "02:00:00:00:00:01")
	if again, err := MakePlan(sections, first, nil, after); err != nil || !again.Empty() {
		t.Fatalf("a second plan: %v\n%s", err, again.Batch)
	}
}

func TestAGivenVLANTheControllerDoesNotHaveIsNotDeleted(t *testing.T) {
	sections, _, err := Render(udm(t), first)
	if err != nil {
		t.Fatal(err)
	}
	sh := handmade(t, "network.@bridge-vlan[2]=bridge-vlan", "network.@bridge-vlan[2].device='switch'", "network.@bridge-vlan[2].vlan='999'")
	if _, err := MakePlan(sections, first, []string{"vlan 999"}, sh); err == nil || !strings.Contains(err.Error(), "VLAN 999") {
		t.Fatalf("not refused: %v", err)
	}
}

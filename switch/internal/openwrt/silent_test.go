package openwrt

import (
	"strconv"
	"strings"
	"testing"
)

func keepPlan(t *testing.T, cfg Cfg, sh Show) Plan {
	t.Helper()
	sections, _, err := Render(cfg, first)
	if err != nil {
		t.Fatal(err)
	}
	plan, err := MakePlan(KeepPorts(sections, cfg.Silent(first.NumPorts()), first, sh), first, nil, sh)
	if err != nil {
		t.Fatal(err)
	}
	return plan
}

const three = "switch.vlan.1.id=1\nswitch.vlan.1.mode=untagged\nswitch.vlan.2.id=20\nswitch.vlan.2.mode=tagged\n"

func cfg24(lines string) Cfg {
	var b strings.Builder
	b.WriteString(three)
	for i := 1; i <= 24; i++ {
		b.WriteString("switch.port." + strconv.Itoa(i) + ".opmode=switch\n")
	}
	return ParseCfg(b.String() + lines)
}

func inVLANs(sh Show, dev string) string {
	var out []string
	for _, name := range sh.Order {
		s := sh.Sections[name]
		for _, w := range s.Options["ports"] {
			if d, flags, ok := strings.Cut(w, ":"); s.Type == "bridge-vlan" && ok && d == dev {
				out = append(out, s.Get("vlan")+flags)
			}
		}
	}
	return strings.Join(out, " ")
}

// A switch with 26 ports that poses as a model with 24: ports 25 and 26 keep the VLANs of the hand-made config the agent takes over.
func TestPortsTheModelDoesNotHaveStay(t *testing.T) {
	cfg := cfg24("")
	eq(t, cfg.Silent(26), []int{25, 26})
	sh := handmade(t)
	now := runBatch(t, sh, keepPlan(t, cfg, sh).Batch)
	eq(t, inVLANs(now, "lan1"), "1u* 20t")
	eq(t, inVLANs(now, "lan25"), "30u*") // VLAN 30 is not UniFi's, but the port is in it
	eq(t, now.DeviceOption("lan25", "macaddr"), sh.DeviceOption("lan25", "macaddr"))
	eq(t, now.DeviceOption("lan25", "autoneg"), "")
	if again := keepPlan(t, cfg, now); !again.Empty() {
		t.Fatalf("the second plan is not empty:\n%s", again.Batch)
	}
	now = runBatch(t, now, keepPlan(t, cfg24("switch.port.1.status=disabled\nswitch.vlan.2.port.1.mode=exclude"), now).Batch)
	eq(t, inVLANs(now, "lan1"), "1u*") // the others go on as before
	eq(t, inVLANs(now, "lan25"), "30u*")
}

// On a bridge without VLANs they get the default one and nothing tagged.
func TestPortsTheModelDoesNotHaveOnABridgeWithoutVLANs(t *testing.T) {
	sh, err := ParseShow("network.lan=interface\nnetwork.lan.device='switch.1'\n")
	if err != nil {
		t.Fatal(err)
	}
	now := runBatch(t, sh, keepPlan(t, cfg24(""), sh).Batch)
	eq(t, inVLANs(now, "lan26"), "1u*")
	eq(t, inVLANs(now, "lan2"), "1u* 20t")
}

func TestAConfigThatNamesNoPortHasNoSilentOnes(t *testing.T) {
	if s := ParseCfg(three).Silent(26); s != nil {
		t.Fatal(s)
	}
}

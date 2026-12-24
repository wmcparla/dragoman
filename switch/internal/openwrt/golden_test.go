package openwrt

import (
	"os"
	"strings"
	"testing"
)

// Every feature of the on-switch translators on the 24 x 2.5G, 2 x SFP+ RTL9302D switch: the network batch, the tc rules
// and the notes, as they were made before (the file was written by the code of 6ba5ba9, from before the layout was read from the switch).
func TestTheFirstBoardGetsWhatItAlwaysDid(t *testing.T) {
	cfg := full(t, "switch.port.1.isolation=enabled", "switch.port.2.speed=2500", "switch.port.2.autoneg=disabled",
		"switch.port.3.speed=5000", "switch.port.3.autoneg=disabled", "switch.port.25.speed=10000",
		"switch.port.25.autoneg=disabled", "switch.port.26.speed=2500", "switch.port.26.autoneg=disabled",
		"switch.port.5.opmode=mirror", "switch.port.5.mirror_port=24", "switch.port.6.stormctrl.status=enabled",
		"switch.port.6.stormctrl.bcast=100", "switch.port.6.stormctrl.mcast=100", "switch.port.7.egress_rate_limit_kbps=50000",
		"switch.port.27.pvid=20", "switch.jumboframes=enabled", "switch.mtu=20000", "switch.port.26.name=Up",
		"switch.dhcp_snoop.status=enabled", "switch.port.8.keepalive=enabled", "switch.port.24.keepalive=enabled")
	batch, notes := render(t, cfg)
	var out strings.Builder
	out.WriteString(batch)
	rules := append(TCRules(cfg, first, &notes), GuardRules(cfg, first, []string{"lan24"}, []string{"02:00:00:00:00:99"}, &notes)...)
	for _, r := range rules {
		out.WriteString("tc " + r.Dev + " " + r.Hook + " " + strings.Join(r.Args, " ") + "\n")
	}
	for _, n := range notes {
		out.WriteString("note " + n + "\n")
	}
	const path = "testdata/rtl9302d-full.txt"
	if os.Getenv("UPDATE_GOLDEN") != "" {
		if err := os.WriteFile(path, []byte(out.String()), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if out.String() != string(want) {
		t.Fatalf("differs from %s:\n%s", path, out.String())
	}
}

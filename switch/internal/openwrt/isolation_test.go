package openwrt

import (
	"slices"
	"testing"
)

func TestPortIsolation(t *testing.T) {
	batch, _ := render(t, udm(t, "switch.port.3.isolation=enabled", "switch.port.4.isolation=disabled"))
	if l := section(batch, "lan3"); !slices.Contains(l, "set network.unifi_lan3.isolate='1'") {
		t.Errorf("lan3 %q", l)
	}
	if l := section(batch, "lan4"); !slices.Contains(l, "set network.unifi_lan4.isolate='0'") {
		t.Errorf("lan4 %q", l)
	}
	for _, l := range section(batch, "lan5") {
		if l == "set network.unifi_lan5.isolate='0'" || l == "set network.unifi_lan5.isolate='1'" {
			t.Errorf("lan5 without the key: %q", l)
		}
	}
}

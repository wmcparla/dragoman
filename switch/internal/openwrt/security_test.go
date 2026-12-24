package openwrt

import (
	"slices"
	"strings"
	"testing"
)

func TestSecuredPorts(t *testing.T) {
	cfg := ParseCfg(strings.Join([]string{
		"switch.vlan.1.id=1", "switch.vlan.1.mode=untagged", "switch.vlan.1.status=enabled",
		"switch.vlan.2.id=30", "switch.vlan.2.mode=tagged", "switch.vlan.2.status=enabled",
		"switch.port.1.port-security=enabled", "switch.port.1.port-security.mac.1=AA:BB:CC:00:00:01",
		"switch.port.1.port-security.mac.2=01:00:5e:00:00:01", "switch.port.1.port-security.mac.3=x",
		"switch.port.2.port-security=enabled", "switch.port.2.port-security.mac.1=aa:bb:cc:00:00:01",
		"switch.port.3.port-security=enabled", "switch.port.3.status=disabled", // UniFi's "port disabled"
		"switch.port.4.port-security=disabled",
		"switch.port.24.port-security=enabled", "switch.port.24.port-security.mac.1=aa:bb:cc:00:00:02",
	}, "\n"))
	var notes []string
	got := SecuredPorts(cfg, first, []string{"lan24"}, &notes)
	if len(got) != 2 || !slices.Equal(got["lan1"].MACs, []string{"aa:bb:cc:00:00:01"}) || !slices.Equal(got["lan1"].VLANs, []int{1, 30}) {
		t.Fatalf("%+v", got)
	}
	if a, ok := got["lan2"]; !ok || len(a.MACs) != 0 {
		t.Fatalf("port 2 should be secured with nobody: %+v", got)
	}
	if len(notes) != 4 {
		t.Errorf("%q", notes)
	}
}

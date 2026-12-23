package openwrt

import (
	"slices"
	"testing"
)

func mtuOf(t *testing.T, batch, dev string) string {
	t.Helper()
	for _, l := range section(batch, dev) {
		if k := optionKey(l); k == "mtu" {
			return l
		}
	}
	return ""
}

func TestMTU(t *testing.T) {
	jumbo := []string{"switch.jumboframes=enabled", "switch.mtu=9216"}
	for _, c := range []struct {
		name  string
		extra []string
		want  string // lan1's mtu line, "" for none
		note  string
	}{
		{"jumbo frames on", jumbo, "set network.unifi_lan1.mtu='9216'", ""},
		{"jumbo frames off", []string{"switch.jumboframes=disabled", "switch.mtu=9216"}, "set network.unifi_lan1.mtu='1500'", ""},
		{"no keys", nil, "", ""},
		{"on without switch.mtu", []string{"switch.jumboframes=enabled"}, "set network.unifi_lan1.mtu='9216'", ""},
		{"above the switch's limit", []string{"switch.jumboframes=enabled", "switch.mtu=16000"},
			"set network.unifi_lan1.mtu='12258'", "mtu 16000 above the switch's 12258; 12258 used"},
		{"not a number", []string{"switch.jumboframes=enabled", "switch.mtu=big"},
			"set network.unifi_lan1.mtu='9216'", "mtu big not possible; 9216 used"},
	} {
		t.Run(c.name, func(t *testing.T) {
			batch, notes := render(t, udm(t, c.extra...))
			if got := mtuOf(t, batch, "lan1"); got != c.want {
				t.Fatalf("lan1 %q, want %q", got, c.want)
			}
			if c.want != "" && mtuOf(t, batch, "lan26") == "" {
				t.Error("lan26 has no mtu")
			}
			if (c.note == "") != (len(notes) == 0) || (c.note != "" && !slices.Contains(notes, c.note)) {
				t.Errorf("notes %q, want %q", notes, c.note)
			}
		})
	}
}

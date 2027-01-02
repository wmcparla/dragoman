package identity

import "testing"

func TestOfTheModel(t *testing.T) {
	cfg := "switch.vlan.2.mode=tagged\nswitch.port.26.name=a\nswitch.port.27.name=b\nswitch.vlan.2.port.27.mode=exclude\nswitch.stp.status=enabled"
	want := "switch.vlan.2.mode=tagged\nswitch.port.26.name=a\nswitch.stp.status=enabled"
	for _, c := range []struct {
		model string
		sysID int
		want  string
	}{{"US24PRO2", 0, want}, {"made up", 60215, want}, {"US24PRO2", 60263, cfg}, {"US48PRO", 0, cfg}, {"made up", 0, cfg}} {
		if got := OfTheModel(cfg, c.model, c.sysID); got != c.want {
			t.Errorf("%s %d: %q", c.model, c.sysID, got)
		}
	}
}

func TestKnown(t *testing.T) {
	for _, c := range []struct {
		model string
		sysID int
		want  bool
	}{{"US8P150", 0, true}, {"USPXG8P", 0, true}, {"USMINI", 0, true}, {"US 8 PoE 150W", 0, false}, {"US 8 PoE 150W", 60176, true},
		{"US8P150", 1, true}, {"US-8-150W", 1, false}, {"60176", 0, false}, {"", 0, false}} {
		if got := Known(c.model, c.sysID); got != c.want {
			t.Errorf("%q %d: %v", c.model, c.sysID, got)
		}
	}
}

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

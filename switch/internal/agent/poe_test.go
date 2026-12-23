package agent

import (
	"errors"
	"maps"
	"slices"
	"strings"
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/poe"
)

// fakePoE is a switch with PoE on lan1 to lan3.
type fakePoE struct {
	st      poe.Status
	calls   []string
	stuck   map[string]bool // ports that answer and do nothing, as realtek-poe's do when its settings switch them off
	network bool
	fail    bool
}

func (f *fakePoE) Name() string    { return "fake" }
func (f *fakePoE) InNetwork() bool { return f.network }
func (f *fakePoE) Read() (poe.Status, error) {
	if f.fail {
		return poe.Status{}, errors.New("Command failed: Not found")
	}
	return poe.Status{Budget: f.st.Budget, Ports: maps.Clone(f.st.Ports)}, nil
}
func (f *fakePoE) Set(dev string, on bool) error {
	f.calls = append(f.calls, dev+" "+onOff(on))
	if !f.stuck[dev] {
		p := f.st.Ports[dev]
		p.On = on
		p.Delivering = p.Delivering && on
		f.st.Ports[dev] = p
	}
	return nil
}

func poeRig(t *testing.T, apply bool) (*rig, *fakePoE) {
	r := newRig(t, apply, true)
	f := &fakePoE{stuck: map[string]bool{}, st: poe.Status{Budget: 65, Ports: map[string]poe.Port{
		"lan1": {On: true, Known: true, Delivering: true, Class: 4, Watts: 12.3, Caps: 3},
		"lan2": {On: true, Known: true, Class: -1, Caps: 3},
		"lan3": {Known: true, Class: -1, Caps: 1},
	}}}
	r.a.PoE = f
	return r, f
}

// applied pushes a config and lets the agent apply and confirm it.
func applied(t *testing.T, r *rig, version string, extra ...string) {
	t.Helper()
	r.ctl.queue(push(version, fixture(t, "system_cfg_us24pro2_udm.txt", extra...)))
	r.cycle(t)
	r.cycle(t)
	r.now = r.now.Add(settle)
	r.cycle(t)
	r.cycle(t)
	if r.ctl.last()["cfgversion"] != version {
		t.Fatalf("%s not applied:\n%s", version, r.logs)
	}
}

func TestPoEIsReported(t *testing.T) {
	r, f := poeRig(t, false)
	r.cycle(t)
	m := payload(t, r)
	if m["total_max_power"] != 65.0 || m["poe_power_used"] != "12.30" {
		t.Errorf("totals %v %v", m["total_max_power"], m["poe_power_used"])
	}
	ports := m["port_table"].([]any)
	for i, want := range []map[string]any{
		{"port_poe": true, "poe_caps": 3.0, "poe_mode": "auto", "poe_enable": true, "poe_good": true, "poe_class": "Class 4", "poe_power": "12.30"},
		{"port_poe": true, "poe_caps": 3.0, "poe_mode": "auto", "poe_enable": false, "poe_good": false, "poe_class": "Unknown", "poe_power": "0.00"},
		{"port_poe": true, "poe_caps": 1.0, "poe_mode": "off", "poe_enable": false, "poe_class": "Unknown"},
		{"port_poe": false, "poe_caps": 0.0, "poe_mode": nil},
	} {
		for k, v := range want {
			if got := ports[i].(map[string]any)[k]; got != v {
				t.Errorf("port %d %s = %v, want %v", i+1, k, got, v)
			}
		}
	}
	r.a.cfg.PoEBudget = 130
	if m := payload(t, r); m["total_max_power"] != 130.0 {
		t.Errorf("budget %v with the setting", m["total_max_power"])
	}
	f.fail = true
	r.cycle(t)
	r.cycle(t)
	if n := strings.Count(r.logs.String(), "PoE not read"); n != 1 {
		t.Errorf("logged %d times", n)
	}
}

func TestPoEFollowsTheAppliedConfig(t *testing.T) {
	r, f := poeRig(t, true)
	applied(t, r, "p1", "switch.port.1.poe=shutdown", "switch.port.2.poe=auto", "switch.port.3.poe=auto", "switch.port.4.poe=auto")
	if !slices.Equal(f.calls, []string{"lan1 off", "lan3 on"}) {
		t.Fatalf("calls %q", f.calls)
	}
	if strings.Contains(r.host.committed, ".pse=") {
		t.Error("the daemon's ports are in the network config")
	}
	r.cycle(t)
	if len(f.calls) != 2 {
		t.Errorf("asked again: %q", f.calls)
	}
	// Somebody switches it back: the agent puts it right.
	_ = f.Set("lan1", true)
	r.cycle(t)
	if f.st.Ports["lan1"].On {
		t.Error("lan1 stayed on")
	}
}

func TestAPortTheDaemonWillNotSwitch(t *testing.T) {
	r, f := poeRig(t, true)
	f.stuck["lan3"] = true
	applied(t, r, "p1", "switch.port.3.poe=auto")
	for range 6 {
		r.cycle(t)
	}
	if n := strings.Count(r.logs.String(), "does not switch on"); n != 1 {
		t.Errorf("said %d times:\n%s", n, r.logs)
	}
}

func TestAKernelDriversPoEIsNetworkConfig(t *testing.T) {
	r, f := poeRig(t, true)
	f.network = true
	r.a.layout = firstBoard()
	for i := range 3 {
		r.a.layout.Ports[i].PSE = true
	}
	applied(t, r, "p1", "switch.port.1.poe=shutdown", "switch.port.2.poe=auto", "switch.port.3.poe=passive24v", "switch.port.5.poe=auto")
	for _, want := range []string{"network.unifi_lan1.pse='0'\n", "network.unifi_lan2.pse='1'\n"} {
		if !strings.Contains(r.host.committed, want) {
			t.Errorf("no %q", want)
		}
	}
	if strings.Count(r.host.committed, ".pse=") != 2 {
		t.Error("pse on a port that has none, or for a mode it cannot do")
	}
	r.logged(t, "port 3: PoE mode passive24v not possible")
}

func TestPowerCycle(t *testing.T) {
	r, f := poeRig(t, true)
	applied(t, r, "p1", "switch.port.1.poe=auto", "switch.port.2.poe=auto", "switch.port.3.poe=shutdown")
	f.calls = nil
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "power-cycle", "port": 1})
	if wait := r.cycle(t); wait != poeOffTime {
		t.Errorf("wait %v", wait)
	}
	r.now = r.now.Add(poeOffTime / 2)
	r.cycle(t) // too soon, and the config asking for power does not end it
	if !slices.Equal(f.calls, []string{"lan1 off"}) {
		t.Fatalf("calls %q", f.calls)
	}
	r.now = r.now.Add(poeOffTime)
	r.cycle(t)
	if !slices.Equal(f.calls, []string{"lan1 off", "lan1 on"}) {
		t.Fatalf("calls %q", f.calls)
	}
	// Ports without PoE, or with it off, are left alone.
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "power-cycle", "port": 3}, map[string]any{"_type": "cmd", "cmd": "power-cycle", "port": 9})
	r.cycle(t)
	r.cycle(t)
	// An agent stopped in the middle gives the power back.
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "power-cycle", "port": 2})
	r.cycle(t)
	r.a.endPowerCycles(true)
	if !slices.Equal(f.calls[2:], []string{"lan2 off", "lan2 on"}) {
		t.Errorf("calls %q", f.calls)
	}
}

func TestADryRunSwitchesNoPoE(t *testing.T) {
	r, f := poeRig(t, false)
	r.ctl.queue(push("p1", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.port.1.poe=shutdown")),
		map[string]any{"_type": "cmd", "cmd": "power-cycle", "port": 1})
	for range 4 {
		r.cycle(t)
	}
	if len(f.calls) != 0 {
		t.Errorf("calls %q", f.calls)
	}
}

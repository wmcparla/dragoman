package agent

import (
	"fmt"
	"maps"
	"slices"
	"strings"
	"testing"
	"time"
)

func (h *fakeHost) SetLocked(dev string, on bool) error {
	h.security = append(h.security, fmt.Sprintf("lock %s %v", dev, on))
	if h.locks == nil {
		h.locks = map[string]bool{}
	}
	h.locks[dev] = on
	if !on {
		delete(h.locks, dev)
	}
	return nil
}

func (h *fakeHost) Locked() (map[string]bool, error) { return maps.Clone(h.locks), nil }

func (h *fakeHost) AddStatic(dev, mac string, vlan int) error {
	h.security = append(h.security, "add "+dev)
	if h.refuseStatic {
		return fmt.Errorf("invalid argument")
	}
	if h.statics == nil {
		h.statics = map[string]bool{}
	}
	h.statics[fmt.Sprintf("%s|%s|%d", dev, mac, vlan)] = true
	return nil
}

func (h *fakeHost) DelStatic(dev, mac string, vlan int) error {
	h.security = append(h.security, "del "+dev)
	delete(h.statics, fmt.Sprintf("%s|%s|%d", dev, mac, vlan))
	return nil
}

// Where and Unpin know only the statics: none of them moves.
func (h *fakeHost) Where(_, mac string, vlan int) (string, error) {
	for k := range h.statics {
		if dev, rest, _ := strings.Cut(k, "|"); rest == fmt.Sprintf("%s|%d", mac, vlan) {
			return dev, nil
		}
	}
	return "", nil
}

func (h *fakeHost) Unpin(string, string, int) error { return nil }

func (h *fakeHost) allowed() []string { return slices.Sorted(maps.Keys(h.statics)) }

const secured = "system_cfg_us24pro2_udm.txt"

func TestPortSecurity(t *testing.T) {
	r := newRig(t, true, true)
	on := []string{"switch.port.5.port-security=enabled", "switch.port.5.port-security.mac.1=02:00:00:00:00:AA",
		"switch.port.5.port-security.mac.2=02:00:00:00:00:bb"}
	r.ctl.queue(push("c1", fixture(t, secured, on...)))
	r.cycle(t)
	r.cycle(t) // applied, on probation: locked already
	// The addresses come before the lock.
	if n := len(r.host.security); !r.host.locks["lan5"] || len(r.host.locks) != 1 || n < 3 || r.host.security[n-1] != "lock lan5 true" ||
		slices.Contains(r.host.security[n-1:], "add lan5") {
		t.Fatalf("%q", r.host.security)
	}
	first := r.host.allowed()
	if len(first) < 2 || first[0][:23] != "lan5|02:00:00:00:00:aa|"[:23] {
		t.Fatalf("%q", first)
	}
	r.now = r.now.Add(settle)
	r.cycle(t)
	calls := len(r.host.security)
	r.cycle(t)
	if len(r.host.security) != calls {
		t.Fatalf("again with nothing changed: %q", r.host.security[calls:])
	}
	// A network reload took the lock off.
	delete(r.host.locks, "lan5")
	clear(r.host.statics)
	r.cycle(t)
	if !r.host.locks["lan5"] || !slices.Equal(r.host.allowed(), first) {
		t.Fatalf("not put back: %v %q", r.host.locks, r.host.allowed())
	}
	// One address leaves the list, then the setting goes.
	r.ctl.queue(push("c2", fixture(t, secured, on[:2]...)))
	r.cycle(t)
	r.cycle(t)
	if got := r.host.allowed(); len(got) != len(first)/2 || !r.host.locks["lan5"] {
		t.Fatalf("%q", got)
	}
	r.ctl.queue(push("c3", fixture(t, secured)))
	r.cycle(t)
	r.cycle(t)
	if len(r.host.locks) != 0 || len(r.host.allowed()) != 0 {
		t.Fatalf("still locked: %v %q", r.host.locks, r.host.allowed())
	}
}

// A port whose addresses the kernel refuses is locked with none, and they are tried again.
func TestPortSecurityFailsClosed(t *testing.T) {
	r := newRig(t, true, true)
	r.host.refuseStatic = true
	r.ctl.queue(push("c1", fixture(t, secured, "switch.port.5.port-security=enabled", "switch.port.5.port-security.mac.1=02:00:00:00:00:aa")))
	r.cycle(t)
	r.cycle(t)
	if !r.host.locks["lan5"] {
		t.Fatal("left open")
	}
	r.host.refuseStatic = false
	r.now = r.now.Add(time.Second)
	r.cycle(t)
	if len(r.host.allowed()) == 0 {
		t.Fatal("not tried again")
	}
}

func TestDryRunLocksNothing(t *testing.T) {
	r := newRig(t, false, true)
	r.ctl.queue(push("c1", fixture(t, secured, "switch.port.5.port-security=enabled", "switch.port.5.port-security.mac.1=02:00:00:00:00:aa")))
	r.cycle(t)
	r.cycle(t)
	if len(r.host.security) != 0 {
		t.Fatalf("%q", r.host.security)
	}
}

func (h *fakeHost) SetEdge(dev, edge string) error {
	h.edges = append(h.edges, dev+" "+edge)
	return nil
}

func TestEdgePorts(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(push("c1", fixture(t, secured, "switch.port.5.stp.edge=enabled", "switch.port.24.stp.edge=disabled")))
	r.cycle(t)
	r.cycle(t)
	if len(r.host.edges) != 26 || !slices.Contains(r.host.edges, "lan5 enabled") || !slices.Contains(r.host.edges, "lan24 disabled") {
		t.Fatalf("%q", r.host.edges)
	}
	r.now = r.now.Add(settle)
	r.cycle(t)
	r.host.edges = nil
	r.cycle(t)
	if len(r.host.edges) != 0 {
		t.Fatalf("said again at once: %q", r.host.edges)
	}
	r.now = r.now.Add(driftEvery)
	r.cycle(t)
	if len(r.host.edges) == 0 || len(r.host.edges) > 6 || !slices.Contains(r.host.edges, "lan5 enabled") {
		t.Fatalf("after ten minutes: %q", r.host.edges)
	}
}

package agent

import (
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"
)

func (h *fakeHost) NFT(script string) error {
	if h.failNFT {
		return fmt.Errorf("nft: no")
	}
	h.nft = append(h.nft, script)
	h.table = strings.Contains(script, "chain ")
	h.did("nft " + map[bool]string{true: "table", false: "none"}[h.table])
	return nil
}
func (h *fakeHost) HasTable(string) bool { return h.table }

var guardLines = []string{"switch.dhcp_guard.1.server=192.0.2.1", "switch.dhcp_guard.1.vlan=30", "switch.dhcp_guard.1.status=enabled"}

// The table is there before the chip hands it a frame, comes back when it is lost, and goes after the rules do.
func TestDHCPGuardOrder(t *testing.T) {
	r := newRig(t, true, true)
	r.a.features.DHCPGuarding = true
	r.host.order = &[]string{}
	applied(t, r, "c1", guardLines...)
	order := strings.Join(*r.host.order, "\n")
	table, trap := strings.Index(order, "nft table"), strings.Index(order, "src_port 67 action trap")
	if table < 0 || trap < table {
		t.Fatalf("order:\n%s", order)
	}
	r.host.table = false // nft flush ruleset
	r.now = r.now.Add(guardCheck + time.Second)
	n := len(r.host.nft)
	r.cycle(t)
	if len(r.host.nft) != n+1 || !r.host.table {
		t.Errorf("not loaded again: %d", len(r.host.nft)-n)
	}
	*r.host.order = nil
	applied(t, r, "c2")
	order = strings.Join(*r.host.order, "\n")
	drop, gone := strings.LastIndex(order, "src_port 67 action drop"), strings.LastIndex(order, "nft none")
	if drop < 0 || gone < drop || r.host.table || strings.Contains(order, "action trap") && strings.Contains(order, "src_port 67 action trap") {
		t.Errorf("off, order:\n%s", order)
	}
}

// Without the table no frame may be handed over: nobody would look at it.
func TestDHCPGuardThatDoesNotLoad(t *testing.T) {
	r := newRig(t, true, true)
	r.a.features.DHCPGuarding, r.host.failNFT = true, true
	applied(t, r, "c1", guardLines...)
	if slices.ContainsFunc(r.host.tc, func(c string) bool { return strings.Contains(c, "src_port 67 action trap") }) {
		t.Error("handed over without a table")
	}
	if !slices.ContainsFunc(r.host.tc, func(c string) bool { return strings.Contains(c, "src_port 67 action drop") }) {
		t.Error("DHCP snooping went with it")
	}
	r.logged(t, "DHCP guarding is not on")
}

func TestSpanningTreeOffOnAPort(t *testing.T) {
	r := newRig(t, true, true)
	r.a.features.EdgePorts, r.a.features.PortSTP = true, true
	r.a.cfg.Backup = "lan22"
	applied(t, r, "c1", "switch.port.5.stp.port_mode=disabled", "switch.port.22.stp.port_mode=disabled")
	if !slices.Contains(r.host.edges, "lan5 off") || slices.Contains(r.host.edges, "lan22 off") {
		t.Errorf("edges %q", r.host.edges)
	}
	r.logged(t, "port 22: spanning tree stays on")
	applied(t, r, "c2", "switch.port.5.stp.port_mode=enabled", "switch.port.5.stp.edge=auto")
	if last := r.host.edges[len(r.host.edges)-1]; last != "lan5 auto" {
		t.Errorf("back on: %q", last)
	}
	r.a.features.PortSTP = false
	applied(t, r, "c3", "switch.port.5.stp.port_mode=disabled")
	r.logged(t, "spanning tree off on a port: not available on this switch")
}

package agent

import (
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

func lagRig(t *testing.T) *rig {
	r := newRig(t, true, true)
	r.a.features.LAG = true
	r.ctl.queue(push("c1", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t)
	r.cycle(t)
	r.now = r.now.Add(settle)
	r.cycle(t)
	r.host.reloads = 0
	r.ctl.queue(push("c2", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.port.9.opmode=aggregate", "switch.port.9.lag=1",
		"switch.port.10.opmode=aggregate", "switch.port.10.lag=1")))
	r.cycle(t)
	return r
}

// A bond needs the network's restart, and so does undoing it.
func TestAggregationRestartsTheNetwork(t *testing.T) {
	r := lagRig(t)
	before := r.host.committed
	r.ctl.setStatus(503)
	r.cycle(t)
	if r.host.restarts != 1 || r.host.reloads != 0 {
		t.Fatalf("applied with %d restarts, %d reloads", r.host.restarts, r.host.reloads)
	}
	r.now = r.now.Add(91 * time.Second)
	r.cycle(t)
	if r.host.committed != before || r.host.restarts != 2 || r.host.reloads != 0 {
		t.Fatalf("rolled back with %d restarts, %d reloads", r.host.restarts, r.host.reloads)
	}
	// Anything else is still a reload.
	r.ctl.setStatus(0)
	r.ctl.queue(push("c3", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.port.9.status=disabled")))
	r.cycle(t)
	r.cycle(t)
	if r.host.restarts != 2 || r.host.reloads != 1 {
		t.Fatalf("a port change: %d restarts, %d reloads", r.host.restarts, r.host.reloads)
	}
}

func TestAggregationIsReported(t *testing.T) {
	r := lagRig(t)
	r.cycle(t)
	writeTree(t, r.a.tel.Root, map[string]string{
		"proc/net/bonding/bond1":           "MII Status: up\nActive Aggregator Info:\n\tAggregator ID: 1\n\tPartner Mac Address: 02:00:00:00:00:09\n\nSlave Interface: lan9\nMII Status: up\nAggregator ID: 1\n\nSlave Interface: lan10\nMII Status: down\nAggregator ID: 2\n",
		"sys/class/net/bond1/brport/state": "3\n",
	})
	r.a.readShow()
	b := r.a.bonds()
	fdb := b.onMaster([]telemetry.FDBEntry{{Netdev: "bond1", MAC: "02:00:00:00:00:07"}, {Netdev: "lan1", MAC: "02:00:00:00:00:08"}})
	if fdb[0].Netdev != "lan9" || fdb[1].Netdev != "lan1" {
		t.Errorf("addresses on %+v", fdb)
	}
	rows := payload(t, r)["port_table"].([]any)
	p9, p10, p11 := rows[8].(map[string]any), rows[9].(map[string]any), rows[10].(map[string]any)
	lacp := p9["lacp_state"].([]any)
	if p9["lag_member"] != true || p9["lag_idx"] != 1.0 || p9["aggregate_num_ports"] != 2.0 || p9["partner_system_id"] != "02:00:00:00:00:09" ||
		p9["stp_state"] != "forwarding" || len(lacp) != 2 || lacp[0].(map[string]any)["active"] != true || lacp[1].(map[string]any)["active"] != false {
		t.Errorf("master %v", p9)
	}
	if p10["aggregated_by"] != 9.0 || p10["lag_member"] != true || p10["stp_state"] != "forwarding" || p10["lacp_state"] != nil {
		t.Errorf("member %v", p10)
	}
	if _, ok := p11["lag_member"]; ok {
		t.Errorf("port 11 %v", p11)
	}
	caps := switchCaps(r.a.features)
	if caps["feature_caps"].(int)&8192 == 0 || caps["max_aggregate_sessions"] != 8 {
		t.Errorf("caps %v", caps)
	}
}

package agent

import (
	"slices"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// bonding is the switch's aggregations as its network config has them.
type bonding struct {
	of     map[string]string   // member -> bonding device
	ports  map[string][]string // bonding device -> members, in port order
	status map[string]openwrt.Bond
}

func (a *Agent) bonds() bonding {
	b := bonding{of: a.show.Bonds(), ports: map[string][]string{}, status: map[string]openwrt.Bond{}}
	for _, dev := range a.layout.Netdevs() {
		if bond := b.of[dev]; bond != "" {
			b.ports[bond] = append(b.ports[bond], dev)
		}
	}
	for bond := range b.ports {
		b.status[bond] = openwrt.ParseBond(a.tel.File("proc/net/bonding", bond))
	}
	return b
}

// onMaster puts the addresses learned on a bonding device on its lowest member, the port the controller shows for it.
func (b bonding) onMaster(fdb []telemetry.FDBEntry) []telemetry.FDBEntry {
	if len(b.ports) == 0 {
		return fdb
	}
	out := slices.Clone(fdb)
	for i, e := range out {
		if ports := b.ports[e.Netdev]; ports != nil {
			out[i].Netdev = ports[0]
		}
	}
	return out
}

// pvids gives the lowest member the bonding device's native VLAN.
func (b bonding) pvids(pvids map[string]int) map[string]int {
	for bond, ports := range b.ports {
		if v, ok := pvids[bond]; ok {
			pvids[ports[0]] = v
		}
	}
	return pvids
}

// annotate marks aggregated ports as the Python agent does (agent/cisco_lagmirror.py): every member lag_member and lag_idx,
// the lowest aggregate_num_ports, lacp_state and the partner, each other one aggregated_by.
func (b bonding) annotate(rows []map[string]any, l openwrt.Layout) {
	for bond, ports := range b.ports {
		master := rows[l.PortIndex(ports[0])-1]
		st := b.status[bond]
		var lacp []map[string]any
		for i, dev := range ports {
			idx := l.PortIndex(dev)
			row := rows[idx-1]
			row["lag_member"], row["lag_idx"] = true, openwrt.LAGID(bond)
			if i > 0 {
				row["aggregated_by"] = l.PortIndex(ports[0])
			}
			lacp = append(lacp, map[string]any{"active": st.Active[dev], "member_port": idx, "speed": row["speed"]})
		}
		master["aggregate_num_ports"], master["lacp_state"] = len(ports), lacp
		if st.Partner != "" {
			master["partner_system_id"] = st.Partner
		}
	}
}

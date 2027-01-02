package agent

import (
	"maps"
	"slices"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// syncSecurity makes the ports' locks the last config's port security. It runs every cycle, on probation too: a port that a
// network reload took out of the bridge comes back unlocked. The addresses go on before the lock, and a port whose
// addresses could not all be set is locked all the same: it lets in less than asked, never more.
func (a *Agent) syncSecurity() {
	if a.secured == nil || !a.features.PortSecurity {
		return // no config yet
	}
	locked, err := a.host.Locked()
	if err != nil {
		a.logOnce("locks", "port security: the ports' locks not read: %v", err)
		return
	}
	a.logOnce("locks", "")
	if a.allowed == nil {
		a.allowed = map[string]openwrt.Allowed{}
		a.clearOldEntries(locked)
	}
	for _, dev := range a.layout.Netdevs() {
		if _, ok := a.dot1x.Ports[dev]; ok { // the lock and the addresses are 802.1X's, which keeps to the list
			delete(a.allowed, dev)
			continue
		}
		want, on := a.secured[dev]
		have, set := a.allowed[dev]
		if on && locked[dev] && set && !a.notAll[dev] && slices.Equal(want.MACs, have.MACs) && slices.Equal(want.VLANs, have.VLANs) {
			continue
		}
		if !on && !locked[dev] {
			delete(a.allowed, dev)
			continue
		}
		each(have, func(mac string, vlan int) {
			if !on || !slices.Contains(want.MACs, mac) || !slices.Contains(want.VLANs, vlan) {
				if err := a.host.DelStatic(dev, mac, vlan); err != nil {
					a.logOnce("static "+dev, "port security: %s: %s in VLAN %d not removed: %v", dev, mac, vlan, err)
				}
			}
		})
		if !on {
			if err := a.host.SetLocked(dev, false); err != nil {
				a.logOnce("lock "+dev, "port security: %s not unlocked: %v", dev, err)
				continue
			}
			delete(a.allowed, dev)
			a.logOnce("lock "+dev, "port security: %s open", dev)
			continue
		}
		ok := true
		each(want, func(mac string, vlan int) {
			delete(a.away, pinned{dev, mac, vlan})
			if err := a.host.AddStatic(dev, mac, vlan); err != nil {
				ok = false
				a.logOnce("static "+dev, "port security: %s: %s in VLAN %d not allowed: %v", dev, mac, vlan, err)
			}
		})
		if err := a.host.SetLocked(dev, true); err != nil {
			a.logOnce("lock "+dev, "PORT SECURITY NOT ON for %s: %v", dev, err)
			continue
		}
		a.logOnce("lock "+dev, "port security: %s takes only %d address(es)", dev, len(want.MACs))
		// All of the list, also when some of it was not taken: what was has to come off again one day. The rest is tried
		// again on the next cycle.
		a.allowed[dev], a.notAll[dev] = want, !ok
		if ok {
			a.logOnce("static "+dev, "")
		}
	}
	a.bringBack(locked)
}

// pinned is an address port security allows on a port, in one VLAN.
type pinned struct {
	dev, mac string
	vlan     int
}

// bringBack gives listed addresses their entry back after a visit to another port. When such a host is heard on a port that learns, the bridge
// moves its static entry there, and the locked port then refuses it for good. The entry is made one that ages out at the other port, and set on
// its own port again once the host is heard nowhere else: sooner, and the host would lose its connection there.
func (a *Agent) bringBack(locked map[string]bool) {
	now := a.now()
	if now.Sub(a.awayAt) < awayEvery {
		return
	}
	a.awayAt = now
	if a.away == nil {
		a.away = map[pinned]bool{}
	}
	var gone []pinned
	known := map[pinned]bool{}
	for _, dev := range slices.Sorted(maps.Keys(a.allowed)) {
		if a.notAll[dev] { // set again every cycle
			continue
		}
		each(a.allowed[dev], func(mac string, vlan int) {
			p := pinned{dev, mac, vlan}
			known[p] = true
			on, err := a.host.Where(dev, mac, vlan)
			if err != nil {
				a.logOnce("away "+dev, "port security: %s: %s in VLAN %d not looked up: %v", dev, mac, vlan, err)
				return
			}
			_, secured := a.allowed[on]
			_, dot1x := a.dot1x.Ports[on]
			switch {
			case on == dev:
				delete(a.away, p)
			case on == "":
				gone = append(gone, p)
			case a.away[p] || locked[on] || secured || dot1x: // the last three do not learn: the entry was set there on purpose
			default:
				if err := a.host.Unpin(on, mac, vlan); err != nil {
					a.logOnce("away "+dev, "port security: %s: %s is on %s, and its entry there does not age: %v", dev, mac, on, err)
					return
				}
				a.away[p] = true
				a.log.Printf("port security: %s: %s is on %s now (VLAN %d)", dev, mac, on, vlan)
			}
		})
	}
	maps.DeleteFunc(a.away, func(p pinned, _ bool) bool { return !known[p] })
	if len(gone) == 0 || !a.awayFDBAt.IsZero() && now.Sub(a.awayFDBAt) < fdbEvery {
		return
	}
	// The bridge forgets a host whose frames the switch chip forwards by itself; the chip's own table, which this reads too, does not.
	a.awayFDBAt = now
	entries, err := a.tel.FDB()
	if err != nil {
		a.logOnce("away", "port security: addresses that went to another port not looked up: %v", err)
		return
	}
	a.logOnce("away", "")
	for _, p := range gone {
		if slices.ContainsFunc(entries, func(e telemetry.FDBEntry) bool { return e.MAC == p.mac && e.VLAN == p.vlan && e.Netdev != p.dev }) {
			continue
		}
		if err := a.host.AddStatic(p.dev, p.mac, p.vlan); err != nil {
			a.logOnce("away "+p.dev, "port security: %s: %s in VLAN %d not allowed again: %v", p.dev, p.mac, p.vlan, err)
			continue
		}
		delete(a.away, p)
		a.logOnce("away "+p.dev, "")
		a.log.Printf("port security: %s: %s may come back (VLAN %d)", p.dev, p.mac, p.vlan)
	}
}

// forgetProtection takes off what the controller that forgot the switch had asked of it and nobody could take back: blocked
// clients and the other tc rules, port locks, shut ports. A restart would do the same.
func (a *Agent) forgetProtection() {
	if !a.cfg.Apply {
		return
	}
	a.guardWanted = false
	a.syncTC(nil)
	a.secured = map[string]openwrt.Allowed{}
	a.syncDot1X("")
	if a.Loops != nil {
		a.Loops.Watch(nil, nil)
	}
	if a.probation != nil {
		a.probation.tc = nil
	}
}

// clearOldEntries takes the static addresses an earlier run of the agent left on locked ports off them, as one may have
// left the controller's list since. Those still wanted are put back right after.
func (a *Agent) clearOldEntries(locked map[string]bool) {
	if len(locked) == 0 {
		return
	}
	entries, err := a.tel.FDB()
	if err != nil {
		a.log.Printf("port security: old addresses not read: %v", err)
		return
	}
	for _, e := range entries {
		if _, ok := a.dot1x.Ports[e.Netdev]; e.Static && locked[e.Netdev] && !ok {
			if err := a.host.DelStatic(e.Netdev, e.MAC, e.VLAN); err != nil {
				a.log.Printf("port security: %s: old address %s not removed: %v", e.Netdev, e.MAC, err)
			}
		}
	}
}

// syncEdges tells ustpd each port's edge setting: every port the first time, then those that change. ustpd forgets them
// when it restarts, so those that are not auto are said again every driftEvery.
func (a *Agent) syncEdges(want map[string]string) {
	again := a.now().Sub(a.edgesAt) >= driftEvery
	if again {
		a.edgesAt = a.now()
	}
	if a.edges == nil {
		a.edges = map[string]string{}
	}
	for _, dev := range slices.Sorted(maps.Keys(want)) {
		if a.edges[dev] == want[dev] && !(again && want[dev] != "auto") {
			continue
		}
		if err := a.host.SetEdge(dev, want[dev]); err != nil {
			a.logOnce("edge "+dev, "%s: edge setting not taken: %v", dev, err)
			delete(a.edges, dev)
			continue
		}
		a.logOnce("edge "+dev, "")
		a.edges[dev] = want[dev]
	}
}

func each(x openwrt.Allowed, f func(mac string, vlan int)) {
	for _, mac := range x.MACs {
		for _, vlan := range x.VLANs {
			f(mac, vlan)
		}
	}
}

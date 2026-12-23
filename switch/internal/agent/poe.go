package agent

import (
	"fmt"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/poe"
)

// poeOffTime is how long a power cycle leaves a port without power.
const poeOffTime = 5 * time.Second

// readPoE reads the ports' PoE for this round; nothing on a switch without it.
func (a *Agent) readPoE() {
	if a.PoE == nil {
		return
	}
	st, err := a.PoE.Read()
	if err != nil {
		a.logOnce("poe", "PoE not read: %v", err)
	} else {
		a.logOnce("poe", "")
	}
	a.poe = st
}

// syncPoE switches the ports whose power is not what an applied system_cfg asks for: all of them for the realtek-poe
// daemon, which the network config does not reach; for a kernel driver what netifd did not set, such as a port left off by
// an agent that was stopped in the middle of a power cycle.
func (a *Agent) syncPoE(systemCfg string) {
	if a.PoE == nil || !a.cfg.Apply {
		return
	}
	var notes []string
	want := openwrt.PoEWanted(a.parse(systemCfg, nil), a.layout, &notes)
	for _, n := range notes {
		a.logOnce("poe "+n, "not translated: %s", n)
	}
	for _, dev := range a.layout.Netdevs() {
		on, asked := want[dev]
		p, has := a.poe.Ports[dev]
		if _, cycling := a.poeCycle[dev]; cycling || !asked || !has || !p.Known {
			continue
		}
		if p.On == on {
			delete(a.poeTries, dev)
			continue
		}
		if a.poeTries[dev]++; a.poeTries[dev] == 3 { // asked twice, and still not so
			a.log.Printf("PoE of %s does not switch %s: is it switched off in the PoE daemon's own settings (/etc/config/poe)?",
				dev, onOff(on))
		}
		if a.poeTries[dev] < 3 {
			a.log.Printf("PoE of %s: switching %s", dev, onOff(on))
		}
		if err := a.PoE.Set(dev, on); err != nil {
			a.logOnce("poe set "+dev, "PoE of %s not switched %s: %v", dev, onOff(on), err)
		}
	}
}

func onOff(on bool) string {
	if on {
		return "on"
	}
	return "off"
}

// powerCycle takes a port's power away; endPowerCycles gives it back. It returns the wait before the next round.
func (a *Agent) powerCycle(idx int) time.Duration {
	dev := a.layout.Netdev(idx)
	p, has := a.poe.Ports[dev]
	switch {
	case a.PoE == nil || !has:
		a.log.Printf("power cycle of port %d: no PoE there", idx)
	case !a.cfg.Apply:
		a.log.Printf("power cycle of port %d: not done in a dry run", idx)
	case !p.On:
		a.log.Printf("power cycle of port %d: its PoE is off", idx)
	default:
		if err := a.PoE.Set(dev, false); err != nil {
			a.log.Printf("power cycle of port %d: %v", idx, err)
			return a.interval
		}
		a.log.Printf("power cycle of port %d: off for %s", idx, poeOffTime)
		a.poeCycle[dev] = a.now().Add(poeOffTime)
		return poeOffTime
	}
	return a.interval
}

// endPowerCycles gives power back to the ports whose time is up, or to all. A port that cannot be switched on is tried
// again in the next round.
func (a *Agent) endPowerCycles(all bool) {
	for dev, until := range a.poeCycle {
		if !all && a.now().Before(until) {
			continue
		}
		if err := a.PoE.Set(dev, true); err != nil {
			a.logOnce("poe set "+dev, "PoE of %s not switched on again: %v", dev, err)
			continue
		}
		a.log.Printf("power cycle of %s: on again", dev)
		delete(a.poeCycle, dev)
	}
}

// poeRow is a port's PoE fields. A switch without PoE reports none; on one with it, a port without says so, and the
// controller offers it no PoE. Voltage and current are not told by either source, so they are left out.
func poeRow(row map[string]any, st poe.Status, dev string) {
	p, has := st.Ports[dev]
	if !has {
		row["port_poe"], row["poe_caps"] = false, 0
		return
	}
	mode, class := "off", "Unknown"
	if p.On {
		mode = "auto"
	}
	if p.Delivering && p.Class >= 0 {
		class = fmt.Sprintf("Class %d", p.Class)
	}
	row["port_poe"], row["poe_caps"], row["poe_mode"] = true, p.Caps, mode
	row["poe_enable"], row["poe_good"], row["poe_class"] = p.Delivering, p.Delivering, class
	row["poe_power"] = fmt.Sprintf("%.2f", p.Watts)
}

// poeTotals is the switch's budget, the daemon's or the one in the settings, and what the ports use of it, in watts.
func (a *Agent) poeTotals(m map[string]any) {
	used := 0.0
	for _, p := range a.poe.Ports {
		used += p.Watts
	}
	budget := a.poe.Budget
	if a.cfg.PoEBudget > 0 {
		budget = float64(a.cfg.PoEBudget)
	}
	m["total_max_power"], m["poe_power_used"] = int(budget), fmt.Sprintf("%.2f", used)
}

package agent

import (
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

const guardCheck = time.Minute // how often the table is looked for: somebody's `nft flush ruleset` takes it too

// loadGuard has the kernel hold the table that lets named DHCP servers through (openwrt.DHCPGuardRules). It is loaded before the
// rules that hand it the frames, and taken off after them (dropGuard). False: it did not load, and no such rule may be set.
func (a *Agent) loadGuard(table string) bool {
	if !a.cfg.Apply {
		return true
	}
	due := a.now().Sub(a.guardAt) >= guardCheck
	if a.guardTable == table && (!due || a.host.HasTable(openwrt.GuardTable)) {
		if due {
			a.guardAt = a.now()
		}
		return true
	}
	// The first line makes the table if there is none, so that the second has one to delete. All of it takes effect at once.
	name := "table netdev " + openwrt.GuardTable
	if err := a.host.NFT(name + "\ndelete " + name + "\n" + table); err != nil {
		a.guardTable = ""
		a.logOnce("guard", "DHCP guarding not loaded: %v", err)
		return false
	}
	a.logOnce("guard", "")
	a.guardTable, a.guardAt = table, a.now()
	return true
}

func (a *Agent) dropGuard() {
	if a.guardTable == "" && a.guardKnown {
		return
	}
	a.guardKnown = true
	name := "table netdev " + openwrt.GuardTable
	if err := a.host.NFT(name + "\ndelete " + name + "\n"); err != nil {
		a.logOnce("guard", "DHCP guarding not taken off: %v", err)
		return
	}
	a.guardTable = ""
}

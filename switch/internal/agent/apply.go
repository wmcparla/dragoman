package agent

import (
	"fmt"
	"maps"
	"strings"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// applyDue applies the config push waiting in the Session. Otherwise, and with a push that was refused or rolled back
// waiting, it keeps the switch on the applied config: the agent's sections if they were changed behind its back (drift),
// and what is not network config (tc rules, blocked clients, port security).
func (a *Agent) applyDue() {
	if version, cfg, ok := a.session.Pending(); ok {
		if version != a.held {
			if a.applyConfig(version, cfg) {
				return
			}
		}
	}
	st := a.session.State()
	if !a.cfg.Apply || !st.Adopted {
		return
	}
	if st.SystemCfg == "" { // no config was ever applied, but clients can be blocked
		if len(st.BlockedSTA) > 0 || a.tcKnown {
			a.syncTC(a.tcRules(st.CfgVersion, ""))
		}
		return
	}
	plan, err := a.plan(st.SystemCfg)
	if err != nil {
		a.logOnce("drift", "drift check: %v", err)
		return
	}
	rules := a.tcRules(st.CfgVersion, st.SystemCfg)
	a.syncPorts(st.SystemCfg)
	a.syncTC(rules) // nothing when the ports already have them; not held up by drift
	if plan.Empty() {
		a.logOnce("drift", "")
		a.syncPoE(st.SystemCfg)
		return
	}
	if a.stagedByOthers() {
		return
	}
	a.logOnce("drift", "drift: the switch's network config differs from the applied config %s (%s)", st.CfgVersion,
		strings.Join(append(append(plan.TakenOver, plan.Stale...), plan.Changed...), ", "))
	if !a.lastDrift.IsZero() && a.now().Sub(a.lastDrift) < driftEvery {
		return
	}
	a.lastDrift = a.now()
	if p := openwrt.ManagementProblem(plan.Sections, a.show, a.cfg.Uplink); p != "" {
		a.log.Printf("drift: not re-applied: %s", p)
		return
	}
	a.log.Printf("drift: re-applying config %s", st.CfgVersion)
	a.applyPlan("", plan, rules)
}

// blocked is the clients the controller blocks, none if this switch cannot drop their frames.
func (a *Agent) blocked() []string {
	list := a.session.State().BlockedSTA
	if len(list) > 0 && !a.features.BlockedClients {
		a.logOnce("blocked", "%d blocked clients: not available on this switch, they are not blocked here", len(list))
		return nil
	}
	a.logOnce("blocked", "")
	return list
}

// parse reads a system_cfg without what this switch does not do (openwrt.Cfg.Limit).
func (a *Agent) parse(systemCfg string, notes *[]string) openwrt.Cfg {
	return openwrt.ParseCfg(systemCfg).Limit(a.features, notes)
}

// plan renders a system_cfg and compares it with the switch's network config.
func (a *Agent) plan(systemCfg string) (openwrt.Plan, error) {
	sections, _, err := openwrt.Render(a.parse(systemCfg, nil), a.layout)
	if err != nil {
		return openwrt.Plan{}, err
	}
	return openwrt.MakePlan(sections, a.layout, a.show)
}

// applyConfig handles one config push. In a dry run it logs the batch once and reports nothing, unless the switch
// already has the config. With apply on, it refuses a config that would cut the management path, then applies the
// batch and puts it on probation. It is false when the switch stays on the config it had.
func (a *Agent) applyConfig(version, systemCfg string) bool {
	var withheld []string
	sections, notes, err := openwrt.Render(a.parse(systemCfg, &withheld), a.layout)
	if err == nil {
		for _, n := range append(withheld, notes...) {
			a.log.Printf("config %s: not translated: %s", version, n)
		}
	}
	var plan openwrt.Plan
	if err == nil {
		plan, err = openwrt.MakePlan(sections, a.layout, a.show)
	}
	if err != nil {
		a.refuse(version, err.Error())
		return false
	}
	problem := openwrt.ManagementProblem(plan.Sections, a.show, a.cfg.Uplink)
	if !a.cfg.Apply {
		a.held = version // logged once; tried again after a restart (with apply on, say)
		if problem != "" {
			a.log.Printf("dry run: config %s would be refused with apply on: %s", version, problem)
		}
		if plan.Empty() {
			a.log.Printf("dry run: the switch already has config %s; reporting it applied", version)
			a.markApplied(version)
			return true
		}
		a.log.Printf("dry run: config %s would run this uci batch; nothing changed, the controller keeps showing "+
			"the device as provisioning:\n%s", version, indent(plan.Batch))
		return true
	}
	if problem != "" {
		a.refuse(version, problem)
		return false
	}
	if !plan.Empty() && a.stagedByOthers() {
		return false
	}
	rules := a.tcRules(version, systemCfg)
	a.syncPorts(systemCfg)
	if plan.Empty() && a.uplinkRulesChange(rules) {
		tcBefore := a.tcApplied
		a.syncTC(rules)
		a.onProbation(version, &probation{tc: tcBefore, tcOnly: true})
		return true
	}
	if plan.Empty() {
		a.log.Printf("config %s: the switch already has it", version)
		a.syncTC(rules)
		a.syncPoE(systemCfg)
		a.markApplied(version)
		return true
	}
	return a.applyPlan(version, plan, rules)
}

// uplinkRulesChange says whether the rules put something new on an uplink: a rate limit there can cut the switch off its
// controller as a VLAN can, so it goes on probation too.
func (a *Agent) uplinkRulesChange(rules []openwrt.TCRule) bool {
	for _, dev := range a.cfg.Uplinks() {
		if now := rulesOn(dev, rules); len(now) > 0 && (!a.tcKnown || !sameRules(now, rulesOn(dev, a.tcApplied))) {
			return true
		}
	}
	return false
}

// stagedByOthers says whether somebody has uci changes to the network config that are not committed. The agent's commit
// would take them along, so it waits, and looks again on the next cycle.
func (a *Agent) stagedByOthers() bool {
	staged, err := a.host.Staged()
	switch {
	case err != nil:
		a.logOnce("staged", "uncommitted network changes not looked for: %v", err)
		return false
	case staged:
		a.logOnce("staged", "WAITING: somebody's changes to the network config are not committed (uci changes network); "+
			"commit or revert them and the agent goes on")
		return true
	}
	a.logOnce("staged", "")
	return false
}

// onProbation starts the wait for the controller's answer.
func (a *Agent) onProbation(version string, p *probation) {
	now := a.now()
	p.cfgversion, p.settleAt = version, now.Add(settle)
	p.deadline = now.Add(time.Duration(a.cfg.Rollback) * time.Second)
	a.probation = p
	a.log.Printf("config %s: in place; rolled back unless the controller answers within %d s", version, a.cfg.Rollback)
}

// refuse logs a config that is not applied. The controller keeps sending it; it is not tried again until another
// config arrives or the agent restarts.
func (a *Agent) refuse(version, reason string) {
	a.held = version
	a.log.Printf("CONFIG %s REFUSED: %s; the switch keeps its config and the controller shows the device as "+
		"provisioning until it sends another", version, reason)
}

func (a *Agent) markApplied(version string) {
	if err := a.session.MarkApplied(version); err != nil {
		a.log.Printf("STATE NOT SAVED (%v): a restart now would apply config %s again", err, version)
	}
}

// applyPlan writes the batch, commits it, reloads the network and puts the config on probation. The network
// config from before is kept in the state directory until the probation ends, so a restart or a power cut in
// between still rolls back. It is false when the config was refused.
func (a *Agent) applyPlan(version string, plan openwrt.Plan, rules []openwrt.TCRule) bool {
	before, err := a.host.ReadNetwork()
	if err == nil {
		err = saveJournal(a.cfg.StateDir, journal{CfgVersion: version, Network: string(before)})
	}
	if err != nil {
		a.syncPorts(a.session.State().SystemCfg)
		a.refuse(version, fmt.Sprintf("no copy of the network config to roll back to: %v", err))
		return false
	}
	a.log.Printf("config %s: applying (%d sections written, %d taken over: %s, %d removed)", version,
		len(plan.Changed), len(plan.TakenOver), strings.Join(plan.TakenOver, " "), len(plan.Stale))
	if err := a.host.Batch(plan.Batch); err != nil {
		a.undoStaged(version, fmt.Sprintf("uci batch failed: %v", err))
		return false
	}
	if err := a.host.Commit(); err != nil {
		// A commit that failed part way may have written the file: put the copy back.
		if werr := a.host.WriteNetwork(before); werr != nil {
			a.log.Printf("restoring the network config failed too: %v", werr)
		}
		a.undoStaged(version, fmt.Sprintf("uci commit failed: %v", err))
		return false
	}
	if err := a.activate(); err != nil {
		a.log.Printf("config %s: %v", version, err)
	}
	tcBefore := a.tcApplied
	a.syncTC(rules)
	a.onProbation(version, &probation{network: before, tc: tcBefore})
	return true
}

// activate makes the switch take the network config just written. netifd takes everything on a reload but ports that go into or
// out of a bonding device; those need its restart, some 20 s without management.
func (a *Agent) activate() error {
	before := a.show.Bonds()
	a.readShow()
	if maps.Equal(before, a.show.Bonds()) {
		return a.host.ReloadNetwork()
	}
	a.log.Printf("link aggregation changes: restarting the network")
	a.edges = nil // ustpd starts again and has forgotten them
	return a.host.RestartNetwork()
}

// undoStaged drops staged changes after a failed write, puts the applied config's port settings back and refuses the
// config.
func (a *Agent) undoStaged(version, reason string) {
	if err := a.host.Revert(); err != nil {
		a.log.Printf("uci revert failed: %v", err)
	}
	if err := removeJournal(a.cfg.StateDir); err != nil {
		a.log.Printf("%v", err)
	}
	a.syncPorts(a.session.State().SystemCfg)
	a.refuse(version, reason)
}

// confirm ends a probation: the controller answered after the reload, so the config is reported applied.
func (a *Agent) confirm() {
	p := a.probation
	a.probation = nil
	if err := removeJournal(a.cfg.StateDir); err != nil {
		a.log.Printf("%v", err)
	}
	if p.cfgversion == "" {
		a.log.Printf("drift: config re-applied; the controller answered after the reload")
		return
	}
	if p.resumed {
		// Only the network config is proven. The next cycle finds it in place and does the rest, with a probation of its
		// own for rules on an uplink, which a restart took off.
		a.log.Printf("config %s: the controller answers with its network config", p.cfgversion)
		return
	}
	a.log.Printf("config %s applied: the controller answered after the reload", p.cfgversion)
	a.markApplied(p.cfgversion)
}

// rollback ends a probation that failed: the network config from before is written back and reloaded, and the
// config is not tried again until another arrives. If the file cannot be written the probation goes on, and the next cycle
// tries again: ended there, the config still on the switch would be taken for an applied one.
func (a *Agent) rollback(reason string) {
	p := a.probation
	a.logOnce("rollback", "ROLLBACK of config %q: %s; restoring what was there before it", p.cfgversion, reason)
	if p.tcOnly {
		a.endRollback(p)
		return
	}
	if err := a.host.WriteNetwork(p.network); err != nil {
		a.logOnce("rollback failed", "ROLLBACK FAILED: the network config was not written back: %v; %s/%s keeps the copy; trying again",
			err, a.cfg.StateDir, journalFile)
		return
	}
	if err := a.activate(); err != nil {
		a.log.Printf("rollback: %v", err)
	}
	if err := removeJournal(a.cfg.StateDir); err != nil {
		a.log.Printf("%v", err)
	}
	a.endRollback(p)
}

// endRollback puts back what is not network config, and holds the config that failed.
func (a *Agent) endRollback(p *probation) {
	a.probation = nil
	a.logOnce("rollback", "")
	a.logOnce("rollback failed", "")
	a.syncTC(p.tc)
	a.syncPorts(a.session.State().SystemCfg) // applyConfig set the port settings of the config rolled back
	if p.cfgversion != "" {
		a.held = p.cfgversion
	}
	a.readShow()
}

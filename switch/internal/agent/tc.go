package agent

import (
	"net/netip"
	"net/url"
	"slices"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/config"
	"github.com/wmcparla/dragoman/switch/internal/lldp"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// tcRules is the mirror, storm control and egress rate rules of a system_cfg, and those of its guards (DHCP snooping,
// loop protection) and of the clients the controller blocks; what cannot be done is logged with the
// config's other notes.
func (a *Agent) tcRules(version, systemCfg string) []openwrt.TCRule {
	var notes []string
	cfg := a.parse(systemCfg, nil)
	table := openwrt.DHCPGuardRules(cfg, a.layout, a.cfg.Uplinks(), &notes)
	if a.guardWanted = table != ""; a.guardWanted && !a.loadGuard(table) {
		a.guardWanted, cfg.DHCPGuarding = false, false
		notes = append(notes, "DHCP guarding is not on: its table did not load")
	}
	rules := openwrt.TCRules(cfg, a.layout, &notes)
	rules = append(rules, openwrt.GuardRules(cfg, a.layout, a.cfg.Uplinks(), a.blocked(), &notes)...)
	if len(cfg.ACL) > 0 {
		rules = append(rules, openwrt.ACLRules(cfg, a.layout, a.cfg.Uplinks(), a.controllerPath(), &notes)...)
	}
	rules = append(rules, openwrt.MACACLRules(cfg, a.layout, &notes)...)
	rules = append(rules, openwrt.QoSRules(cfg, a.layout, &notes)...)
	rules = openwrt.FitChip(rules, &notes)
	for _, n := range notes {
		a.logOnce("tc "+n, "config %s: not translated: %s", version, n)
	}
	return rules
}

// controllerPath is the addresses the agent and its controller use, for openwrt.ACLRules.
func (a *Agent) controllerPath() openwrt.Path {
	var p openwrt.Path
	u, err := url.Parse(a.session.InformURL())
	if err != nil || config.URLProblem(a.session.InformURL()) != "" {
		if u, err = url.Parse(a.cfg.InformURL); err != nil {
			return p
		}
	}
	p.Controller, _ = netip.ParseAddr(u.Hostname())
	ip, _ := a.localAddress(u.String())
	p.Switch, _ = netip.ParseAddr(ip)
	return p
}

// syncTC makes the ports' tc filters the given rules. The agent owns each port's clsact qdisc: it deletes it (and
// every filter on it) on the ports whose rules change, then adds their rules. On its first call it does not know what
// the ports have, so it clears all of them. A rule the chip refuses is logged and left out: every rule is skip_sw,
// so nothing falls back to the CPU. A port with a refused rule is tried again after driftEvery.
func (a *Agent) syncTC(rules []openwrt.TCRule) {
	defer func() {
		if !a.guardWanted && a.features.DHCPGuarding {
			a.dropGuard()
		}
	}()
	defer a.syncQueues()
	retry := len(a.tcRefused) > 0 && a.now().Sub(a.tcAt) >= driftEvery
	var changed []string // port order, for a readable log
	for _, dev := range a.layout.Netdevs() {
		same := sameRules(rulesOn(dev, rules), rulesOn(dev, a.tcApplied))
		if !a.tcKnown || !same || retry && a.tcRefused[dev] {
			changed = append(changed, dev)
		}
	}
	if len(changed) == 0 {
		return
	}
	a.tcAt = a.now()
	if a.tcRefused == nil {
		a.tcRefused = map[string]bool{}
	}
	for _, dev := range changed {
		delete(a.tcRefused, dev)
		_ = a.host.TC("qdisc", "del", "dev", dev, "clsact") // none there is no error worth logging
		mine := rulesOn(dev, rules)
		if len(mine) == 0 {
			continue
		}
		if err := a.host.TC("qdisc", "add", "dev", dev, "clsact"); err != nil {
			a.log.Printf("tc: %v", err)
			a.tcRefused[dev] = true
			continue
		}
		for _, r := range mine {
			if err := a.host.TC(append([]string{"filter", "add", "dev", r.Dev, r.Hook}, r.Args...)...); err != nil {
				a.log.Printf("tc: %s %s %s refused: %v", r.Dev, r.Hook, strings.Join(r.Args, " "), err)
				a.tcRefused[dev] = true
				if r.IsQoS() {
					a.dropQoS(dev, mine)
					break
				}
			}
		}
	}
	a.tcApplied, a.tcKnown = rules, true
}

func sameRules(a, b []openwrt.TCRule) bool {
	return slices.EqualFunc(a, b, func(x, y openwrt.TCRule) bool { return x.Hook == y.Hook && slices.Equal(x.Args, y.Args) })
}

// rulesOn is the rules of one port, in order.
func rulesOn(dev string, rules []openwrt.TCRule) []openwrt.TCRule {
	var out []openwrt.TCRule
	for _, r := range rules {
		if r.Dev == dev {
			out = append(out, r)
		}
	}
	return out
}

// syncPorts gives the parts that are not network config their share of a system_cfg: the ports' aliases, the ports
// loop protection and BPDU guard watch, port security (set by syncSecurity), and what LLDP-MED tells phones.
func (a *Agent) syncPorts(systemCfg string) {
	cfg := a.parse(systemCfg, nil)
	a.syncDot1X(systemCfg)
	a.syncAliases(openwrt.PortNames(cfg, a.layout))
	if a.Backup != nil {
		a.Backup.Watch(openwrt.PortEnabled(cfg, a.layout, a.cfg.Backup))
	}
	if a.Loops != nil {
		var notes []string
		a.Loops.Watch(openwrt.LoopPorts(cfg, a.layout, a.cfg.Uplinks(), new([]string)), // tcRules logs the note
			openwrt.GuardedPorts(cfg, a.layout, a.cfg.Uplinks(), &notes))
		for _, n := range notes {
			a.logOnce("bpdu "+n, "not translated: %s", n)
		}
	}
	if a.features.EdgePorts && a.cfg.Apply {
		var notes []string
		off := openwrt.WithoutSTP(cfg, a.layout, a.cfg.Uplinks(), &notes)
		if !a.features.PortSTP && len(off) > 0 {
			off, notes = nil, append(notes, "spanning tree off on a port: not available on this switch; it stays on")
		}
		for _, n := range notes {
			a.logOnce("stp "+n, "not translated: %s", n)
		}
		a.syncEdges(openwrt.EdgePorts(cfg, a.layout, off))
	}
	if a.features.PortSecurity && a.cfg.Apply {
		var notes []string
		a.secured = openwrt.SecuredPorts(cfg, a.layout, a.cfg.Uplinks(), &notes)
		for _, n := range notes {
			a.logOnce("security "+n, "not translated: %s", n)
		}
	}
	if a.MED != nil {
		var notes []string
		med := map[string]lldp.MED{}
		for dev, v := range openwrt.MEDPorts(cfg, a.layout, &notes) {
			med[dev] = lldp.MED{VoiceVLAN: v.VLAN}
		}
		for _, n := range notes {
			a.logOnce("med "+n, "not translated: %s", n)
		}
		a.MED.SetMED(med)
	}
}

// syncAliases makes the ports' aliases (ifalias, what `ip link` shows) the controller's port names. The first call
// writes every port; later ones only the ports whose name changed. A port without a name gets an empty alias.
func (a *Agent) syncAliases(names map[string]string) {
	for _, dev := range a.layout.Netdevs() {
		if a.aliasesKnown && a.aliases[dev] == names[dev] {
			continue
		}
		if err := a.host.SetAlias(dev, names[dev]); err != nil {
			a.logOnce("alias "+dev, "%s: port name not set: %v", dev, err)
			continue
		}
		a.logOnce("alias "+dev, "")
	}
	a.aliases, a.aliasesKnown = names, true
}

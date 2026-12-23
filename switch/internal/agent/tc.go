package agent

import (
	"slices"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// tcRules is the mirror, storm control and egress rate rules of a system_cfg; what cannot be done is logged with the
// config's other notes.
func (a *Agent) tcRules(version, systemCfg string) []openwrt.TCRule {
	var notes []string
	rules := openwrt.TCRules(openwrt.ParseCfg(systemCfg), &notes)
	for _, n := range notes {
		a.logOnce("tc "+n, "config %s: not translated: %s", version, n)
	}
	return rules
}

// syncTC makes the ports' tc filters the given rules. The agent owns each port's clsact qdisc: it deletes it (and
// every filter on it) on the ports whose rules change, then adds the rules. On its first call it does not know what
// the ports have, so it clears all of them. A rule the chip refuses is logged and left out: every rule is skip_sw,
// so nothing falls back to the CPU.
func (a *Agent) syncTC(rules []openwrt.TCRule) {
	if a.tcKnown && slices.EqualFunc(rules, a.tcApplied, func(x, y openwrt.TCRule) bool {
		return x.Dev == y.Dev && x.Hook == y.Hook && slices.Equal(x.Args, y.Args)
	}) {
		return
	}
	devs := map[string]bool{}
	if !a.tcKnown {
		for _, d := range openwrt.Netdevs() {
			devs[d] = true
		}
	}
	for _, r := range append(slices.Clone(a.tcApplied), rules...) {
		devs[r.Dev] = true
	}
	for _, dev := range openwrt.Netdevs() { // port order, for a readable log
		if devs[dev] {
			_ = a.host.TC("qdisc", "del", "dev", dev, "clsact") // none there is no error worth logging
		}
	}
	var applied []openwrt.TCRule
	qdisc := map[string]bool{}
	for _, r := range rules {
		if !qdisc[r.Dev] {
			if err := a.host.TC("qdisc", "add", "dev", r.Dev, "clsact"); err != nil {
				a.log.Printf("tc: %v", err)
				continue
			}
			qdisc[r.Dev] = true
		}
		if err := a.host.TC(append([]string{"filter", "add", "dev", r.Dev, r.Hook}, r.Args...)...); err != nil {
			a.log.Printf("tc: %s %s %s refused: %v", r.Dev, r.Hook, strings.Join(r.Args, " "), err)
			continue
		}
		applied = append(applied, r)
	}
	a.tcApplied, a.tcKnown = applied, true
}

// syncAliases makes the ports' aliases (ifalias, what `ip link` shows) the controller's port names. The first call
// writes every port; later ones only the ports whose name changed. A port without a name gets an empty alias.
func (a *Agent) syncAliases(names map[string]string) {
	for _, dev := range openwrt.Netdevs() {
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

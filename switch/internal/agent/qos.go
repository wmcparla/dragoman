package agent

import (
	"slices"
	"strconv"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// dropQoS takes a port's QoS filters off again after the driver refused one: the rest would be another profile. They are the
// port's last rules (tcRules).
func (a *Agent) dropQoS(dev string, rules []openwrt.TCRule) {
	a.log.Printf("%s: ITS QOS PROFILE IS NOT APPLIED: the switch driver did not take all of it", dev)
	var prefs []int
	for _, r := range rules {
		if r.IsQoS() && !slices.Contains(prefs, r.Pref()) {
			prefs = append(prefs, r.Pref())
		}
	}
	for _, p := range prefs {
		_ = a.host.TC("filter", "del", "dev", dev, "ingress", "pref", strconv.Itoa(p)) // most of the last ones are not there
	}
}

// syncQueues has every port serve its queues strictly while any port has a QoS profile, and equally again after. It is every
// port, as what a profile puts in a queue can leave by any. The first time it does not know what the ports have.
func (a *Agent) syncQueues() {
	want := slices.ContainsFunc(a.tcApplied, func(r openwrt.TCRule) bool { return r.IsQoS() && !a.tcRefused[r.Dev] })
	if a.queuesKnown && a.strict == want {
		return
	}
	for _, dev := range a.layout.Netdevs() {
		if want {
			if err := a.host.TC(append([]string{"qdisc", "replace", "dev", dev}, openwrt.StrictQueues...)...); err != nil {
				a.logOnce("queues "+dev, "%s: its queues are not served in order: %v", dev, err)
				continue
			}
			if !a.ownQueues(dev, "offloaded") {
				a.logOnce("queues "+dev, "%s: its queues are not served in order: the switch driver did not take it", dev)
				continue
			}
		} else if a.queuesKnown || a.ownQueues(dev, "") {
			if err := a.host.TC("qdisc", "del", "dev", dev, "root"); err != nil {
				a.logOnce("queues "+dev, "%s: its queues are still served in order: %v", dev, err)
				continue
			}
		}
		a.logOnce("queues "+dev, "")
	}
	a.strict, a.queuesKnown = want, true
}

// ownQueues says whether a port has the agent's root qdisc, with word in its line.
func (a *Agent) ownQueues(dev, word string) bool {
	text, err := a.host.TCShow("qdisc", "show", "dev", dev, "root")
	return err == nil && slices.ContainsFunc(strings.Split(text, "\n"), func(l string) bool {
		return strings.HasPrefix(l, "qdisc ets "+openwrt.QoSHandle) && strings.Contains(l, word)
	})
}

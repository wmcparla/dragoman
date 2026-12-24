package agent

import (
	"os"
	"slices"
	"strings"
	"testing"
	"time"
)

func qosPush(t *testing.T, ports ...string) string {
	b, err := os.ReadFile("../../../tests/fixtures/system_cfg_l3_relay_acl_qos.txt")
	if err != nil {
		t.Fatal(err)
	}
	extra := []string{"switch.dhcp_snoop.status=disabled"}
	for _, l := range strings.Split(string(b), "\n") {
		if strings.HasPrefix(l, "switch.qos.") {
			extra = append(extra, l)
		}
	}
	for _, p := range ports {
		extra = append(extra, "switch.port."+p+".qos=1")
	}
	return fixture(t, "system_cfg_us24pro2_udm.txt", extra...)
}

func qosRig(t *testing.T, version string, cfg string) *rig {
	r := newRig(t, true, true)
	r.a.features.QoS = true
	step(t, r, version, cfg)
	return r
}

func step(t *testing.T, r *rig, version, cfg string) {
	r.ctl.queue(push(version, cfg))
	r.cycle(t)
	r.cycle(t)
	r.now = r.now.Add(settle)
	r.cycle(t)
}

// A profile on one port has every port serve its queues in order, and taking it off puts all of it back.
func TestQoSProfileOnAndOff(t *testing.T) {
	r := qosRig(t, "c1", qosPush(t, "9"))
	if n := countPrefix(r.host.tc, "filter add dev lan9 ingress protocol ip "); n != 6 {
		t.Errorf("%d IPv4 filters on lan9: %q", n, r.host.tc)
	}
	if len(r.host.roots) != 26 {
		t.Errorf("strict queues on %d ports", len(r.host.roots))
	}
	calls := len(r.host.tc)
	r.cycle(t)
	if len(r.host.tc) != calls {
		t.Errorf("set again: %q", r.host.tc[calls:])
	}
	step(t, r, "c2", qosPush(t))
	if len(r.host.roots) != 0 || countPrefix(r.host.tc[calls:], "qdisc del dev lan9 clsact") != 1 || countPrefix(r.host.tc[calls:], "filter add") != 0 {
		t.Errorf("not put back: %v %q", r.host.roots, r.host.tc[calls:])
	}
}

// Part of a profile is another profile: with one filter refused, the port's others go too, and its other rules stay.
func TestARefusedQoSFilterTakesTheProfileOff(t *testing.T) {
	r := newRig(t, true, true)
	r.a.features.QoS = true
	r.host.refuse = "0xb8/0xfc"
	step(t, r, "c1", strings.Replace(qosPush(t, "9"), "switch.dhcp_snoop.status=disabled", "switch.dhcp_snoop.status=enabled", 1))
	i := slices.IndexFunc(r.host.tc, func(s string) bool { return strings.Contains(s, "lan9") && strings.Contains(s, "0xb8/0xfc") })
	if i < 0 || !slices.Contains(r.host.tc[i:], "filter del dev lan9 ingress pref 48100") || len(r.host.roots) != 0 {
		t.Errorf("%q roots %v", r.host.tc[max(i, 0):], r.host.roots)
	}
	if slices.Contains(r.host.tc, "filter del dev lan9 ingress pref 48003") {
		t.Error("DHCP snooping went with it")
	}
	r.logged(t, "lan9: ITS QOS PROFILE IS NOT APPLIED")
}

// Strict queues that an earlier run of the agent left behind are taken off at the start; somebody else's qdisc is not.
func TestQueuesLeftBehind(t *testing.T) {
	r := newRig(t, true, true)
	r.host.roots = map[string]string{"lan3": "qdisc ets 5d1: root refcnt 2 offloaded bands 8\n", "lan4": "qdisc fq_codel 8001: root refcnt 2\n"}
	step(t, r, "c1", fixture(t, "system_cfg_us24pro2_udm.txt"))
	if _, ok := r.host.roots["lan3"]; ok || r.host.roots["lan4"] == "" {
		t.Errorf("%v", r.host.roots)
	}
}

func TestQoSIsRolledBack(t *testing.T) {
	r := qosRig(t, "c1", qosPush(t))
	r.ctl.queue(push("c2", qosPush(t, "24"))) // the uplink
	r.cycle(t)
	r.ctl.setStatus(503)
	r.cycle(t)
	if len(r.host.roots) != 26 {
		t.Fatalf("not applied: %v", r.host.roots)
	}
	r.now = r.now.Add(91 * time.Second)
	r.cycle(t)
	if len(r.host.roots) != 0 {
		t.Error("strict queues after the rollback")
	}
}

func TestQoSIsClaimedOnlyWhenOn(t *testing.T) {
	f := allFeatures
	if c := switchCaps(f); c["max_qos_profiles"] != nil || c["feature_caps"].(int)&8388608 != 0 {
		t.Errorf("%v", c)
	}
	f.QoS = true
	if c := switchCaps(f); c["max_qos_profiles"] != 8 || c["max_class_maps"] != 64 || c["feature_caps"].(int)&8388608 == 0 {
		t.Errorf("%v", c)
	}
}

package detect

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// The features' names, as the settings file has them.
const (
	Isolation      = "isolation"
	StormControl   = "storm_control"
	StormMulticast = "storm_multicast"
	StormUnicast   = "storm_unicast"
	QoS            = "qos"
	EgressLimit    = "egress_limit"
	Mirroring      = "mirroring"
	IGMPSnooping   = "igmp_snooping"
	Jumbo          = "jumbo"
	BlockedClients = "blocked_clients"
	DHCPSnooping   = "dhcp_snooping"
	LoopProtection = "loop_protection"
	PortSecurity   = "port_security"
	EdgePorts      = "edge_ports"
	PortSTP        = "port_stp"
	DHCPGuarding   = "dhcp_guarding"
	IGMPAdvanced   = "igmp_advanced"
	ACL            = "acl"
	MACACL         = "mac_acl"
	FlowControl    = "flow_control"
	LAG            = "lag"
	Routing        = "l3_routing"
	Dot1X          = "dot1x"
)

// Names is every feature, in the order they are printed.
var Names = []string{Isolation, StormControl, StormMulticast, StormUnicast, EgressLimit, Mirroring, BlockedClients, DHCPSnooping, LoopProtection, PortSecurity, Dot1X, ACL, MACACL, EdgePorts, IGMPSnooping, Jumbo, FlowControl, LAG, Routing, PortSTP, DHCPGuarding, IGMPAdvanced, QoS}

// Host is what the tests change on the switch, for the moment they take.
type Host interface {
	TC(args ...string) error
	TCShow(args ...string) (string, error)
	SetIsolated(netdev string, on bool) error
	SetLocked(netdev string, on bool) error
	Locked() (map[string]bool, error)
	TakesEdge() bool // ustpd has the port_config method
	TakesPortSTP() bool
}

// Result is what was found about one feature.
type Result struct {
	Name   string
	On     bool
	Tested bool // the driver was asked and gave an answer
	Why    string
}

// Request is one look at the switch's features.
type Request struct {
	Reader telemetry.Reader
	Layout openwrt.Layout
	Switch Switch
	Uplink string
	// Set is the settings that decide a feature: true or false. A feature that is not in it is found out.
	Set map[string]bool
	// Host runs the tests that add a rule to an unused port and take it away again; nil: nothing is tested.
	Host Host
	// OwnRules lets the tests take ports whose only tc rules are the agent's, which are lost: for the agent itself at its
	// start, before it sets its rules on every port. Never for a second process beside a running agent.
	OwnRules bool
	// StateDir keeps what a test found, so a restart with every port in use finds the same; "": not kept.
	StateDir string
}

// Features finds what the switch does. Accepting a rule is what is tested: that the chip then acts on it is not.
func Features(q Request) (openwrt.Features, []Result) {
	kernel := q.Reader.File("proc/sys/kernel/osrelease") + " " + q.Reader.File("proc/sys/kernel/version")
	board := q.Reader.File("tmp/sysinfo/board_name")
	known := loadKnown(q.StateDir, kernel, board)
	var tests map[string]Result
	results := make([]Result, 0, len(Names))
	for _, name := range Names {
		if name == LAG {
			results = append(results, q.lag())
			continue
		}
		if name == QoS {
			results = append(results, q.qos())
			continue
		}
		if name == Routing { // a setting alone does not decide it
			results = append(results, q.routing())
			continue
		}
		if on, ok := q.Set[name]; ok {
			results = append(results, Result{Name: name, On: on, Why: "set in the settings file"})
			continue
		}
		switch name {
		case IGMPSnooping:
			results = append(results, q.igmp())
		case EdgePorts:
			r := Result{Name: EdgePorts, Why: "ustpd has no port_config method"}
			if q.Host == nil {
				r.Why = "not tested"
			} else if q.Host.TakesEdge() {
				r.On, r.Why = true, "ustpd has the port_config method"
			}
			results = append(results, r)
		case PortSTP:
			r := Result{Name: PortSTP, Why: "ustpd cannot leave a port out"}
			if q.Host == nil {
				r.Why = "not tested"
			} else if q.Host.TakesPortSTP() {
				r.On, r.Why = true, "ustpd can leave a port out"
			}
			results = append(results, r)
		case IGMPAdvanced:
			results = append(results, Result{Name: name, Why: "only when set: UniFi then offers more than fast leave, and not all of it is done"})
		case DHCPGuarding:
			results = append(results, Result{Name: name, Why: "only when set: a driver that takes the rule may still lose the frames it hands over"})
		case Jumbo:
			results = append(results, q.jumbo())
		case FlowControl:
			results = append(results, Result{Name: name, Why: "only when set: off in UniFi then takes pause frames away from every port"})
		default:
			if !q.Switch.DSA {
				results = append(results, Result{Name: name, Why: "no switch chip"})
				continue
			}
			if slices.Contains(known, name) {
				results = append(results, Result{Name: name, On: true, Tested: true, Why: "accepted by the driver in an earlier test"})
				continue
			}
			if q.Host == nil {
				results = append(results, Result{Name: name, Why: "not tested"})
				continue
			}
			if tests == nil {
				tests = q.test(known)
			}
			results = append(results, tests[name])
		}
	}
	var f openwrt.Features
	var found []string
	for _, r := range results {
		switch r.Name {
		case Isolation:
			f.Isolation = r.On
		case StormControl:
			f.StormControl = r.On
		case StormMulticast:
			f.StormMulticast = r.On
		case StormUnicast:
			f.StormUnicast = r.On
		case QoS:
			f.QoS = r.On
		case EgressLimit:
			f.EgressLimit = r.On
		case Mirroring:
			f.Mirroring = r.On
		case IGMPSnooping:
			f.IGMPSnooping = r.On
		case Jumbo:
			f.Jumbo = r.On
		case BlockedClients:
			f.BlockedClients = r.On
		case DHCPSnooping:
			f.DHCPSnooping = r.On
		case LoopProtection:
			f.LoopProtection = r.On
		case PortSecurity:
			f.PortSecurity = r.On
		case EdgePorts:
			f.EdgePorts = r.On
		case PortSTP:
			f.PortSTP = r.On
		case DHCPGuarding:
			f.DHCPGuarding = r.On
		case IGMPAdvanced:
			f.IGMPAdvanced = r.On
		case ACL:
			f.ACL = r.On
		case MACACL:
			f.MACACL = r.On
		case FlowControl:
			f.FlowControl = r.On
		case LAG:
			f.LAG = r.On
		case Routing:
			f.Routing = r.On
		case Dot1X:
			f.Dot1X = r.On
		}
		if r.On && (r.Tested || tests[r.Name].On) {
			found = append(found, r.Name)
		}
	}
	if tests != nil {
		saveKnown(q.StateDir, kernel, board, append(found, known...))
	}
	return f, results
}

// lag is on only when set, and only with the kernel module: without it an aggregation's ports would be lost. That LACP gets
// from the chip to the kernel has not been seen on a switch yet, so it is not turned on by itself.
func (q Request) lag() Result {
	r := Result{Name: LAG, Why: "only when set: not proven on a switch chip yet"}
	if q.Set[LAG] {
		r.On, r.Why = true, "set in the settings file"
		if q.Reader.File("sys/module/bonding/refcnt") == "" && q.Reader.File("sys/class/net/bonding_masters") == "" {
			r.On, r.Why = false, "set, but the bonding module is not there (package kmod-bonding)"
		}
	}
	return r
}

// qos is on only when set, and then only if the driver takes such rules: one profile changes how every port serves its queues, so it
// is not turned on by itself.
func (q Request) qos() Result {
	r := Result{Name: QoS, Why: "only when set: a profile on one port changes the queues of all"}
	switch {
	case !q.Set[QoS]:
	case !q.Switch.DSA:
		r.Why = "no switch chip"
	case q.Host == nil:
		r.Why = "not tested"
	default:
		return q.testQoS()
	}
	return r
}

// testQoS asks the driver for one rule of each protocol a policy can have, and for strict queues, on a port without a link.
func (q Request) testQoS() Result {
	r := Result{Name: QoS, Tested: true}
	free, owned, why := q.freePorts()
	if len(free) == 0 {
		return Result{Name: QoS, On: true, Why: "set in the settings file; " + why}
	}
	dev := free[0]
	if owned[dev] {
		_ = q.Host.TC("qdisc", "del", "dev", dev, "clsact")
		_ = q.Host.TC("qdisc", "del", "dev", dev, "root")
	}
	if err := q.Host.TC("qdisc", "add", "dev", dev, "clsact"); err != nil {
		r.Why = reason(err)
		return r
	}
	defer func() { _ = q.Host.TC("qdisc", "del", "dev", dev, "clsact") }()
	for i, match := range [][]string{{"protocol", "ip", "flower", "skip_sw", "ip_proto", "udp", "ip_tos", "0xb8/0xfc", "dst_port", "0/0xffff"},
		{"protocol", "802.1Q", "flower", "skip_sw", "vlan_prio", "5"}} {
		args := []string{"filter", "add", "dev", dev, "ingress", "pref", []string{prefTestFirst, prefTest}[i]}
		if err := q.Host.TC(slices.Concat(args, match, []string{"action", "skbedit", "priority", "0"})...); err != nil {
			r.Why = reason(err)
			return r
		}
	}
	defer func() { _ = q.Host.TC("qdisc", "del", "dev", dev, "root") }()
	if err := q.Host.TC(append([]string{"qdisc", "replace", "dev", dev}, openwrt.StrictQueues...)...); err != nil {
		r.Why = "strict queues: " + reason(err)
		return r
	}
	if text, err := q.Host.TCShow("qdisc", "show", "dev", dev, "root"); err != nil || !strings.Contains(text, "offloaded") {
		r.Why = "the driver does not serve queues in order"
		return r
	}
	r.On, r.Why = true, "set, and the driver accepted test rules on "+dev
	return r
}

// jumbo reads the largest MTU the driver takes. UniFi's jumbo frame size is fixed, so less is no use.
func (q Request) jumbo() Result {
	r := Result{Name: Jumbo, On: q.Layout.MaxMTU >= openwrt.JumboMTU, Why: fmt.Sprintf("the driver takes an MTU up to %d", q.Layout.MaxMTU)}
	if q.Layout.MaxMTU == 0 {
		r.Why = "the largest MTU is not known"
	}
	return r
}

// mdbSince is when OpenWrt main got the RTL93xx driver's multicast callbacks (commit 8cf07bd664). RTL83xx had them
// before, but how long before is not checked, so all four families wait for the same date.
var mdbSince = time.Date(2026, 12, 22, 18, 30, 49, 0, time.UTC)

var reRelease = regexp.MustCompile(`DISTRIB_RELEASE='([^']*)'`)

// igmp decides on the age of the OpenWrt build: a driver that passes no groups to the chip gives no sign of it, and a
// test would need snooping turned on for the whole bridge. The kernel's build date is the date of the commit OpenWrt was
// built from.
func (q Request) igmp() Result {
	r := Result{Name: IGMPSnooping}
	release := ""
	if m := reRelease.FindStringSubmatch(q.Reader.File("etc/openwrt_release")); m != nil {
		release = m[1]
	}
	built, ok := kernelDate(q.Reader.File("proc/sys/kernel/version"))
	year, _ := strconv.Atoi(strings.SplitN(release, ".", 2)[0])
	switch {
	case !q.Switch.otto():
		r.Why = "not known for this switch"
	case year >= 27 || (release == "SNAPSHOT" && ok && !built.Before(mdbSince)):
		r.On, r.Why = true, "OpenWrt's driver passes multicast groups to the chip since 2026-12-22"
	default:
		r.Why = "this OpenWrt is older than 2026-12-22, or its age is not known"
	}
	return r
}

// kernelDate reads the build date at the end of "#0 SMP Wed Dec 23 17:40:34 2026" ("... UTC 2026" on some kernels).
func kernelDate(version string) (time.Time, bool) {
	f := strings.Fields(version)
	f = slices.DeleteFunc(f, func(w string) bool { return w == "UTC" })
	if len(f) < 5 {
		return time.Time{}, false
	}
	t, err := time.Parse("Mon Jan 2 15:04:05 2006", strings.Join(f[len(f)-5:], " "))
	return t, err == nil
}

// The filter preferences of the tests, apart from the agent's own (openwrt.TCRules).
const (
	prefTest      = "49099"
	prefTestFirst = "49098" // of a rule that has to be there before
)

// test asks the driver to take one rule of each kind, on ports with no link that carry no rule or limit of anybody's, and
// takes each away at once. skip_sw makes the kernel refuse a rule the driver does not take. No rule limits anything
// should the port get a link in between. Isolation is asked for the same way, by its bridge flag. known are the
// features that need no test.
func (q Request) test(known []string) map[string]Result {
	out := map[string]Result{}
	free, owned, why := q.freePorts()
	need := func(name string, ports int) bool {
		if slices.Contains(known, name) {
			return false
		}
		if len(free) < ports {
			out[name] = Result{Name: name, Why: why}
			return false
		}
		return true
	}
	rule := func(name, dev string, hooks []string, first []string, args ...string) {
		if owned[dev] {
			_ = q.Host.TC("qdisc", "del", "dev", dev, "clsact")
		}
		if err := q.Host.TC("qdisc", "add", "dev", dev, "clsact"); err != nil {
			out[name] = Result{Name: name, Why: reason(err)}
			return
		}
		defer func() { _ = q.Host.TC("qdisc", "del", "dev", dev, "clsact") }()
		if first != nil {
			if err := q.Host.TC(first...); err != nil {
				out[name] = Result{Name: name, Tested: true, Why: reason(err)}
				return
			}
		}
		for _, hook := range hooks {
			if err := q.Host.TC(append([]string{"filter", "add", "dev", dev, hook, "pref", prefTest}, args...)...); err != nil {
				out[name] = Result{Name: name, Tested: true, Why: reason(err)}
				return
			}
		}
		out[name] = Result{Name: name, On: true, Tested: true, Why: "the driver accepted a test rule on " + dev}
	}
	if need(StormControl, 1) {
		rule(StormControl, free[0], []string{"ingress"}, nil, "flower", "skip_sw", "dst_mac", "ff:ff:ff:ff:ff:ff", "action",
			"police", "pkts_rate", "1000000", "pkts_burst", "65535", "conform-exceed", "drop")
	}
	storm := func(match ...string) []string {
		return slices.Concat([]string{"flower", "skip_sw"}, match, []string{"action", "police", "pkts_rate", "1000000",
			"pkts_burst", "65535", "conform-exceed", "drop"})
	}
	if need(StormMulticast, 1) {
		dev := free[0] // the driver wants a broadcast limit ahead of it
		first := append([]string{"filter", "add", "dev", dev, "ingress", "pref", prefTestFirst}, storm("dst_mac", "ff:ff:ff:ff:ff:ff")...)
		rule(StormMulticast, dev, []string{"ingress"}, first, storm("dst_mac", "01:00:00:00:00:00/01:00:00:00:00:00")...)
	}
	if need(StormUnicast, 1) {
		rule(StormUnicast, free[0], []string{"ingress"}, nil, storm("dst_mac", "00:00:00:00:00:00/01:00:00:00:00:00", "l2_miss", "1")...)
	}
	if need(EgressLimit, 1) {
		rule(EgressLimit, free[0], []string{"egress"}, nil, "flower", "skip_sw", "action", "police", "rate", "10gbit", "burst",
			"64k", "conform-exceed", "drop")
	}
	if need(Mirroring, 2) {
		rule(Mirroring, free[0], []string{"ingress", "egress"}, nil, "matchall", "skip_sw", "action", "mirred", "egress",
			"mirror", "dev", free[1])
	}
	// The drops and the trap of openwrt.GuardRules, the first for a station that does not exist. The storm rule is gone again by now:
	// the driver takes no drop that could match a broadcast beside it.
	for _, r := range []struct {
		name string
		args []string
	}{
		{BlockedClients, []string{"flower", "skip_sw", "src_mac", "02:00:00:00:00:01", "action", "drop"}},
		{DHCPSnooping, []string{"protocol", "ip", "flower", "skip_sw", "ip_proto", "udp", "src_port", "67",
			"action", "drop"}},
		// Every key a rule can have; the port mask leaves one port, 0, which nobody uses.
		{ACL, []string{"protocol", "ip", "flower", "skip_sw", "ip_proto", "udp", "src_ip", "192.0.2.0/25", "dst_ip",
			"198.51.100.0/25", "src_port", "0/0xffff", "dst_port", "0/0xffff", "action", "drop"}},
		{LoopProtection, []string{"protocol", "0x9000", "flower", "skip_sw", "dst_mac", "cf:00:00:00:00:00", "action", "trap"}},
	} {
		if need(r.name, 1) {
			rule(r.name, free[0], []string{"ingress"}, nil, r.args...)
		}
	}
	// Both kinds of filter such a rule needs on a port with a native and tagged VLANs; OpenWrt's own driver does not take the second.
	if need(MACACL, 1) {
		dev := free[0]
		first := []string{"filter", "add", "dev", dev, "ingress", "pref", prefTestFirst, "protocol", "802.1Q", "flower", "skip_sw",
			"vlan_id", "0", "src_mac", "02:00:00:00:00:01", "action", "drop"}
		rule(MACACL, dev, []string{"ingress"}, first, "flower", "skip_sw", "num_of_vlans", "0", "src_mac", "02:00:00:00:00:01",
			"action", "drop")
	}
	if !slices.Contains(known, PortSecurity) || !slices.Contains(known, Dot1X) {
		r := q.testLock(free)
		out[PortSecurity] = r
		if r.Name = Dot1X; !r.Tested && slices.Contains(q.knownOnce(), Dot1X) {
			// Off would open every port 802.1X closes. If the driver does not take the lock any more, they stay closed.
			r.On, r.Why = true, "accepted by the driver before the last upgrade; "+r.Why
		}
		out[Dot1X] = r
	}
	if !slices.Contains(known, Isolation) {
		out[Isolation] = q.testIsolation(free, why)
	}
	return out
}

// testLock sets and clears the locked flag of a port without a link. The bridge asks the driver before it takes the flag.
// It takes one of the free ports, or, as tc rules are not in its way, any without a link: with DHCP snooping on, every port
// but the uplink has a rule. A port that is locked already is one the running agent secures, and is left alone.
func (q Request) testLock(free []string) Result {
	r := Result{Name: PortSecurity, Why: "not tested: no port without a link"}
	locked, err := q.Host.Locked()
	if err != nil {
		r.Why = "not tested: the ports' locks not read: " + reason(err)
		return r
	}
	ports := append(slices.Clone(free), q.Layout.Netdevs()...)
	i := slices.IndexFunc(ports, func(dev string) bool {
		return dev != q.Uplink && !locked[dev] && q.Reader.Exists("sys/class/net", dev, "brport") && q.Reader.File("sys/class/net", dev, "carrier") != "1"
	})
	if i < 0 {
		return r
	}
	dev := ports[i]
	r.Tested = true
	if err := q.Host.SetLocked(dev, true); err != nil {
		r.Why = reason(err)
		return r
	}
	if err := q.Host.SetLocked(dev, false); err != nil {
		r.Why = fmt.Sprintf("not cleared again on %s: %s", dev, reason(err))
		return r
	}
	r.On, r.Why = true, "the driver accepted a locked port on "+dev
	return r
}

// testIsolation sets and clears the isolated flag of a free bridge port. A kernel before 6.18, the one this was read in,
// may keep the flag to itself without telling the driver, so there an accepted flag says nothing.
func (q Request) testIsolation(free []string, why string) Result {
	r := Result{Name: Isolation, Why: why}
	var major, minor int
	if _, err := fmt.Sscanf(q.Reader.File("proc/sys/kernel/osrelease"), "%d.%d", &major, &minor); err != nil ||
		major < 6 || (major == 6 && minor < 18) {
		r.Why = "a kernel before 6.18 may not pass the setting to the driver"
		return r
	}
	for _, dev := range free {
		if q.Reader.File("sys/class/net", dev, "brport/isolated") != "0" {
			r.Why = "no unused bridge port to test on"
			continue
		}
		if err := q.Host.SetIsolated(dev, true); err != nil {
			return Result{Name: Isolation, Tested: true, Why: reason(err)}
		}
		if err := q.Host.SetIsolated(dev, false); err != nil {
			return Result{Name: Isolation, Tested: true, Why: fmt.Sprintf("not cleared again on %s: %s", dev, reason(err))}
		}
		return Result{Name: Isolation, On: true, Tested: true, Why: "the driver accepted the setting on " + dev}
	}
	return r
}

// plainQdisc is the queueing a port has when nobody set any up.
var plainQdisc = regexp.MustCompile(`^qdisc (noqueue|mq|fq_codel|pfifo_fast) `)

// freePorts is at most two ports to test on: no link, not the uplink, and nothing set up in tc, or if there are too few
// of those and OwnRules is set, nothing but the agent's own rules (owned): with DHCP snooping on, UniFi's default, every
// port but the uplink has one. why says why there is none.
func (q Request) freePorts() (free []string, owned map[string]bool, why string) {
	var ours []string
	owned = map[string]bool{}
	for _, dev := range q.Layout.Netdevs() {
		if dev == q.Uplink || q.Reader.File("sys/class/net", dev, "carrier") == "1" {
			continue
		}
		text, err := q.Host.TCShow("qdisc", "show", "dev", dev)
		if err != nil {
			return nil, nil, reason(err)
		}
		if !slices.ContainsFunc(strings.Split(strings.TrimSpace(text), "\n"), func(l string) bool {
			return l != "" && !plainQdisc.MatchString(l)
		}) {
			free = append(free, dev)
		} else if q.OwnRules && q.onlyOwnRules(dev, text) {
			ours = append(ours, dev)
		}
		if len(free) == 2 {
			break
		}
	}
	for _, dev := range ours {
		if len(free) < 2 {
			free, owned[dev] = append(free, dev), true
		}
	}
	return free, owned, "not tested: too few ports without a link and without tc rules"
}

var reFilterPref = regexp.MustCompile(`(?m)^filter .*?\bpref (\d+) `)

// onlyOwnRules says whether a port has nothing in tc but a clsact qdisc with the agent's filters, or a test's that was cut
// short. qdiscs is what tc shows of its qdiscs.
func (q Request) onlyOwnRules(dev, qdiscs string) bool {
	for _, l := range strings.Split(strings.TrimSpace(qdiscs), "\n") {
		if !plainQdisc.MatchString(l) && !strings.HasPrefix(l, "qdisc clsact ") && !strings.HasPrefix(l, "qdisc ets "+openwrt.QoSHandle) {
			return false
		}
	}
	for _, hook := range []string{"ingress", "egress"} {
		text, err := q.Host.TCShow("filter", "show", "dev", dev, hook)
		if err != nil {
			return false
		}
		prefs := reFilterPref.FindAllStringSubmatch(text, -1)
		if len(prefs) == 0 && strings.TrimSpace(text) != "" {
			return false // not read as filters: not ours to take
		}
		for _, m := range prefs {
			if n, err := strconv.Atoi(m[1]); err != nil || !(openwrt.OwnPref(n) || m[1] == prefTest || m[1] == prefTestFirst) {
				return false
			}
		}
	}
	return true
}

// reason is an error on one line.
func reason(err error) string {
	text := strings.Join(strings.Fields(err.Error()), " ")
	if strings.Contains(text, "executable file not found") {
		return "the tc command is not installed"
	}
	return "refused: " + text
}

// featureFile is the positive answers of earlier tests. A refusal is not kept: a missing package may be added later.
const featureFile = "features.json"

type knownFeatures struct {
	Kernel   string   `json:"kernel"`
	Board    string   `json:"board"`
	Accepted []string `json:"accepted"`
}

func loadKnown(dir, kernel, board string) []string {
	if dir == "" {
		return nil
	}
	b, err := os.ReadFile(filepath.Join(dir, featureFile))
	var k knownFeatures
	if err != nil || json.Unmarshal(b, &k) != nil || k.Kernel != kernel || k.Board != board {
		return nil // another kernel, another driver: test again
	}
	return k.Accepted
}

// knownOnce is what the last test found, on whatever kernel.
func (q Request) knownOnce() []string {
	var k knownFeatures
	if b, err := os.ReadFile(filepath.Join(q.StateDir, featureFile)); q.StateDir == "" || err != nil || json.Unmarshal(b, &k) != nil {
		return nil
	}
	return k.Accepted
}

func saveKnown(dir, kernel, board string, accepted []string) {
	if dir == "" {
		return
	}
	slices.Sort(accepted)
	accepted = slices.Compact(accepted)
	b, _ := json.Marshal(knownFeatures{Kernel: kernel, Board: board, Accepted: accepted})
	path := filepath.Join(dir, featureFile)
	if old, err := os.ReadFile(path); err == nil && string(old) == string(b) {
		return
	}
	// Losing it costs a test at the next start, so a failure is not worth stopping for.
	if os.WriteFile(path+".tmp", b, 0o600) == nil {
		_ = os.Rename(path+".tmp", path)
	}
}

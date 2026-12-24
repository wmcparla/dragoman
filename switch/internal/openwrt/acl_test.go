package openwrt

import (
	"fmt"
	"math/rand"
	"net/netip"
	"os"
	"slices"
	"strings"
	"testing"
)

// packet is what a rule can look at.
type packet struct {
	proto        string
	src, dst     netip.Addr
	sport, dport int
}

func (b aclBox) has(p packet) bool {
	return (b.proto == "" || b.proto == p.proto) && b.src.Contains(p.src) && b.dst.Contains(p.dst) &&
		uint16(p.sport)&b.sport.mask() == b.sport.Port && uint16(p.dport)&b.dport.mask() == b.dport.Port
}

// passes is what the list means: the first rule that matches decides, and none is a pass. It reads the keys itself, so it
// shares nothing with the translation.
func passes(rules []ACLRule, p packet) bool {
	for _, r := range rules {
		if t := r.Keys["type"]; t != "ip" && t != p.proto {
			continue
		}
		ok := true
		for _, s := range []struct {
			key  string
			ip   netip.Addr
			port int
		}{{"src", p.src, p.sport}, {"dst", p.dst, p.dport}} {
			if v := r.Keys[s.key+".ip"]; v != "any" && !netip.MustParsePrefix(v).Contains(s.ip) {
				ok = false
			}
			from, to := 0, 65535
			if v := r.Keys[s.key+".port"]; v != "" {
				fmt.Sscan(v, &from)
				to = from
			} else if v := r.Keys[s.key+".port_range"]; v != "" && v != "1-65535" {
				fmt.Sscanf(v, "%d-%d", &from, &to)
			}
			ok = ok && s.port >= from && s.port <= to
		}
		if ok {
			return r.Keys["action"] == "permit"
		}
	}
	return true
}

// Random lists over a few addresses and ports, so rules overlap often: the filters must block exactly what the list does,
// but for the protocols the chip cannot name, which may pass and never be blocked wrongly.
func TestACLMeansTheSameAsTheList(t *testing.T) {
	rnd := rand.New(rand.NewSource(1))
	pick := func(from ...string) string { return from[rnd.Intn(len(from))] }
	ip := func() string {
		return pick("any", "10.0.0.0/8", "10.0.0.0/24", "10.0.0.1/24", "10.0.0.128/25", "10.0.0.7/32", "10.0.1.0/24", "192.0.2.9/32")
	}
	addrs := []string{"10.0.0.7", "10.0.0.6", "10.0.0.200", "10.0.1.1", "10.9.9.9", "192.0.2.9", "192.0.2.8"}
	ports := []int{1, 52, 53, 54, 443, 1000, 1023, 1024, 1999, 2000, 2001, 65535}
	blocked, lost := 0, 0
	for n := range 1500 {
		var rules []ACLRule
		for i := range 1 + rnd.Intn(6) {
			k := map[string]string{"action": pick("permit", "deny"), "type": pick("ip", "tcp", "udp"), "src.ip": ip(), "dst.ip": ip()}
			if k["type"] != "ip" {
				for _, s := range []string{"src", "dst"} {
					switch rnd.Intn(4) {
					case 0:
						k[s+".port"] = pick("53", "443", "1", "65535")
					case 1:
						k[s+".port_range"] = pick("1000-2000", "53-54", "1024-65535")
					default:
						k[s+".port_range"] = "1-65535"
					}
				}
			}
			rules = append(rules, ACLRule{Index: i + 1, Keys: k})
		}
		boxes, whole, err := blockedBoxes(rules, nil)
		if err != nil {
			t.Fatal(err)
		}
		for range 300 {
			p := packet{pick("tcp", "udp", "icmp", "igmp", "esp"), netip.MustParseAddr(pick(addrs...)), netip.MustParseAddr(pick(addrs...)), 0, 0}
			if p.proto == "tcp" || p.proto == "udp" {
				p.sport, p.dport = ports[rnd.Intn(len(ports))], ports[rnd.Intn(len(ports))]
			}
			want := !passes(rules, p)
			got := slices.ContainsFunc(boxes, func(b aclBox) bool { return b.has(p) })
			if want {
				blocked++
			}
			if want && !got && p.proto == "esp" && !whole {
				lost++
				continue
			}
			if got != want {
				t.Fatalf("list %d: %v blocked %v, want %v\n%v\n%v", n, p, got, want, rules, boxes)
			}
		}
	}
	if blocked < 10000 || lost == 0 {
		t.Errorf("the lists block too little to prove anything: %d blocked, %d not named", blocked, lost)
	}
}

func TestPortSpans(t *testing.T) {
	for _, r := range [][2]int{{1, 65535}, {0, 65535}, {1000, 2000}, {443, 443}, {65535, 65535}, {1024, 65535}} {
		n := 0
		for p := range 65536 {
			in := 0
			for _, s := range portSpans(r[0], r[1]) {
				if uint16(p)&s.mask() == s.Port {
					in++
				}
			}
			if in > 1 || (in == 1) != (p >= r[0] && p <= r[1]) {
				t.Fatalf("%v: port %d is in %d spans", r, p, in)
			}
			n += in
		}
		if n != r[1]-r[0]+1 {
			t.Errorf("%v: %d ports", r, n)
		}
	}
}

func aclCfg(t *testing.T, rules ...string) Cfg {
	t.Helper()
	var lines []string
	for i, r := range rules { // action type src sport dst dport, - for any port
		f := strings.Fields(r)
		k := fmt.Sprintf("switch.acl.ip.%d.", i+1)
		lines = append(lines, k+"name=r"+fmt.Sprint(i+1), k+"action="+f[0], k+"type="+f[1], k+"src.ip="+f[2], k+"dst.ip="+f[4])
		if f[3] != "-" {
			lines = append(lines, k+"src.port="+f[3])
		}
		if f[5] != "-" {
			lines = append(lines, k+"dst.port="+f[5])
		}
	}
	return udm(t, lines...)
}

func on(rules []TCRule, dev string) []string {
	var out []string
	for _, r := range rules {
		if r.Dev == dev {
			out = append(out, r.Hook+" "+strings.Join(r.Args, " "))
		}
	}
	return out
}

func TestACLRules(t *testing.T) {
	path := Path{netip.MustParseAddr("192.0.2.1"), netip.MustParseAddr("192.0.2.2")}
	var notes []string
	got := ACLRules(aclCfg(t, "deny udp any - 198.51.100.7/32 53", "deny tcp 203.0.113.1/24 5353 any -"), first, []string{"lan26"}, path, &notes)
	want := []string{
		"ingress protocol ip pref 48004 flower skip_sw ip_proto udp dst_ip 198.51.100.7/32 dst_port 53 action drop",
		"ingress protocol ip pref 48004 flower skip_sw ip_proto tcp src_ip 203.0.113.0/24 src_port 5353 action drop",
	}
	if !slices.Equal(on(got, "lan1"), want) || !slices.Equal(on(got, "lan26"), want) || len(got) != 2*first.NumPorts() || len(notes) != 0 {
		t.Fatalf("got %q notes %q", on(got, "lan1"), notes)
	}
	if none := ACLRules(udm(t), first, nil, path, &notes); none != nil || len(notes) != 0 {
		t.Errorf("no ACL: %v %q", none, notes)
	}
}

// Whatever the list says, the controller's answers reach the switch through its uplink.
func TestACLKeepsTheController(t *testing.T) {
	path := Path{netip.MustParseAddr("192.0.2.1"), netip.MustParseAddr("192.0.2.2")}
	keep := packet{"tcp", path.Controller, path.Switch, 8080, 40000}
	for _, rule := range []string{"deny ip any - any -", "deny tcp any - 192.0.2.0/24 -", "deny ip 192.0.2.1/32 - any -"} {
		cfg := aclCfg(t, rule)
		up, _, _ := blockedBoxes(cfg.ACL, []aclBox{{src: netip.PrefixFrom(path.Controller, 32), dst: netip.PrefixFrom(path.Switch, 32)}})
		all, _, _ := blockedBoxes(cfg.ACL, nil)
		has := func(boxes []aclBox, p packet) bool {
			return slices.ContainsFunc(boxes, func(b aclBox) bool { return b.has(p) })
		}
		other := keep
		other.dst = netip.MustParseAddr("192.0.2.3")
		if !has(all, keep) || has(up, keep) || !has(up, other) {
			t.Errorf("%s: %v", rule, up)
		}
		var notes []string
		rules := ACLRules(cfg, first, []string{"lan26"}, path, &notes)
		if len(on(rules, "lan26")) <= len(on(rules, "lan1")) || len(notes) != 0 {
			t.Errorf("%s: uplink %q notes %q", rule, on(rules, "lan26"), notes)
		}
	}
}

// A list that cannot be done whole is not done at all, and says so.
func TestACLNotPossible(t *testing.T) {
	var many []string
	for i := range 40 {
		many = append(many, fmt.Sprintf("permit tcp 10.0.%d.1/32 - 10.1.%d.1/32 443", i, i))
	}
	for _, c := range [][]string{append(many, "deny ip any - any -"), {"deny gre any - any -"}, {"drop ip any - any -"},
		{"deny tcp any 0 any -"}, {"deny tcp any - any 70000"}, {"deny ip any - any 53"}, {"deny ip 2001:db8::/32 - any -"},
		{"deny ip any - any -", "deny ip nonsense - any -"}} {
		var notes []string
		if got := ACLRules(aclCfg(t, c...), first, nil, Path{}, &notes); got != nil || len(notes) != 1 ||
			!strings.HasPrefix(notes[0], "NO ACL RULE IS APPLIED: ") {
			t.Errorf("%q: %d rules, notes %q", c[len(c)-1], len(got), notes)
		}
	}
	var notes []string
	if got := ACLRules(aclCfg(t, "permit tcp any - any 443", "deny ip any - any -"), first, nil, Path{}, &notes); len(got) == 0 ||
		len(notes) != 1 || !strings.Contains(notes[0], "other IP protocols pass") {
		t.Errorf("%d rules, notes %q", len(got), notes)
	}
	cfg := aclCfg(t, "deny ip any - any -").Limit(Features{}, &notes)
	if len(cfg.ACL) != 0 || !slices.Contains(notes, "NO ACL RULE IS APPLIED: not available on this switch") {
		t.Errorf("without the feature: %v %q", cfg.ACL, notes)
	}
}

// The chip takes no filter that could match a broadcast on a port whose broadcasts it limits.
func TestACLBesideStormControl(t *testing.T) {
	cfg := aclCfg(t, "deny ip any - 198.51.100.0/24 -")
	cfg.Ports[3].Keys["stormctrl.status"], cfg.Ports[3].Keys["stormctrl.bcast"] = "enabled", "100"
	cfg.Ports[4].Keys["opmode"], cfg.Ports[4].Keys["mirror_port"] = "mirror", "5"
	var notes []string
	got := ACLRules(cfg, first, nil, Path{}, &notes)
	if r := on(got, "lan3"); len(r) != 1 || !strings.Contains(r[0], "dst_mac "+notGroup) || len(notes) != 1 {
		t.Errorf("%q notes %q", r, notes)
	}
	if r := on(got, "lan4"); len(r) != 0 {
		t.Errorf("a mirror destination has %q", r)
	}
}

func TestFlowControl(t *testing.T) {
	extra := []string{"switch.port.1.flowctrl=enabled", "switch.port.25.flowctrl=enabled", "switch.port.3.flowctrl=enabled",
		"switch.port.3.autoneg=disabled", "switch.port.3.speed=1000", "switch.port.3.duplex=enabled"}
	cfg := udm(t, extra...)
	if batch, _ := render(t, cfg); strings.Contains(batch, "pause") {
		t.Error("pause frames set without the feature")
	}
	cfg.FlowControl = true
	batch, _ := render(t, cfg)
	for port, want := range map[string][]string{
		"lan1":  {"pause='1'", "asym_pause='0'"}, // offered to the other end
		"lan2":  {"pause='0'", "asym_pause='0'"}, // off is written: a port uses them by itself
		"lan3":  {"rxpause='1'", "txpause='1'"},  // forced speed: nothing is negotiated
		"lan25": {"rxpause='1'", "txpause='1'"},  // a cage
		"lan26": {"rxpause='0'", "txpause='0'"},
	} {
		var got []string
		for _, l := range section(batch, port) {
			if _, o, _ := strings.Cut(l, "unifi_"+port+"."); strings.Contains(o, "pause") {
				got = append(got, o)
			}
		}
		if !slices.Equal(got, want) {
			t.Errorf("%s: %q", port, got)
		}
	}
	var notes []string
	if cfg.Limit(Features{}, &notes); !slices.Contains(notes, "port 1: flow control (set feature flow_control) not available on this switch") {
		t.Errorf("notes %q", notes)
	}
}

// The rules as a controller sent them (Network 10.6.109): a list with an allow rule between block rules.
func TestACLFromAController(t *testing.T) {
	b, err := os.ReadFile("../../../tests/fixtures/system_cfg_l3_relay_acl_qos.txt")
	if err != nil {
		t.Fatal(err)
	}
	cfg := ParseCfg(string(b))
	var notes []string
	rules := on(ACLRules(cfg, first, nil, Path{}, &notes), "lan1")
	if len(cfg.ACL) != 11 || len(rules) < 10 || len(notes) != 0 {
		t.Fatalf("%d rules, %d filters on a port, notes %q", len(cfg.ACL), len(rules), notes)
	}
	if want := "ingress protocol ip pref 48004 flower skip_sw ip_proto tcp src_ip 203.0.113.0/24 dst_ip 198.51.100.0/24 dst_port 443 action drop"; rules[0] != want {
		t.Errorf("first %q", rules[0])
	}
}

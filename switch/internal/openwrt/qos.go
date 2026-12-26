package openwrt

import (
	"cmp"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strconv"
)

// QoS profiles (docs/switch.md, "QoS profiles"). A port's profile is an ordered list of policies: which frames, and the
// queue they leave by. A policy becomes flower filters that set the frame's priority, on what the port takes in; the chip
// serves priority n from queue n on every port.

const (
	// MaxQoSProfiles and MaxQoSPolicies are what is claimed as max_qos_profiles and max_class_maps.
	MaxQoSProfiles = 8
	MaxQoSPolicies = 64
	// The preferences of the filters, two for a policy, as tc wants another for IPv6 than for IPv4. They come after the
	// drops: a frame that is dropped needs no queue.
	prefQoS     = 48100
	prefQoSLast = prefQoS + 2*MaxQoSPolicies - 1
	// The filters the RTL930x driver has room for: three blocks of its table, a port's in one of them.
	maxQoSFilters  = 384
	maxQoSPortRows = 128
)

// QoSProfile is switch.qos.<id>.*, policies by K.
type QoSProfile struct {
	Mode     string
	Policies []QoSPolicy
}

// QoSPolicy is one policy.K: match.* and mark.* without the prefixes.
type QoSPolicy struct {
	K           int
	Match, Mark map[string]string
}

var (
	reQoSMode   = regexp.MustCompile(`^switch\.qos\.(\d+)\.mode$`)
	reQoSPolicy = regexp.MustCompile(`^switch\.qos\.(\d+)\.policy\.(\d+)\.(match|mark)\.(\w+)$`)
)

func parseQoS(kv map[string]string) map[string]QoSProfile {
	if kv["switch.qos.status"] != "true" {
		return nil
	}
	out := map[string]QoSProfile{}
	policies := map[string]map[int]*QoSPolicy{}
	for k, v := range kv {
		if m := reQoSMode.FindStringSubmatch(k); m != nil {
			p := out[m[1]]
			p.Mode = v
			out[m[1]] = p
		}
		if m := reQoSPolicy.FindStringSubmatch(k); m != nil {
			n, _ := strconv.Atoi(m[2])
			if policies[m[1]] == nil {
				policies[m[1]] = map[int]*QoSPolicy{}
			}
			p := policies[m[1]][n]
			if p == nil {
				p = &QoSPolicy{K: n, Match: map[string]string{}, Mark: map[string]string{}}
				policies[m[1]][n] = p
			}
			if m[3] == "match" {
				p.Match[m[4]] = v
			} else {
				p.Mark[m[4]] = v
			}
		}
	}
	for id, list := range policies {
		p := out[id]
		for _, k := range slices.Sorted(maps.Keys(list)) {
			p.Policies = append(p.Policies, *list[k])
		}
		out[id] = p
	}
	return out
}

// number is a match or mark value from 0 to limit.
func number(m map[string]string, key string, limit int) (n int, ok bool, err error) {
	raw, ok := m[key]
	if !ok {
		return 0, false, nil
	}
	if n, err = strconv.Atoi(raw); err != nil || n < 0 || n > limit {
		return 0, false, fmt.Errorf("%s %q", key, raw)
	}
	return n, true, nil
}

// filters is the flower filters of one policy, without their preference: what it matches, for IPv4 and IPv6 where it is
// about IP, then the queue. dports are its destination ports and those of the policies after it that differ in nothing else.
func (p QoSPolicy) filters(dports []portSpan) ([][]string, error) {
	known := func(m map[string]string, keys ...string) error {
		for _, k := range slices.Sorted(maps.Keys(m)) {
			if !slices.Contains(keys, k) {
				return fmt.Errorf("%s not known", k)
			}
		}
		return nil
	}
	if err := cmp.Or(known(p.Match, "dscp", "cos", "precedence", "protocol", "srcl4port", "dstl4port"),
		known(p.Mark, "dscp", "cos", "precedence", "queue")); err != nil {
		return nil, err
	}
	queue, ok, err := number(p.Mark, "queue", 7)
	if err != nil || !ok {
		return nil, cmp.Or(err, fmt.Errorf("no queue"))
	}
	val := map[string]int{}
	for key, limit := range map[string]int{"dscp": 63, "cos": 7, "precedence": 7} {
		n, has, err := number(p.Match, key, limit)
		if err != nil {
			return nil, err
		}
		if has {
			val[key] = n
		}
		// The chip can write a mark into a frame, but how is not known. A mark the frame has already needs no writing.
		to, marks, err := number(p.Mark, key, limit)
		if err != nil {
			return nil, err
		}
		if marks && (!has || to != n) {
			return nil, fmt.Errorf("marking %s %d is not possible, only choosing a queue", key, to)
		}
	}
	if len(val) > 1 {
		return nil, fmt.Errorf("more than one of dscp, cos and precedence")
	}
	proto, hasProto, err := number(p.Match, "protocol", 255)
	if err != nil {
		return nil, err
	}
	families := []string{"ip", "ipv6"}
	var l4 []string
	if hasProto {
		switch proto {
		case 6:
			l4 = []string{"ip_proto", "tcp"}
		case 17:
			l4 = []string{"ip_proto", "udp"}
		case 1:
			l4, families = []string{"ip_proto", "icmp"}, families[:1]
		case 2:
			l4, families = []string{"ip_proto", "2"}, families[:1]
		default:
			return nil, fmt.Errorf("IP protocol %d: the chip knows TCP, UDP, ICMP and IGMP", proto)
		}
	}
	src, hasSrc, err := number(p.Match, "srcl4port", 65535)
	if err != nil {
		return nil, err
	}
	if (hasSrc || len(dports) > 0) && proto != 6 && proto != 17 {
		return nil, fmt.Errorf("a port without TCP or UDP")
	}
	if hasSrc {
		l4 = append(l4, "src_port", strconv.Itoa(src))
	}
	var tos []string
	if n, ok := val["dscp"]; ok {
		tos = []string{"ip_tos", fmt.Sprintf("%#02x/0xfc", n<<2)}
	}
	if n, ok := val["precedence"]; ok { // of the IPv4 header
		tos, families = []string{"ip_tos", fmt.Sprintf("%#02x/0xe0", n<<5)}, families[:1]
	}
	action := []string{"action", "skbedit", "priority", strconv.Itoa(queue)}
	if len(dports) == 0 {
		dports = []portSpan{{}}
	}
	var out [][]string
	add := func(proto string, match ...string) {
		for _, d := range dports {
			args := append([]string{"protocol", proto}, "flower", "skip_sw")
			args = append(args, match...)
			if d.Len > 0 {
				args = append(args, "dst_port", d.String())
			}
			out = append(out, append(args, action...))
		}
	}
	cos, hasCoS := val["cos"]
	tag := []string{"vlan_prio", strconv.Itoa(cos)}
	switch ip := hasProto || tos != nil; {
	case hasCoS && !ip:
		add("802.1Q", tag...)
	case !ip:
		add("all")
	default:
		for _, f := range families {
			match := slices.Concat(l4, tos)
			if hasCoS {
				add("802.1Q", slices.Concat(tag, []string{"vlan_ethtype", f}, match)...)
			} else {
				add(f, match...)
			}
		}
	}
	return out, nil
}

// compile is a profile's filters in order, each with its preference. Policies in a row that differ only in the
// destination port share one, and neighbouring ports a filter.
func (q QoSProfile) compile() ([][]string, error) {
	var out [][]string
	pref := prefQoS
	for i := 0; i < len(q.Policies); {
		p := q.Policies[i]
		ports := map[int]bool{}
		next := i
		for ; next < len(q.Policies) && q.Policies[next].sameButPort(p); next++ {
			n, has, err := number(q.Policies[next].Match, "dstl4port", 65535)
			if err != nil {
				return nil, fmt.Errorf("policy %d: %w", q.Policies[next].K, err)
			}
			if !has {
				break
			}
			ports[n] = true
		}
		next = max(next, i+1)
		filters, err := p.filters(spansOf(slices.Sorted(maps.Keys(ports))))
		if err != nil {
			return nil, fmt.Errorf("policy %d: %w", p.K, err)
		}
		if pref > prefQoSLast {
			return nil, fmt.Errorf("more than %d policies", MaxQoSPolicies)
		}
		for _, f := range filters {
			n := pref
			if f[1] == "ipv6" {
				n++
			}
			out = append(out, slices.Concat(f[:2], []string{"pref", strconv.Itoa(n)}, f[2:]))
		}
		pref += 2
		i = next
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("no policies")
	}
	return out, nil
}

func (p QoSPolicy) sameButPort(o QoSPolicy) bool {
	strip := func(m map[string]string) map[string]string {
		m = maps.Clone(m)
		delete(m, "dstl4port")
		return m
	}
	return maps.Equal(strip(p.Match), strip(o.Match)) && maps.Equal(p.Mark, o.Mark)
}

// spansOf is sorted ports as spans.
func spansOf(ports []int) []portSpan {
	var out []portSpan
	for i := 0; i < len(ports); {
		j := i
		for j+1 < len(ports) && ports[j+1] == ports[j]+1 {
			j++
		}
		out = append(out, portSpans(ports[i], ports[j])...)
		i = j + 1
	}
	return out
}

// QoSRules is the filters of the ports' profiles (switch.port.N.qos=<id>). A profile that cannot be done whole is not done
// at all, and neither is any if they do not fit together.
//
// A port with storm control gets none: tc takes one filter for a frame, so one that sets the priority would exempt it from
// the limit, or the other way round, and the driver refuses the pair.
func QoSRules(cfg Cfg, l Layout, notes *[]string) []TCRule {
	var out []TCRule
	compiled := map[string][][]string{}
	failed := map[string]bool{}
	storms := map[string]bool{}
	for _, r := range TCRules(cfg, l, new([]string)) {
		if p := r.Pref(); p == prefStorm || p == prefStormMcast || p == prefStormUcast {
			storms[r.Dev] = true
		}
	}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		id := p.Keys["qos"]
		if id == "" || cfg.QoS == nil || p.Keys["opmode"] == "mirror" {
			continue
		}
		if _, ok := compiled[id]; !ok && !failed[id] {
			filters, err := cfg.QoS[id].compile()
			if err == nil && len(filters) > maxQoSPortRows {
				err = fmt.Errorf("%d filters, more than the %d a port has room for", len(filters), maxQoSPortRows)
			}
			if err != nil {
				failed[id] = true
				*notes = append(*notes, fmt.Sprintf("QOS PROFILE %s (%s) IS NOT APPLIED: %v", id, cfg.QoS[id].Mode, err))
			} else {
				compiled[id] = filters
			}
		}
		if failed[id] {
			continue
		}
		if storms[l.Netdev(idx)] {
			*notes = append(*notes, fmt.Sprintf("port %d: its QoS profile is not applied: not possible with storm control on the port", idx))
			continue
		}
		for _, f := range compiled[id] {
			out = append(out, TCRule{Dev: l.Netdev(idx), Hook: "ingress", Args: slices.Clone(f)})
		}
	}
	if len(out) > maxQoSFilters {
		*notes = append(*notes, fmt.Sprintf("NO QOS PROFILE IS APPLIED: together they come to %d filters, and the chip has room for %d; "+
			"fewer ports with a profile, or fewer policies", len(out), maxQoSFilters))
		return nil
	}
	return out
}

// Pref is the rule's preference, 0 if it has none.
func (r TCRule) Pref() int {
	if i := slices.Index(r.Args, "pref"); i >= 0 && i+1 < len(r.Args) {
		n, _ := strconv.Atoi(r.Args[i+1])
		return n
	}
	return 0
}

// IsQoS says whether the rule is of a port's QoS profile.
func (r TCRule) IsQoS() bool { return r.Pref() >= prefQoS && r.Pref() <= prefQoSLast }

// QoSHandle is the qdisc handle of StrictQueues, by which the agent knows its own.
const QoSHandle = "5d1:"

// StrictQueues is the arguments, after "tc qdisc replace dev X", that have the chip serve a port's queues strictly, 7 first.
// It is the one mapping the driver takes: priority n in queue n.
var StrictQueues = []string{"root", "handle", QoSHandle, "ets", "bands", "8", "strict", "8", "priomap", "7", "6", "5", "4", "3", "2", "1", "0"}

// chipFilters is the filters the RTL930x driver takes on what the ports receive: 8 blocks of 128 of the chip's 2048.
const chipFilters = 1024

// FitChip takes an ACL off if all rules together do not fit in the chip: part of a list blocks or passes something else than
// was asked for, and the other rules are guards. QoS filters count whole blocks: they share none with other rules, and the driver
// starts a new one for each port while it has one. The MAC list goes first: its filters have room in the first four blocks only,
// which QoS filters do not use and all others may.
func FitChip(rules []TCRule, notes *[]string) []TCRule {
	other, acl, mac, qos := 0, 0, 0, map[string]bool{}
	for _, r := range rules {
		switch {
		case r.Hook != "ingress" || r.Pref() >= prefMirrorIn: // the port's own limiters, not the table's
		case r.IsQoS():
			qos[r.Dev] = true
		case r.Pref() == prefACL:
			acl++
		case r.isMACACL():
			mac++
		default:
			other++
		}
	}
	if room := max(macFilters-other-acl, 0); mac > room {
		*notes = append(*notes, fmt.Sprintf("NO MAC ACL RULE IS APPLIED: the list comes to %d filters on the ports, and the chip has "+
			"room for %d beside the blocked clients, guards and IPv4 ACL rules", mac, room))
		rules, mac = slices.DeleteFunc(slices.Clone(rules), TCRule.isMACACL), 0
	}
	if room := max(chipFilters-other-mac-min(len(qos)*maxQoSPortRows, maxQoSFilters), 0); acl > room {
		*notes = append(*notes, fmt.Sprintf("NO ACL RULE IS APPLIED: the list comes to %d filters on the ports, and the chip has room for %d "+
			"beside the blocked clients, guards and QoS profiles", acl, room))
		rules = slices.DeleteFunc(slices.Clone(rules), func(r TCRule) bool { return r.Pref() == prefACL })
	}
	return rules
}

func (r TCRule) isMACACL() bool { return r.Pref() == prefMACACL || r.Pref() == prefMACACLTag }

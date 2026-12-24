package openwrt

import (
	"fmt"
	"net/netip"
	"slices"
	"strconv"
	"strings"
)

// Switch ACL rules (docs/switch.md, "ACL rules"). The controller sends an ordered list, first match decides, and what no
// rule matches passes. The realtek driver only takes drops, so the list is turned into the set of packets it blocks: each
// block rule less every allow rule before it. The result needs no order.

// ACLRule is one switch.acl.ip.N or switch.acl.mac.N group, keys without the prefix.
type ACLRule struct {
	Index int
	Keys  map[string]string
}

const (
	// MaxACLRules is what is claimed as max_custom_ip_acls: the rules a user may assign to the switch.
	MaxACLRules = 64
	// maxACLFilters is the filters all ports together may take, if nothing else needs the room (FitChip).
	maxACLFilters = chipFilters
	// maxACLPieces ends the arithmetic of a list that will not fit anyway.
	maxACLPieces = 4096
)

// aclProtos is what the chip can tell apart above IP. "" is any protocol.
var aclProtos = []string{"tcp", "udp", "icmp", "igmp"}

// portSpan is the ports that share their first Len bits with Port; Len 0 is any port.
type portSpan struct {
	Port uint16
	Len  int
}

func (p portSpan) mask() uint16 { return ^uint16(0) << (16 - p.Len) }

func (p portSpan) contains(q portSpan) bool { return p.Len <= q.Len && q.Port&p.mask() == p.Port }

// aclBox is a set of packets: one protocol or any, and a prefix for each address and port.
type aclBox struct {
	proto        string
	src, dst     netip.Prefix
	sport, dport portSpan
}

var anyIPv4 = netip.MustParsePrefix("0.0.0.0/0")

func contains(a, b netip.Prefix) bool { return a.Bits() <= b.Bits() && a.Contains(b.Addr()) }

func (b aclBox) contains(o aclBox) bool {
	return (b.proto == "" || b.proto == o.proto) && contains(b.src, o.src) && contains(b.dst, o.dst) &&
		b.sport.contains(o.sport) && b.dport.contains(o.dport)
}

func (b aclBox) overlaps(o aclBox) bool {
	return (b.proto == "" || o.proto == "" || b.proto == o.proto) && b.src.Overlaps(o.src) && b.dst.Overlaps(o.dst) &&
		(b.sport.contains(o.sport) || o.sport.contains(b.sport)) && (b.dport.contains(o.dport) || o.dport.contains(b.dport))
}

// minus is b without the packets of p, as boxes that do not overlap. whole is false if b is any protocol and p is one: what
// is left then includes protocols the chip cannot name, and those are not in the result.
func (b aclBox) minus(p aclBox) (rest []aclBox, whole bool) {
	if !b.overlaps(p) {
		return []aclBox{b}, true
	}
	whole = true
	// One side at a time: what differs from p there is left over, and b goes on as the part that does not. The addresses come
	// first, so protocols the chip cannot name are lost only between the addresses of p.
	for n := b.src.Bits() + 1; n <= p.src.Bits(); n++ {
		o := b
		o.src = sibling(p.src.Addr(), n)
		rest = append(rest, o)
	}
	if b.src.Bits() < p.src.Bits() {
		b.src = p.src
	}
	for n := b.dst.Bits() + 1; n <= p.dst.Bits(); n++ {
		o := b
		o.dst = sibling(p.dst.Addr(), n)
		rest = append(rest, o)
	}
	if b.dst.Bits() < p.dst.Bits() {
		b.dst = p.dst
	}
	if b.proto == "" && p.proto != "" {
		whole = false
		for _, proto := range aclProtos {
			if proto != p.proto {
				o := b
				o.proto = proto
				if proto == "icmp" || proto == "igmp" {
					o.sport, o.dport = portSpan{}, portSpan{}
				}
				rest = append(rest, o)
			}
		}
		b.proto = p.proto
	}
	for n := b.sport.Len + 1; n <= p.sport.Len; n++ {
		o := b
		o.sport = siblingPort(p.sport.Port, n)
		rest = append(rest, o)
	}
	if b.sport.Len < p.sport.Len {
		b.sport = p.sport
	}
	for n := b.dport.Len + 1; n <= p.dport.Len; n++ {
		o := b
		o.dport = siblingPort(p.dport.Port, n)
		rest = append(rest, o)
	}
	return rest, whole
}

// sibling is the prefix of n bits that differs from addr's in the last of them only.
func sibling(addr netip.Addr, n int) netip.Prefix {
	a := addr.As4()
	a[(n-1)/8] ^= 0x80 >> ((n - 1) % 8)
	return netip.PrefixFrom(netip.AddrFrom4(a), n).Masked()
}

func siblingPort(port uint16, n int) portSpan {
	s := portSpan{Port: port ^ 1<<(16-n), Len: n}
	s.Port &= s.mask()
	return s
}

// portSpans is the ports from a to b as spans.
func portSpans(a, b int) []portSpan {
	var out []portSpan
	for a <= b {
		size := 1
		for a%(size*2) == 0 && a+size*2-1 <= b && size < 1<<16 {
			size *= 2
		}
		n := 16
		for s := size; s > 1; s /= 2 {
			n--
		}
		out = append(out, portSpan{Port: uint16(a), Len: n})
		a += size
	}
	return out
}

// boxes is the packets a rule matches.
func (r ACLRule) boxes() ([]aclBox, error) {
	b := aclBox{}
	switch t := r.Keys["type"]; t {
	case "ip", "":
	case "tcp", "udp":
		b.proto = t
	default:
		return nil, fmt.Errorf("type %q", t)
	}
	for _, side := range []struct {
		key string
		to  *netip.Prefix
	}{{"src.ip", &b.src}, {"dst.ip", &b.dst}} {
		v := r.Keys[side.key]
		if v == "any" || v == "" {
			*side.to = anyIPv4
			continue
		}
		p, err := netip.ParsePrefix(v)
		if err != nil || !p.Addr().Is4() {
			return nil, fmt.Errorf("%s %q", side.key, v)
		}
		*side.to = p.Masked() // a network arrives as its gateway's address with the prefix length
	}
	var ports [2][]portSpan
	for i, side := range []string{"src", "dst"} {
		one, span := r.Keys[side+".port"], r.Keys[side+".port_range"]
		ports[i] = []portSpan{{}}
		if one == "" && (span == "" || span == "1-65535") {
			continue
		}
		from, to := one, one
		if one == "" {
			from, to, _ = strings.Cut(span, "-")
		}
		a, err1 := strconv.Atoi(from)
		z, err2 := strconv.Atoi(to)
		if err1 != nil || err2 != nil || a < 1 || z > 65535 || a > z || b.proto == "" {
			return nil, fmt.Errorf("%s port %q", side, one+span)
		}
		ports[i] = portSpans(a, z)
	}
	var out []aclBox
	for _, s := range ports[0] {
		for _, d := range ports[1] {
			o := b
			o.sport, o.dport = s, d
			out = append(out, o)
		}
	}
	return out, nil
}

// blockedBoxes is what the list blocks, with `keep` allowed ahead of every rule. whole is false if an allow rule for one
// protocol leaves others blocked that the chip cannot name.
func blockedBoxes(rules []ACLRule, keep []aclBox) (out []aclBox, whole bool, err error) {
	whole = true
	allowed := slices.Clone(keep)
	for _, r := range rules {
		boxes, err := r.boxes()
		if err != nil {
			return nil, false, fmt.Errorf("rule %q: %w", r.Keys["name"], err)
		}
		switch r.Keys["action"] {
		case "permit":
			allowed = append(allowed, boxes...)
			continue
		case "deny":
		default:
			return nil, false, fmt.Errorf("rule %q: action %q", r.Keys["name"], r.Keys["action"])
		}
		for _, p := range allowed {
			var next []aclBox
			for _, b := range boxes {
				rest, w := b.minus(p)
				whole = whole && w
				next = append(next, rest...)
			}
			if boxes = next; len(boxes) > maxACLPieces {
				return nil, false, fmt.Errorf("rule %q: too many exceptions", r.Keys["name"])
			}
		}
		for _, b := range boxes {
			if !slices.ContainsFunc(out, func(o aclBox) bool { return o.contains(b) }) {
				out = append(out, b)
			}
		}
		if len(out) > maxACLPieces {
			return nil, false, fmt.Errorf("rule %q: too many exceptions", r.Keys["name"])
		}
	}
	return out, whole, nil
}

// match is the flower keys of a box.
func (b aclBox) match() []string {
	var out []string
	switch b.proto {
	case "":
	case "igmp":
		out = append(out, "ip_proto", "2") // tc has no name for it
	default:
		out = append(out, "ip_proto", b.proto)
	}
	if b.src.Bits() > 0 {
		out = append(out, "src_ip", b.src.String())
	}
	if b.dst.Bits() > 0 {
		out = append(out, "dst_ip", b.dst.String())
	}
	if b.sport.Len > 0 {
		out = append(out, "src_port", b.sport.String())
	}
	if b.dport.Len > 0 {
		out = append(out, "dst_port", b.dport.String())
	}
	return out
}

// String is the span as tc takes one, a port or port/mask.
func (p portSpan) String() string {
	if p.Len == 16 {
		return strconv.Itoa(int(p.Port))
	}
	return fmt.Sprintf("%d/%#x", p.Port, p.mask())
}

// Path is the switch's own way to its controller, which no ACL rule may cut.
type Path struct {
	Controller, Switch netip.Addr
}

// ACLRules is the tc rules of the controller's IPv4 ACL, the same on every port, for what the port takes in. On an uplink
// the controller's packets to the switch are always let through. A list that cannot be done whole is not done at all: cut
// short, it would block or pass something else than what was asked for.
func ACLRules(cfg Cfg, l Layout, uplinks []string, path Path, notes *[]string) []TCRule {
	if len(cfg.ACL) == 0 || l.NumPorts() == 0 {
		return nil
	}
	none := func(why string) []TCRule {
		*notes = append(*notes, fmt.Sprintf("NO ACL RULE IS APPLIED: %s", why))
		return nil
	}
	boxes, whole, err := blockedBoxes(cfg.ACL, nil)
	if err != nil {
		return none(err.Error())
	}
	var keep []aclBox
	if path.Controller.Is4() && path.Switch.Is4() {
		keep = []aclBox{{src: netip.PrefixFrom(path.Controller, 32), dst: netip.PrefixFrom(path.Switch, 32)}}
	}
	onUplink, _, err := blockedBoxes(cfg.ACL, keep)
	if err != nil {
		return none(err.Error())
	}
	limited := stormPorts(cfg, l)
	var out []TCRule
	for idx := 1; idx <= l.NumPorts(); idx++ {
		dev := l.Netdev(idx)
		if cfg.port(idx).Keys["opmode"] == "mirror" {
			continue
		}
		mine := boxes
		if slices.Contains(uplinks, dev) {
			mine = onUplink
		}
		for _, b := range mine {
			args := append([]string{"protocol", "ip", "pref", strconv.Itoa(prefACL), "flower", "skip_sw"}, b.match()...)
			if limited[dev] {
				args = append(args, "dst_mac", notGroup)
			}
			out = append(out, TCRule{Dev: dev, Hook: "ingress", Args: append(args, "action", "drop")})
		}
		if limited[dev] && len(mine) > 0 {
			*notes = append(*notes, fmt.Sprintf("port %d: with storm control on, ACL rules do not block broadcast and multicast", idx))
		}
	}
	if len(out) > maxACLFilters {
		return none(fmt.Sprintf("the list comes to %d filters on %d ports, more than the %d there is room for; fewer allow rules "+
			"ahead of block rules, or wider ones, need less", len(out), l.NumPorts(), maxACLFilters))
	}
	if !whole {
		*notes = append(*notes, "ACL: a rule that blocks all protocols after one that allows TCP or UDP blocks TCP, UDP, ICMP and "+
			"IGMP; other IP protocols pass, as the chip cannot match them")
	}
	return out
}

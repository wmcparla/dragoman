package openwrt

import (
	"fmt"
	"net"
	"slices"
	"strconv"
)

// MAC ACL rules (docs/switch.md, "ACL rules"): an ordered list like the IPv4 one (acl.go), turned into the frames it blocks in the
// same way. Each rule names a VLAN, which a tc filter on a port cannot: it sees the frame's tag. So the filters depend on how the
// port carries the VLAN (vlanForms).

const (
	// MaxMACACLRules is what is claimed as max_custom_mac_acls: with 26 ports and a trunk or two, about what macFilters holds.
	MaxMACACLRules = 16
	// macFilters is the filters with a source MAC the RTL930x driver has room for: blocks 0 to 3 of its 8. Other rules may lie there too.
	macFilters = 512

	allMAC   = 1<<48 - 1
	groupBit = 1 << 40
)

// macMatch is the addresses that have val in the bits of mask.
type macMatch struct{ val, mask uint64 }

func (m macMatch) contains(o macMatch) bool { return m.mask&^o.mask == 0 && (m.val^o.val)&m.mask == 0 }
func (m macMatch) overlaps(o macMatch) bool { return (m.val^o.val)&m.mask&o.mask == 0 }

// minus is m without the addresses of p, as matches that do not overlap, and the part of m that is in p. They must overlap.
func (m macMatch) minus(p macMatch) (rest []macMatch, in macMatch) {
	for bit := uint64(1 << 47); bit > 0; bit >>= 1 {
		if p.mask&^m.mask&bit != 0 {
			rest = append(rest, macMatch{m.val | ^p.val&bit, m.mask | bit})
			m = macMatch{m.val | p.val&bit, m.mask | bit}
		}
	}
	return rest, m
}

func macString(v uint64) string {
	return net.HardwareAddr{byte(v >> 40), byte(v >> 32), byte(v >> 24), byte(v >> 16), byte(v >> 8), byte(v)}.String()
}

// String is the match as tc takes one.
func (m macMatch) String() string {
	if m.mask == allMAC {
		return macString(m.val)
	}
	return macString(m.val) + "/" + macString(m.mask)
}

// macBox is a set of frames in one VLAN.
type macBox struct {
	vlan     int
	src, dst macMatch
}

func (b macBox) contains(o macBox) bool {
	return b.vlan == o.vlan && b.src.contains(o.src) && b.dst.contains(o.dst)
}

func (b macBox) minus(p macBox) []macBox {
	if b.vlan != p.vlan || !b.src.overlaps(p.src) || !b.dst.overlaps(p.dst) {
		return []macBox{b}
	}
	var out []macBox
	src, in := b.src.minus(p.src)
	for _, s := range src {
		out = append(out, macBox{b.vlan, s, b.dst})
	}
	dst, _ := b.dst.minus(p.dst)
	for _, d := range dst {
		out = append(out, macBox{b.vlan, in, d})
	}
	return out
}

func (r ACLRule) macSide(side string) (macMatch, error) {
	mac, mask := r.Keys[side+".mac"], r.Keys[side+".mask"]
	if mac == "any" || mac == "" {
		return macMatch{}, nil
	}
	parse := func(s string) (uint64, error) {
		hw, err := net.ParseMAC(s)
		if err != nil || len(hw) != 6 {
			return 0, fmt.Errorf("%s %q", side, s)
		}
		v := uint64(0)
		for _, b := range hw {
			v = v<<8 | uint64(b)
		}
		return v, nil
	}
	m := macMatch{mask: allMAC}
	var err error
	if m.val, err = parse(mac); err != nil {
		return m, err
	}
	if mask != "" {
		if m.mask, err = parse(mask); err != nil {
			return m, err
		}
	}
	m.val &= m.mask
	return m, nil
}

// blockedMACs is what the list blocks.
func blockedMACs(rules []ACLRule) ([]macBox, error) {
	var allowed, out []macBox
	for _, r := range rules {
		fail := func(err error) ([]macBox, error) { return nil, fmt.Errorf("rule %q: %w", r.Keys["name"], err) }
		vlan, err := strconv.Atoi(r.Keys["vlan"])
		if err != nil || !vidInRange(vlan) {
			return fail(fmt.Errorf("vlan %q", r.Keys["vlan"]))
		}
		b := macBox{vlan: vlan}
		if b.src, err = r.macSide("src"); err != nil {
			return fail(err)
		}
		if b.dst, err = r.macSide("dst"); err != nil {
			return fail(err)
		}
		switch r.Keys["action"] {
		case "permit":
			allowed = append(allowed, b)
			continue
		case "deny":
		default:
			return fail(fmt.Errorf("action %q", r.Keys["action"]))
		}
		boxes := []macBox{b}
		for _, p := range allowed {
			var next []macBox
			for _, b := range boxes {
				next = append(next, b.minus(p)...)
			}
			if boxes = next; len(boxes) > maxACLPieces {
				return fail(fmt.Errorf("too many exceptions"))
			}
		}
		for _, b := range boxes {
			if !slices.ContainsFunc(out, func(o macBox) bool { return o.contains(b) }) {
				out = append(out, b)
			}
		}
		if len(out) > maxACLPieces {
			return fail(fmt.Errorf("too many exceptions"))
		}
	}
	return out, nil
}

// vlanForms is the starts of the filters that together match the frames a port takes into a VLAN, by how it carries it:
//
//   - tagged: the frames with that tag;
//   - native, and the port has no other VLAN: every frame. The bridge lets no other VLAN's frames in;
//   - native beside tagged ones: the frames without a tag, those with a priority tag only (VLAN 0), and those with its own tag.
func vlanForms(vlan, native int, hasNative bool, tagged []int) [][]string {
	untagged := []string{"pref", strconv.Itoa(prefMACACL), "flower", "skip_sw"}
	withTag := func(vid int) []string {
		return []string{"protocol", "802.1Q", "pref", strconv.Itoa(prefMACACLTag), "flower", "skip_sw", "vlan_id", strconv.Itoa(vid)}
	}
	switch {
	case hasNative && native == vlan && len(tagged) == 0:
		return [][]string{untagged}
	case hasNative && native == vlan:
		return [][]string{append(untagged, "num_of_vlans", "0"), withTag(0), withTag(vlan)}
	case slices.Contains(tagged, vlan):
		return [][]string{withTag(vlan)}
	}
	return nil
}

// MACACLRules is the tc rules of the controller's MAC ACL, on every port that carries a rule's VLAN, for what the port takes in.
// As with ACLRules, a list that cannot be done whole is not done at all.
func MACACLRules(cfg Cfg, l Layout, notes *[]string) []TCRule {
	if len(cfg.MACACL) == 0 || l.NumPorts() == 0 {
		return nil
	}
	none := func(why string) []TCRule {
		*notes = append(*notes, fmt.Sprintf("NO MAC ACL RULE IS APPLIED: %s", why))
		return nil
	}
	boxes, err := blockedMACs(cfg.MACACL)
	if err != nil {
		return none(err.Error())
	}
	if len(boxes) == 0 {
		return nil
	}
	// The other callers of these log their notes.
	auth := Dot1XConfig(cfg, l, new([]string))
	if len(auth.Ports) > 0 && (auth.Assigned || auth.Fallback != 0) {
		return none("802.1X can put a port into another VLAN than its own")
	}
	master := map[int]int{} // a member of an aggregation has the networks of its lowest port
	for _, g := range LAGs(cfg, l, new([]string)) {
		for _, idx := range g.Ports {
			master[idx] = g.Ports[0]
		}
	}
	limited := stormPorts(cfg, l)
	var out []TCRule
	for idx := 1; idx <= l.NumPorts(); idx++ {
		if cfg.port(idx).Keys["opmode"] == "mirror" {
			continue
		}
		from := idx
		if m, ok := master[idx]; ok {
			from = m
		}
		native, hasNative, tagged, err := PortVLANs(cfg, from)
		if err != nil {
			return none(fmt.Sprintf("port %d: %v", idx, err))
		}
		dev, dropsAny := l.Netdev(idx), false
		for _, b := range boxes {
			forms := vlanForms(b.vlan, native, hasNative, tagged)
			if len(forms) == 0 {
				continue
			}
			if limited[dev] {
				dropsAny = true
				switch {
				case b.dst.mask&groupBit == 0:
					b.dst.mask |= groupBit // to a single station only
				case b.dst.contains(macMatch{allMAC, allMAC}):
					continue // broadcasts, which the chip cannot drop here
				}
			}
			for _, form := range forms {
				args := slices.Clone(form)
				if b.src.mask != 0 {
					args = append(args, "src_mac", b.src.String())
				}
				if b.dst.mask != 0 {
					args = append(args, "dst_mac", b.dst.String())
				}
				out = append(out, TCRule{Dev: dev, Hook: "ingress", Args: append(args, "action", "drop")})
			}
		}
		if dropsAny {
			*notes = append(*notes, fmt.Sprintf("port %d: with storm control on, MAC ACL rules do not block broadcast and multicast", idx))
		}
	}
	return out
}

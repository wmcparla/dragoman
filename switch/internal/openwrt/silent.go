package openwrt

import (
	"fmt"
	"slices"
	"strconv"
	"strings"
)

// KeepPorts is Render's sections with the ports silent (Cfg.Silent) as the switch has them in cur: their device sections and
// their VLANs, also one that no other port has any more. On a bridge without VLANs yet such a port is in the default VLAN, untagged, as
// Render has it, and in no other.
func KeepPorts(sections []Section, silent []int, l Layout, cur Show) []Section {
	kept := map[string]bool{}
	for _, idx := range silent {
		kept[l.Netdev(idx)] = true
	}
	words, vlans := cur.members(kept)
	var out []Section
	for _, s := range sections {
		switch {
		case s.Type == "device" && slices.ContainsFunc(s.Get("name"), func(n string) bool { return kept[n] }):
			have := cur.Sections[s.Name]
			if have == nil {
				have = cur.Sections["port_"+s.Get("name")[0]] // a hand-made one, which goes (Takeover)
			}
			if have == nil {
				continue
			}
			s.Options = have.options()
		case s.Type == "bridge-vlan":
			vid, _ := strconv.Atoi(strings.Join(s.Get("vlan"), ""))
			s = s.withPorts(func(w string) bool {
				dev, flags, _ := strings.Cut(w, ":")
				return !kept[dev] || !vlans && flags != "t"
			}, words[vid])
			delete(words, vid)
		}
		out = append(out, s)
	}
	rest := make([]int, 0, len(words))
	for vid := range words {
		rest = append(rest, vid)
	}
	slices.Sort(rest)
	for _, vid := range rest {
		out = append(out, *newSection(fmt.Sprintf("vlan%d", vid), "bridge-vlan").set("device", BridgeDevice).set("vlan", vid).list("ports", words[vid]))
	}
	return out
}

// members is {VLAN id: the words ("lan3:u*") of the netdevs devs} in the bridge's VLANs, and whether it has any VLAN at all.
func (sh Show) members(devs map[string]bool) (map[int][]string, bool) {
	out, any := map[int][]string{}, false
	for _, name := range sh.Order {
		s := sh.Sections[name]
		vid, err := strconv.Atoi(s.Get("vlan"))
		if s.Type != "bridge-vlan" || s.Get("device") != BridgeDevice || err != nil {
			continue
		}
		any = true
		for _, w := range strings.Fields(strings.Join(s.Options["ports"], " ")) {
			if dev, _, _ := strings.Cut(w, ":"); devs[dev] {
				out[vid] = append(out[vid], w)
			}
		}
	}
	return out, any
}

// options is the section's options to write again, without the 802.1X mark: the agent does not guard a port UniFi says nothing about.
func (s *ShowSection) options() []Option {
	var out []Option
	for key, values := range s.Options {
		if key != "auth" {
			out = append(out, Option{Key: key, Values: values, List: len(values) > 1})
		}
	}
	slices.SortFunc(out, func(a, b Option) int { return strings.Compare(a.Key, b.Key) })
	return out
}

// withPorts is s with those of its ports that keep allows, and more.
func (s Section) withPorts(keep func(string) bool, more []string) Section {
	s.Options = slices.Clone(s.Options)
	for i, o := range s.Options {
		if o.Key == "ports" {
			s.Options[i].Values = append(slices.DeleteFunc(slices.Clone(o.Values), func(w string) bool { return !keep(w) }), more...)
		}
	}
	return s
}

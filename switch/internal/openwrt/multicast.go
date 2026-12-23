package openwrt

import (
	"fmt"
	"strconv"
)

// multicast is how the controller's IGMP snooping keys become bridge options (docs/switch.md, "IGMP snooping").
type multicast struct {
	claimed  bool         // the controller sent IGMP keys at all (it sends them only to a device that claims snooping)
	snoop    map[int]bool // VLAN id -> snooping
	querier  map[int]bool // VLAN id -> this switch is the querier
	interval int          // query interval, 1/100 s; 0: netifd's default
	response int          // query response interval, 1/100 s; 0: netifd's default
}

// multicastConfig reads switch.vlan.N.igmp_* and switch.multicast.*. The bridge has one set of timers for all its
// VLANs, so the first snooping VLAN's are used; UniFi sends the group membership interval, from which the query
// interval follows with the default robustness of 2 (RFC 3376: membership = 2 x query + response).
func multicastConfig(cfg Cfg, notes *[]string) multicast {
	m := multicast{snoop: map[int]bool{}, querier: map[int]bool{}, claimed: len(cfg.Multicast) > 0}
	timersFrom := ""
	for _, v := range cfg.VLANs {
		if len(v.IGMP) == 0 {
			continue
		}
		m.claimed = true
		vid, err := strconv.Atoi(v.ID)
		if err != nil || !vidInRange(vid) {
			continue // vlanSections notes it
		}
		if v.IGMP["igmp_snooping"] != "true" {
			continue
		}
		m.snoop[vid] = true
		m.querier[vid] = v.IGMP["igmp_querier_status"] == "true"
		if v.IGMP["igmp_supression"] == "true" {
			*notes = append(*notes, fmt.Sprintf("vlan %d: IGMP report suppression not translated (the bridge forwards every report to router ports)", vid))
		}
		if v.IGMP["igmp_fastleave"] == "true" {
			*notes = append(*notes, fmt.Sprintf("vlan %d: IGMP fast leave not translated", vid))
		}
		if a := v.IGMP["igmp_querier"]; a != "" {
			*notes = append(*notes, fmt.Sprintf("vlan %d: querier address %s not translated (the bridge queries from 0.0.0.0)", vid, a))
		}
		resp, err1 := strconv.Atoi(v.IGMP["igmp_maxresponse"])
		member, err2 := strconv.Atoi(v.IGMP["igmp_groupmembership"])
		if err1 != nil || err2 != nil {
			continue
		}
		interval := (member - resp) / 2
		switch {
		case resp < 1 || resp > 25 || interval <= resp:
			*notes = append(*notes, fmt.Sprintf("vlan %d: IGMP max response %d s with membership %d s not possible; the bridge's defaults kept", vid, resp, member))
		case timersFrom == "":
			m.response, m.interval, timersFrom = resp*100, interval*100, v.ID
		case m.response != resp*100 || m.interval != interval*100:
			*notes = append(*notes, fmt.Sprintf("vlan %d: IGMP timers differ from vlan %s's; the bridge has one set, vlan %s's kept", vid, timersFrom, timersFrom))
		}
	}
	if len(m.snoop) > 0 && cfg.Multicast["forward_unk_mcast_router_ports"] == "true" {
		*notes = append(*notes, "unknown multicast to router ports only not translated: the bridge floods it in snooping VLANs")
	}
	return m
}

// bridgeOptions: with any snooping VLAN, igmp_snooping '1' with per-VLAN snooping (multicast_vlan_snooping) and the
// timers; the querier is set per VLAN, so the bridge-wide one is off. With the keys but no snooping VLAN,
// igmp_snooping '0'. Without the keys nothing is written: the config is not this switch's to change.
func (m multicast) bridgeOptions(s *Section) {
	if !m.claimed {
		return
	}
	if len(m.snoop) == 0 {
		s.set("igmp_snooping", 0)
		return
	}
	s.set("igmp_snooping", 1).set("multicast_vlan_snooping", 1).set("multicast_querier", 0)
	if m.interval > 0 {
		s.set("query_interval", m.interval).set("query_response_interval", m.response)
	}
}

// vlanOptions sets mcast_snooping and mcast_querier on every VLAN section while snooping is per VLAN: a VLAN
// without them would snoop by default.
func (m multicast) vlanOptions(s *Section) {
	if len(m.snoop) == 0 {
		return
	}
	vid, err := strconv.Atoi(firstOr(s.Get("vlan"), ""))
	if err != nil {
		return
	}
	s.set("mcast_snooping", b2i(m.snoop[vid])).set("mcast_querier", b2i(m.querier[vid]))
}

func firstOr(values []string, def string) string {
	if len(values) == 0 {
		return def
	}
	return values[0]
}

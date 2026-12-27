package openwrt

import (
	"fmt"
	"strconv"
	"strings"
	"unicode/utf8"
)

// TCRule is one tc filter the agent puts on a port: what netifd cannot express (docs/switch.md, "Storm control,
// mirroring and egress rate limits"). Every rule carries skip_sw, so it exists only if the switch chip took it.
type TCRule struct {
	Dev  string   // the port it sits on
	Hook string   // "ingress" or "egress" of the port's clsact qdisc
	Args []string // after "tc filter add dev <Dev> <Hook>"
}

const (
	// MaxMirrorSessions is the mirror sessions claimed: one destination port, as a USW claims.
	MaxMirrorSessions = 1
	// stormMaxBurst is the largest burst asked for, in packets. The RTL930x takes 65535, and the kernel hands the driver a little more
	// than it was given when the rate is high.
	stormMaxBurst = 60000
	prefMirrorIn  = 49001
	prefMirrorOut = 49002
	prefStorm     = 49003
	prefEgress    = 49004
	// The multicast limit comes after the broadcast one, which takes the broadcasts first.
	prefStormMcast = 49005
	prefStormUcast = 49006
	// stormNoLimit is above the 14.9 million frames a second a 10G port can take in.
	stormNoLimit = 16000000
	// egressStepKbps is the RTL930x egress bandwidth control's unit (16000 bit/s); a rate is rounded down to it.
	egressStepKbps = 16
)

// TCRules is the mirror and storm control rules of a system_cfg.
//
// Mirroring: switch.port.D.opmode=mirror with .mirror_port=S copies what S receives and sends to D, in the chip
// (a matchall filter with a mirred action on both of S's hooks). D carries no VLAN while it mirrors (membership).
//
// Storm control: switch.port.N.stormctrl.status=enabled with .bcast=R (packets per second; percentages are not
// claimed) limits the broadcast frames N takes in to R a second, with a burst of one second's worth, in the chip's
// broadcast limiter. .mcast=R does the same for frames to every other group address, .ucast=R for frames to a station the
// switch does not know a port for (l2_miss), if the driver takes them (Cfg.StormMcast, StormUcast); else they are noted. A
// multicast filter also names broadcast, which the chip counts apart, so a broadcast limit always stands ahead of it, one
// nothing reaches if none was asked for. The chip cannot limit them on a port whose received frames it also mirrors: the
// mirror wins.
//
// Egress rate limit: switch.port.N.egress_rate_limit_kbps=K caps what N sends at K kbit/s, in the chip's per-port
// egress bandwidth control (a match-all flower filter with a police action on N's egress; the driver takes the rate in
// 16 kbit/s steps and ignores the burst on egress).
func TCRules(cfg Cfg, l Layout, notes *[]string) []TCRule {
	var out []TCRule
	sources := map[int]bool{}
	sessions := 0
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		if p.Keys["opmode"] != "mirror" {
			continue
		}
		src, err := strconv.Atoi(p.Keys["mirror_port"])
		switch {
		case err != nil || l.Netdev(src) == "" || src == idx:
			*notes = append(*notes, fmt.Sprintf("port %d: mirror of port %q not possible", idx, p.Keys["mirror_port"]))
			continue
		case sessions == MaxMirrorSessions:
			*notes = append(*notes, fmt.Sprintf("port %d: only %d mirror session; not mirrored", idx, MaxMirrorSessions))
			continue
		}
		sessions++
		sources[src] = true
		for _, h := range []struct {
			hook string
			pref int
		}{{"ingress", prefMirrorIn}, {"egress", prefMirrorOut}} {
			out = append(out, TCRule{Dev: l.Netdev(src), Hook: h.hook, Args: []string{"pref", strconv.Itoa(h.pref),
				"matchall", "skip_sw", "action", "mirred", "egress", "mirror", "dev", l.Netdev(idx)}})
		}
	}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		p := cfg.port(idx)
		if p.Keys["stormctrl.status"] != "enabled" {
			continue
		}
		limits := map[string]int{}
		for _, kind := range []struct {
			key, name string
			can       bool
		}{{"bcast", "broadcast", true}, {"mcast", "multicast", cfg.StormMcast}, {"ucast", "unknown unicast", cfg.StormUcast}} {
			raw := p.Keys["stormctrl."+kind.key]
			if raw == "" {
				continue
			}
			if !kind.can {
				*notes = append(*notes, fmt.Sprintf("port %d: storm control of %s (%s) not translated: not available on this switch",
					idx, kind.name, raw))
				continue
			}
			if t := p.Keys["stormctrl.type"]; t != "" && t != "rate" {
				*notes = append(*notes, fmt.Sprintf("port %d: storm control type %s not translated (packets per second only)", idx, t))
				break
			}
			rate, err := strconv.Atoi(raw)
			if err != nil || rate < 1 {
				*notes = append(*notes, fmt.Sprintf("port %d: %s storm rate %q not possible", idx, kind.name, raw))
				continue
			}
			limits[kind.key] = min(rate, stormNoLimit)
		}
		if len(limits) == 0 {
			continue
		}
		if sources[idx] {
			*notes = append(*notes, fmt.Sprintf("port %d: storm control and mirroring on one port not possible; not limited", idx))
			continue
		}
		if limits["mcast"] != 0 && limits["bcast"] == 0 {
			limits["bcast"] = stormNoLimit
		}
		for _, f := range []struct {
			key   string
			pref  int
			match []string
		}{{"bcast", prefStorm, []string{"dst_mac", "ff:ff:ff:ff:ff:ff"}}, {"mcast", prefStormMcast, []string{"dst_mac", anyGroup}},
			{"ucast", prefStormUcast, []string{"dst_mac", notGroup, "l2_miss", "1"}}} {
			rate := limits[f.key]
			if rate == 0 {
				continue
			}
			args := append([]string{"pref", strconv.Itoa(f.pref), "flower", "skip_sw"}, f.match...)
			out = append(out, TCRule{Dev: l.Netdev(idx), Hook: "ingress", Args: append(args, "action", "police", "pkts_rate",
				strconv.Itoa(rate), "pkts_burst", strconv.Itoa(min(rate, stormMaxBurst)), "conform-exceed", "drop")})
		}
	}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		raw := cfg.port(idx).Keys["egress_rate_limit_kbps"]
		if raw == "" {
			continue
		}
		kbps, err := strconv.Atoi(raw)
		if err != nil || kbps < egressStepKbps {
			*notes = append(*notes, fmt.Sprintf("port %d: egress rate %q kbit/s not possible (at least %d)", idx, raw, egressStepKbps))
			continue
		}
		kbps -= kbps % egressStepKbps
		out = append(out, TCRule{Dev: l.Netdev(idx), Hook: "egress", Args: []string{"pref", strconv.Itoa(prefEgress),
			"flower", "skip_sw", "action", "police", "rate", strconv.Itoa(kbps) + "kbit", "burst", "64k",
			"conform-exceed", "drop"}})
	}
	return out
}

// PortNames is {netdev: name} of the ports the controller names (switch.port.N.name), for the netdevs' alias:
// UCI has no place for a port name. Control characters are dropped and a name is cut to 255 bytes (IFALIASZ - 1).
func PortNames(cfg Cfg, l Layout) map[string]string {
	out := map[string]string{}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		name := strings.Map(func(r rune) rune {
			if r < 0x20 || r == 0x7f {
				return -1
			}
			return r
		}, cfg.port(idx).Keys["name"])
		for len(name) > 255 || !utf8.ValidString(name) {
			name = name[:min(len(name), 255)-1] // whole characters only
		}
		if name != "" {
			out[l.Netdev(idx)] = name
		}
	}
	return out
}

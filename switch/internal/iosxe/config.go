package iosxe

import (
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// A port's lines in the running config that the agent may set. The key is how a line starts; the value takes it away.
// Every other line of a port is left alone.
var owned = []struct{ start, reset string }{
	{"switchport access vlan ", "no switchport access vlan"},
	{"switchport trunk native vlan ", "no switchport trunk native vlan"},
	{"switchport trunk allowed vlan ", "no switchport trunk allowed vlan"},
	{"switchport nonegotiate", "no switchport nonegotiate"}, // before the mode: IOS refuses it in the dynamic modes
	{"switchport mode ", "no switchport mode"},
	{"description ", "no description"},
	{"shutdown", "no shutdown"},
}

// PortConfig is what the agent reads of one port in the running config.
type PortConfig struct {
	Lines map[string][]string // the owned lines, by owned.start
	// Left says why the port's VLANs are left alone, "" when they can be set.
	Left       string
	Access     int
	Trunk      bool
	Native     int
	Allowed    map[int]bool // on a trunk; nil: every VLAN
	Name       string
	IsShutdown bool
}

// ParseRunning reads the switch ports of "show running-config", by short name.
func ParseRunning(text string) map[string]PortConfig {
	out := map[string]PortConfig{}
	name, cur := "", PortConfig{}
	done := func() {
		if name != "" {
			out[name] = cur
		}
		name = ""
	}
	for raw := range strings.Lines(text) {
		line := strings.TrimRight(raw, " \r\n")
		if !strings.HasPrefix(line, " ") {
			done()
			if n, ok := strings.CutPrefix(line, "interface "); ok {
				name, cur = Short(n), PortConfig{Lines: map[string][]string{}, Access: 1, Native: 1}
			}
			continue
		}
		if name != "" {
			cur.read(strings.TrimSpace(line))
		}
	}
	done()
	return out
}

func (p *PortConfig) read(line string) {
	for _, o := range owned {
		if line == o.start || strings.HasSuffix(o.start, " ") && strings.HasPrefix(line, o.start) {
			p.Lines[o.start] = append(p.Lines[o.start], line)
		}
	}
	left := func(why string) {
		if p.Left == "" {
			p.Left = why
		}
	}
	value := func(start string) (string, bool) { return strings.CutPrefix(line, start) }
	if v, ok := value("description "); ok {
		p.Name = v
	} else if line == "shutdown" {
		p.IsShutdown = true
	} else if line == "no switchport" {
		left("it is a routed port")
	} else if strings.HasPrefix(line, "channel-group ") {
		left("it is in a port-channel")
	} else if strings.HasPrefix(line, "switchport voice vlan") {
		left("it has a voice VLAN")
	} else if strings.HasPrefix(line, "switchport private-vlan") || strings.HasPrefix(line, "switchport access vlan dynamic") {
		left("its VLAN setup is not one the agent knows")
	} else if v, ok := value("switchport access vlan "); ok {
		if p.Access, ok = vlan(v); !ok {
			left("its access VLAN was not understood")
		}
	} else if v, ok := value("switchport trunk native vlan "); ok {
		if p.Native, ok = vlan(v); !ok {
			left("its native VLAN was not understood")
		}
	} else if v, ok := value("switchport trunk allowed vlan "); ok {
		v, add := strings.CutPrefix(v, "add ")
		if p.Allowed == nil || !add {
			p.Allowed = map[int]bool{}
		}
		ids, err := parseVLANs(v)
		if err != nil {
			left("its list of VLANs was not understood")
		}
		for _, id := range ids {
			p.Allowed[id] = true
		}
	} else if v, ok := value("switchport mode "); ok {
		switch v {
		case "trunk":
			p.Trunk = true
		case "access", "dynamic auto", "dynamic desirable":
		default:
			left("its mode is " + v)
		}
	}
}

func vlan(s string) (int, bool) {
	n, err := strconv.Atoi(strings.TrimSpace(s))
	return n, err == nil && n >= 1 && n <= 4094
}

// parseVLANs reads "10,20-30", or "none".
func parseVLANs(s string) ([]int, error) {
	var out []int
	if s == "none" {
		return nil, nil
	}
	for part := range strings.SplitSeq(s, ",") {
		a, b, isRange := strings.Cut(part, "-")
		if !isRange {
			b = a
		}
		first, ok1 := vlan(a)
		last, ok2 := vlan(b)
		if !ok1 || !ok2 || last < first {
			return nil, fmt.Errorf("%q is no list of VLANs", s)
		}
		for i := first; i <= last; i++ {
			out = append(out, i)
		}
	}
	return out, nil
}

// joinVLANs is the opposite, sorted.
func joinVLANs(ids []int) string {
	var parts []string
	for i := 0; i < len(ids); {
		j := i
		for j+1 < len(ids) && ids[j+1] == ids[j]+1 {
			j++
		}
		if j > i {
			parts = append(parts, fmt.Sprintf("%d-%d", ids[i], ids[j]))
		} else {
			parts = append(parts, strconv.Itoa(ids[i]))
		}
		i = j + 1
	}
	return strings.Join(parts, ",")
}

var reVLANRow = regexp.MustCompile(`(?m)^(\d+) +\S`)

// ParseVLANs reads the VLANs of "show vlan brief", without the four every switch has for token ring and FDDI.
func ParseVLANs(text string) map[int]bool {
	out := map[int]bool{}
	for _, m := range reVLANRow.FindAllStringSubmatch(text, -1) {
		if n, ok := vlan(m[1]); ok && usable(n) {
			out[n] = true
		}
	}
	return out
}

func usable(vlan int) bool { return vlan < 1002 || vlan > 1005 }

// negotiates says whether the port has a dynamic mode, which IOS leaves out where it is the default. It is an access
// port until the device on it asks for a trunk.
func (p PortConfig) negotiates() bool {
	const mode = "switchport mode "
	return !p.Trunk && !slices.Contains(p.Lines[mode], mode+"access")
}

// untagged and tagged are what the port carries, of the VLANs that exist. 0: nothing untagged.
func (p PortConfig) carries(exist map[int]bool) (untagged int, tagged map[int]bool) {
	tagged = map[int]bool{}
	if !p.Trunk {
		return p.Access, tagged
	}
	for v := range exist {
		if v != p.Native && (p.Allowed == nil || p.Allowed[v]) {
			tagged[v] = true
		}
	}
	if p.Allowed == nil || p.Allowed[p.Native] {
		untagged = p.Native
	}
	return untagged, tagged
}

var (
	reNotInName    = regexp.MustCompile(`[^\x20-\x7e]|["\\?$;{}]`) // characters that mean something on a command line
	reNotPrintable = regexp.MustCompile(`[^\x20-\x7e]`)
	reSpaces       = regexp.MustCompile(` +`)
	reStandard     = regexp.MustCompile(`^(Port|SFP\+?|SFP28) \d+$`)
)

// cleanName is a port name as an IOS description, "" for UniFi's own names ("Port 3").
func cleanName(s string) string {
	s = strings.TrimSpace(reSpaces.ReplaceAllString(reNotInName.ReplaceAllString(s, ""), " "))
	if len(s) > 200 {
		s = strings.TrimSpace(s[:200])
	}
	if reStandard.MatchString(s) {
		return ""
	}
	return s
}

// Plan is what has to change for the switch to run a config.
type Plan struct {
	VLANs    []int    // to make
	Ports    []string // to change, the uplink last
	Commands []string
	Words    []string // the changes, for the log
	Notes    []string // what of the config is not done
	Refused  []string // why none of it may be done
}

// Empty says whether the switch has the config already.
func (p Plan) Empty() bool { return len(p.Commands) == 0 }

// Rules is what a plan must not do.
type Rules struct {
	Uplink  string
	Protect []string
}

// MakePlan compares a system_cfg with the switch. ports are the short names in UniFi's order, full gives IOS's names.
func MakePlan(systemCfg string, ports []string, full map[string]string, running map[string]PortConfig, exist map[int]bool, rules Rules) Plan {
	cfg := openwrt.ParseCfg(systemCfg)
	var plan Plan
	note := func(format string, args ...any) { plan.Notes = append(plan.Notes, fmt.Sprintf(format, args...)) }
	known, all := map[int]bool{}, map[int]bool{}
	for v := range exist {
		all[v] = true
	}
	for _, v := range cfg.VLANs {
		id, ok := vlan(v.ID)
		if !ok || !usable(id) {
			note("VLAN %q: not a number a Catalyst can use", v.ID)
			continue
		}
		known[id] = true
		if !all[id] {
			all[id] = true
			plan.VLANs = append(plan.VLANs, id)
		}
	}
	slices.Sort(plan.VLANs)
	type change struct {
		lines []string
		words string
	}
	changes := map[string]change{}
	silent := cfg.Silent(len(ports))
	if len(silent) > 0 {
		note("%s", openwrt.SilentNote(silent))
	}
	for i, name := range ports {
		if slices.Contains(silent, i+1) {
			continue
		}
		p, inConfig := cfg.Ports[i+1]
		live, onSwitch := running[name]
		if !onSwitch {
			note("port %d (%s): not in the running config", i+1, name)
			continue
		}
		var lines, words []string
		untagged, tagged, ok := wantedVLANs(cfg, i+1, known)
		noNative := !ok && inConfig && len(known) > 0
		if inConfig {
			if mode := p.Keys["opmode"]; mode != "" && mode != "switch" {
				note("port %d (%s): %q is not translated; its VLANs are left alone", i+1, name, mode)
				ok, noNative = false, false
			}
			if on := p.Keys["status"] != "disabled"; on == live.IsShutdown {
				lines = append(lines, map[bool]string{true: "no shutdown", false: "shutdown"}[on])
				words = append(words, map[bool]string{true: "on", false: "off"}[on])
			}
			// A name UniFi does not have leaves the description: it may be the owner's.
			if n := cleanName(p.Keys["name"]); n != "" && n != cleanName(live.Name) {
				lines = append(lines, "description "+n)
				words = append(words, fmt.Sprintf("name %q", n))
			}
		}
		haveUntagged, haveTagged := live.carries(all)
		for v := range haveTagged { // a VLAN UniFi does not know is not UniFi's to remove
			if !known[v] {
				tagged[v] = true
			}
		}
		if (ok || noNative) && live.Left != "" {
			note("port %d (%s): its VLANs are left alone: %s", i+1, name, live.Left)
		} else if noNative {
			if haveUntagged != 0 || !sameSet(tagged, haveTagged) {
				note("port %d (%s): NOT DONE: it has no native VLAN in UniFi, which is not translated. It keeps untagged VLAN %d, tagged %s", i+1, name,
					haveUntagged, orNone(joinVLANs(sorted(haveTagged))))
			}
		} else if ok {
			if untagged != haveUntagged || !sameSet(tagged, haveTagged) {
				lines = append(vlanLines(live, untagged, sorted(tagged)), lines...)
				words = append(words, fmt.Sprintf("untagged VLAN %d, tagged %s (now %d, %s)", untagged, orNone(joinVLANs(sorted(tagged))),
					haveUntagged, orNone(joinVLANs(sorted(haveTagged)))))
				if name == rules.Uplink && untagged != haveUntagged {
					plan.Refused = append(plan.Refused, fmt.Sprintf("port %d (%s) is the uplink and its untagged VLAN would change from %d to %d",
						i+1, name, haveUntagged, untagged))
				}
			} else if inConfig && live.negotiates() {
				if name == rules.Uplink || slices.Contains(rules.Protect, name) {
					note("port %d (%s): its mode is dynamic, so the device on it could make it a trunk. It is left alone, as the uplink or in protect", i+1, name)
				} else {
					lines = append([]string{"switchport mode access"}, lines...)
					words = append(words, "fixed as an access port (now its mode is dynamic, so the device on it could make it a trunk)")
				}
			}
		}
		if len(lines) == 0 {
			continue
		}
		if name == rules.Uplink && slices.Contains(lines, "shutdown") {
			plan.Refused = append(plan.Refused, fmt.Sprintf("port %d (%s) is the uplink and would be turned off", i+1, name))
		}
		if slices.Contains(rules.Protect, name) {
			plan.Refused = append(plan.Refused, fmt.Sprintf("port %d (%s) is in protect and would change (%s)", i+1, name, strings.Join(words, "; ")))
		}
		changes[name] = change{lines, fmt.Sprintf("port %d (%s): %s", i+1, name, strings.Join(words, "; "))}
	}
	for _, v := range plan.VLANs {
		plan.Commands = append(plan.Commands, fmt.Sprintf("vlan %d", v), "exit")
		plan.Words = append(plan.Words, fmt.Sprintf("make VLAN %d", v))
	}
	for _, name := range append(slices.DeleteFunc(slices.Clone(ports), func(p string) bool { return p == rules.Uplink }), rules.Uplink) {
		if c, ok := changes[name]; ok {
			plan.Ports = append(plan.Ports, name)
			plan.Commands = append(append(append(plan.Commands, "interface "+full[name]), c.lines...), "exit")
			plan.Words = append(plan.Words, c.words)
		}
	}
	return plan
}

// wantedVLANs is what the config puts on a port; not ok when it says nothing usable. IOS has no trunk without a native
// VLAN, so a port with nothing untagged is left alone as well.
func wantedVLANs(cfg openwrt.Cfg, idx int, known map[int]bool) (untagged int, tagged map[int]bool, ok bool) {
	tagged = map[int]bool{}
	p := cfg.Ports[idx]
	for _, v := range cfg.VLANs {
		id, _ := vlan(v.ID)
		if !known[id] {
			continue
		}
		mode := v.Mode
		if p != nil && p.VLANModes[v.Index] != "" {
			mode = p.VLANModes[v.Index]
		}
		switch mode {
		case "untagged":
			untagged = id
		case "tagged":
			tagged[id] = true
		}
	}
	if p != nil {
		if id, valid := vlan(p.Keys["pvid"]); valid && known[id] {
			untagged = id
		}
	}
	delete(tagged, untagged)
	return untagged, tagged, untagged != 0
}

// vlanLines puts a port on its VLANs. The mode comes after the VLANs it needs.
func vlanLines(live PortConfig, untagged int, tagged []int) []string {
	if len(tagged) == 0 {
		out := []string{fmt.Sprintf("switchport access vlan %d", untagged), "switchport mode access"}
		for _, start := range []string{"switchport trunk native vlan ", "switchport trunk allowed vlan "} {
			if len(live.Lines[start]) > 0 {
				out = append(out, "no "+strings.TrimSpace(start))
			}
		}
		return out
	}
	all := append([]int{untagged}, tagged...)
	slices.Sort(all)
	out := []string{fmt.Sprintf("switchport trunk native vlan %d", untagged)}
	for i, part := range chunks(joinVLANs(all)) {
		out = append(out, "switchport trunk allowed vlan "+map[bool]string{true: "", false: "add "}[i == 0]+part)
	}
	return append(out, "switchport mode trunk", "switchport nonegotiate") // no DTP frames toward switches that do not speak it
}

// chunks cuts a list of VLANs into lines that IOS takes.
func chunks(list string) []string {
	parts, out := strings.Split(list, ","), []string{}
	for c := range slices.Chunk(parts, 20) {
		out = append(out, strings.Join(c, ","))
	}
	return out
}

// sendable is a port's lines as they can be put back. A description may hold what may not be sent (an "ü"): that is
// left out, or one description would keep every other line of an undo from being sent.
func sendable(lines []string) []string {
	out := slices.Clone(lines)
	for i, l := range out {
		if d, ok := strings.CutPrefix(l, "description "); ok && !allowed.MatchString(l) {
			d = strings.TrimSpace(reNotPrintable.ReplaceAllString(d, ""))
			out[i] = "description " + strings.TrimSpace(d[:min(len(d), 240)])
		}
	}
	return slices.DeleteFunc(out, func(l string) bool { return l == "description " })
}

// undoCommands takes ports back to their lines in before, and removes the VLANs made since.
func undoCommands(before, now map[string]PortConfig, ports []string, full map[string]string, made []int) []string {
	var out []string
	for _, name := range ports {
		var lines []string
		for _, o := range owned {
			was, is := sendable(before[name].Lines[o.start]), sendable(now[name].Lines[o.start])
			if slices.Equal(was, is) {
				continue
			}
			lines = append(lines, o.reset)
			lines = append(lines, was...)
		}
		if len(lines) > 0 {
			out = append(append(append(out, "interface "+full[name]), lines...), "exit")
		}
	}
	for _, v := range made {
		out = append(out, fmt.Sprintf("no vlan %d", v))
	}
	return out
}

func sorted(set map[int]bool) []int {
	out := make([]int, 0, len(set))
	for v := range set {
		out = append(out, v)
	}
	slices.Sort(out)
	return out
}

func sameSet(a, b map[int]bool) bool { return slices.Equal(sorted(a), sorted(b)) }

func orNone(s string) string {
	if s == "" {
		return "none"
	}
	return s
}

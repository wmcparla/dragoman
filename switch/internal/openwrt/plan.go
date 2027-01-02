package openwrt

import (
	"fmt"
	"slices"
	"strconv"
	"strings"
)

// Takeover is the sections the agent deletes on its first real apply, each with the agent section that replaces it: the
// bridge `switch` and the VLAN `lan_vlan` OpenWrt makes on a switch, and the names a hand-made config may have used, a
// second VLAN and a device section per port (docs/switch.md, "Takeover"). Their MAC is carried over (Carried). A section outside this list that clashes
// with the agent's makes the apply refuse, and nothing is deleted.
func Takeover(l Layout) map[string]string {
	m := map[string]string{"switch": Prefix + BridgeDevice, "lan_vlan": "", "trusted_vlan": ""}
	for _, dev := range l.Netdevs() {
		m["port_"+dev] = Prefix + dev
	}
	return m
}

// Claim is how the settings and the log name a section that can clash: "vlan 20" or "device lan3". Not by its uci name: many
// have none, and the number in @device[2] moves when another section goes.
func Claim(s *ShowSection) string {
	if s.Type == "bridge-vlan" {
		return "vlan " + s.Get("vlan")
	}
	return s.Type + " " + s.Get("name")
}

// Carried is the options kept from the section an agent section replaces (its own earlier copy, or the hand-made
// one it takes over) when the controller's config does not set them: the MAC address the bridge and its ports use.
var Carried = []string{"macaddr"}

// ManagementInterface is the interface the agent never writes: the switch's own address, on the bridge VLAN device
// switch.<vid>.
const ManagementInterface = "lan"

// Plan is how to get from the switch's network config to the controller's.
type Plan struct {
	Sections  []Section // the agent's sections as they will be, carried options included
	TakenOver []string  // hand-made sections deleted
	Stale     []string  // agent sections deleted that the config no longer has
	Changed   []string  // agent sections written whose content differs from the switch's
	Batch     string    // `uci batch` text; empty when nothing changes

	Others []ConfigPlan // the other configs that change (routing)
}

// Empty says the switch already has the controller's config.
func (p Plan) Empty() bool { return p.Batch == "" && len(p.Others) == 0 }

// AllBatches is the `uci batch` text of every config that changes.
func (p Plan) AllBatches() string {
	out := p.Batch
	for _, o := range p.Others {
		out += o.Batch
	}
	return out
}

// AllChanged is the sections written, those of other configs than network with the config's name.
func (p Plan) AllChanged() []string {
	out := slices.Clone(p.Changed)
	for _, o := range p.Others {
		out = append(out, o.Changed...)
	}
	return out
}

// Routed is the netdevs of the networks the switch will route.
func (p Plan) Routed() []string {
	var out []string
	for _, s := range p.Sections {
		if strings.HasPrefix(s.Name, RoutedDevicePrefix) {
			out = append(out, s.Get("name")...)
		}
	}
	return out
}

// MakePlan compares the rendered sections with the switch's config. It refuses (error, nothing to apply) when a
// section that is not the agent's would clash with one of the agent's (a device of the same name, a VLAN on the
// same bridge) and is neither in Takeover nor given to the agent in the settings (given, each a Claim). A given VLAN that the
// controller does not have is refused too: taking it over would only delete it.
func MakePlan(desired []Section, l Layout, given []string, cur Show) (Plan, error) {
	takeover := Takeover(l)
	names := map[string]string{} // device names the agent writes, and their sections
	vlans := map[string]bool{}
	for _, s := range desired {
		switch s.Type {
		case "device":
			if n := s.Get("name"); len(n) == 1 {
				names[n[0]] = s.Name
			}
		case "bridge-vlan":
			vlans[strings.Join(s.Get("vlan"), " ")] = true
		}
	}
	var plan Plan
	var refused, settings, missing []string
	for _, name := range cur.Order {
		s := cur.Sections[name]
		if strings.HasPrefix(name, Prefix) {
			continue
		}
		clash := (s.Type == "device" && names[s.Get("name")] != "") ||
			(s.Type == "bridge-vlan" && s.Get("device") == BridgeDevice)
		if !clash {
			continue
		}
		_, known := takeover[name]
		claim := Claim(s)
		switch {
		case known:
		case !slices.Contains(given, claim):
			refused = append(refused, fmt.Sprintf("network.%s (%s)", name, claim))
			if line := fmt.Sprintf("list takeover '%s'", claim); !slices.Contains(settings, line) {
				settings = append(settings, line)
			}
			continue
		case s.Type == "bridge-vlan" && !vlans[s.Get("vlan")]:
			missing = append(missing, s.Get("vlan"))
			continue
		default:
			takeover[name] = names[s.Get("name")] // "" for a VLAN: nothing to carry
		}
		plan.TakenOver = append(plan.TakenOver, name)
	}
	if len(refused) > 0 {
		return Plan{}, fmt.Errorf("not the agent's and not in its takeover list, so not deleted: %s; to let the controller "+
			"replace them, make the VLANs in the controller first, then add to the agent's settings: %s",
			strings.Join(refused, ", "), strings.Join(settings, ", "))
	}
	if len(missing) > 0 {
		return Plan{}, fmt.Errorf("the settings give VLAN %s to the controller, which has no such network, so it would only be "+
			"deleted: make the network in the controller, or remove the VLAN by hand", strings.Join(missing, ", "))
	}

	sources := map[string][]string{} // agent section -> sections it may carry options from, first wins
	for _, s := range desired {
		sources[s.Name] = []string{s.Name}
	}
	for _, old := range plan.TakenOver {
		if to := takeover[old]; to != "" {
			sources[to] = append(sources[to], old)
		}
	}
	var lines []string
	for _, old := range deleteOrder(plan.TakenOver) {
		lines = append(lines, "delete "+Config+"."+old)
	}
	for _, name := range cur.Order {
		if strings.HasPrefix(name, Prefix) && !slices.ContainsFunc(desired, func(s Section) bool { return s.Name == name }) {
			plan.Stale = append(plan.Stale, name)
			lines = append(lines, "delete "+Config+"."+name)
		}
	}
	for _, s := range desired {
		s = carry(s, sources[s.Name], cur)
		plan.Sections = append(plan.Sections, s)
		have := cur.Sections[s.Name]
		if have != nil && same(s, have) {
			continue
		}
		plan.Changed = append(plan.Changed, s.Name)
		l, err := s.Lines()
		if err != nil {
			return Plan{}, err
		}
		if have == nil {
			l = l[1:] // nothing to delete: uci batch would stop at the error
		}
		lines = append(lines, l...)
	}
	if len(lines) > 0 {
		plan.Batch = strings.Join(lines, "\n") + "\n"
	}
	return plan, nil
}

// deleteOrder puts the sections without a name (@device[2]) first and the last of them first: each delete moves the numbers
// of those of its type after it, whether it has a name or not.
func deleteOrder(names []string) []string {
	var numbered, named []string
	for _, n := range names {
		if strings.HasPrefix(n, "@") {
			numbered = append(numbered, n)
		} else {
			named = append(named, n)
		}
	}
	slices.Reverse(numbered)
	return append(numbered, named...)
}

// carry adds the Carried options a section does not set, from the first source on the switch that has them.
func carry(s Section, sources []string, cur Show) Section {
	s.Options = slices.Clone(s.Options)
	for _, key := range Carried {
		if s.Get(key) != nil {
			continue
		}
		for _, src := range sources {
			if have := cur.Sections[src]; have != nil && have.Get(key) != "" {
				s.Options = append(s.Options, Option{Key: key, Values: []string{have.Get(key)}})
				break
			}
		}
	}
	// A port that waited for 802.1X is told that it does not any more: netifd keeps an `auth '1'` it has once read when the
	// option is gone, and takes the port's VLANs away the next time its link goes down.
	if have := cur.Sections[s.Name]; have != nil && s.Type == "device" && have.Get("auth") != "" && s.Get("auth") == nil {
		s.Options = append(s.Options, Option{Key: "auth", Values: []string{"0"}})
	}
	return s
}

// same says the switch's section has exactly the options the agent would write. An empty list (a VLAN with no
// ports) is no option at all on the switch.
func same(s Section, have *ShowSection) bool {
	if have.Type != s.Type {
		return false
	}
	n := 0
	for _, o := range s.Options {
		if len(o.Values) == 0 {
			continue
		}
		n++
		if !slices.Equal(have.Options[o.Key], o.Values) {
			return false
		}
	}
	return n == len(have.Options)
}

// ManagementProblem says why applying the sections would cut the switch's own management path, or "" when it
// would not: the management interface must sit on switch.<vid>, the config must carry that VLAN, the uplink port
// must be in it and must stay enabled.
func ManagementProblem(sections []Section, cur Show, uplink string) string {
	lan := cur.Sections[ManagementInterface]
	if lan == nil {
		return fmt.Sprintf("network.%s does not exist; the agent needs it to know the management VLAN", ManagementInterface)
	}
	dev := lan.Get("device")
	rest, ok := strings.CutPrefix(dev, BridgeDevice+".")
	vid, err := strconv.Atoi(rest)
	if !ok || err != nil || !vidInRange(vid) {
		return fmt.Sprintf("network.%s.device is %q, not %s.<vlan id>; the management VLAN is unknown", ManagementInterface, dev, BridgeDevice)
	}
	var vlan *Section
	port := uplink // the bridge port the uplink is, or is a member of
	for i, s := range sections {
		if slices.Equal(s.Get("type"), []string{"bonding"}) && slices.Contains(s.Get("ports"), uplink) {
			port = s.Get("name")[0]
		}
		if s.Type == "bridge-vlan" && slices.Equal(s.Get("vlan"), []string{strconv.Itoa(vid)}) {
			vlan = &sections[i]
		}
		if s.Type == "device" && slices.Equal(s.Get("name"), []string{uplink}) && slices.Equal(s.Get("enabled"), []string{"0"}) {
			return fmt.Sprintf("the config disables the uplink port %s", uplink)
		}
	}
	if vlan == nil {
		return fmt.Sprintf("the config has no VLAN %d, the management VLAN (network.%s on %s)", vid, ManagementInterface, dev)
	}
	if !slices.ContainsFunc(vlan.Get("ports"), func(p string) bool { return strings.HasPrefix(p, port+":") }) {
		return fmt.Sprintf("the config leaves the uplink port %s out of VLAN %d, the management VLAN", uplink, vid)
	}
	return ""
}

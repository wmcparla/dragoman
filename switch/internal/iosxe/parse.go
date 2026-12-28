package iosxe

import (
	"fmt"
	"net"
	"regexp"
	"strconv"
	"strings"
)

// Interface is one entry of "show interfaces".
type Interface struct {
	Name        string // as IOS writes it in full: TenGigabitEthernet1/0/37
	Description string
	Enabled     bool
	Up          bool
	ErrDisabled bool
	Speed       int // Mbit/s, 0 when down or not said
	FullDuplex  bool
	AutoNeg     bool
	MTU         int
	Media       string // "media type is ...", as IOS says it

	RxBytes, RxPackets, RxErrors, RxDropped, RxMulticast uint64
	TxBytes, TxPackets, TxErrors, TxDropped              uint64
}

var (
	reHead   = regexp.MustCompile(`^(\S+) is (administratively down|up|down), line protocol is (up|down)(.*)$`)
	reMTU    = regexp.MustCompile(`^MTU (\d+) bytes`)
	reLink   = regexp.MustCompile(`^(Full|Half|Auto)-duplex, (\S+?),? link type is (\S+?),(?:.*?)media type is (.*)$`)
	reSpeed  = regexp.MustCompile(`^(\d+(?:\.\d+)?)([MG])b/s$`)
	reDrops  = regexp.MustCompile(`^Input queue: \d+/\d+/(\d+)/\d+ .*Total output drops: (\d+)`)
	reIn     = regexp.MustCompile(`^(\d+) packets input, (\d+) bytes`)
	reMcast  = regexp.MustCompile(`^Received \d+ broadcasts \((\d+) (?:IP )?multicasts?\)`)
	reInErr  = regexp.MustCompile(`^(\d+) input errors`)
	reOut    = regexp.MustCompile(`^(\d+) packets output, (\d+) bytes`)
	reOutErr = regexp.MustCompile(`^(\d+) output errors`)
)

func number(s string) uint64 {
	n, _ := strconv.ParseUint(s, 10, 64)
	return n
}

// ParseInterfaces reads "show interfaces".
func ParseInterfaces(text string) []Interface {
	var out []Interface
	var cur *Interface
	for raw := range strings.Lines(text) {
		line := strings.TrimSpace(raw)
		if !strings.HasPrefix(raw, " ") {
			m := reHead.FindStringSubmatch(line)
			if m == nil {
				continue
			}
			out = append(out, Interface{Name: m[1], Enabled: m[2] != "administratively down", Up: m[2] == "up" && m[3] == "up",
				ErrDisabled: strings.Contains(m[4], "err-disabled")})
			cur = &out[len(out)-1]
			continue
		}
		if cur == nil {
			continue
		}
		if d, ok := strings.CutPrefix(line, "Description: "); ok {
			cur.Description = d
			continue
		}
		if m := reMTU.FindStringSubmatch(line); m != nil {
			cur.MTU, _ = strconv.Atoi(m[1])
		} else if m := reLink.FindStringSubmatch(line); m != nil {
			cur.FullDuplex, cur.AutoNeg, cur.Media = m[1] == "Full", m[3] == "auto", m[4]
			if cur.Up {
				cur.Speed = speed(strings.TrimSuffix(m[2], ","))
			}
		} else if m := reDrops.FindStringSubmatch(line); m != nil {
			cur.RxDropped, cur.TxDropped = number(m[1]), number(m[2])
		} else if m := reIn.FindStringSubmatch(line); m != nil {
			cur.RxPackets, cur.RxBytes = number(m[1]), number(m[2])
		} else if m := reMcast.FindStringSubmatch(line); m != nil {
			cur.RxMulticast = number(m[1])
		} else if m := reInErr.FindStringSubmatch(line); m != nil {
			cur.RxErrors = number(m[1])
		} else if m := reOut.FindStringSubmatch(line); m != nil {
			cur.TxPackets, cur.TxBytes = number(m[1]), number(m[2])
		} else if m := reOutErr.FindStringSubmatch(line); m != nil {
			cur.TxErrors = number(m[1])
		}
	}
	return out
}

// speed is "1000Mb/s", "10Gb/s" or "2.5Gb/s" in Mbit/s, 0 for anything else (Auto-speed).
func speed(s string) int {
	m := reSpeed.FindStringSubmatch(s)
	if m == nil {
		return 0
	}
	f, _ := strconv.ParseFloat(m[1], 64)
	if m[2] == "G" {
		f *= 1000
	}
	return int(f)
}

// names are IOS's short interface names; the short form is what the MAC and LLDP tables use.
var names = map[string]string{"GigabitEthernet": "Gi", "TwoGigabitEthernet": "Tw", "FiveGigabitEthernet": "Fi",
	"TenGigabitEthernet": "Te", "TwentyFiveGigE": "Twe", "FortyGigabitEthernet": "Fo", "HundredGigE": "Hu"}

var rePhysical = regexp.MustCompile(`^([A-Za-z]+)(\d+/\d+/\d+)$`)

// Short is a switch port's short name ("Te1/0/37") from either form, "" for what is not a switch port: a VLAN, a
// channel, or the management port GigabitEthernet0/0, whose name has two numbers.
func Short(name string) string {
	m := rePhysical.FindStringSubmatch(name)
	if m == nil {
		return ""
	}
	if s, ok := names[m[1]]; ok {
		return s + m[2]
	}
	for _, s := range names {
		if s == m[1] {
			return name
		}
	}
	return ""
}

// MAC is one learned address.
type MAC struct {
	Address string
	VLAN    int
	Port    string // short name; "Po1" for a channel
	Static  bool
}

// ParseMACs reads "show mac address-table". The switch's own addresses (port CPU, VLAN All) are left out.
func ParseMACs(text string) []MAC {
	var out []MAC
	for line := range strings.Lines(text) {
		f := strings.Fields(line)
		if len(f) != 4 {
			continue
		}
		vlan, err := strconv.Atoi(f[0])
		addr := macAddress(f[1])
		if err != nil || addr == "" || f[3] == "CPU" || (f[2] != "DYNAMIC" && f[2] != "STATIC") {
			continue
		}
		out = append(out, MAC{Address: addr, VLAN: vlan, Port: f[3], Static: f[2] == "STATIC"})
	}
	return out
}

// macAddress is a MAC address in any usual form as 02:00:00:00:00:01, or "".
func macAddress(s string) string {
	hw, err := net.ParseMAC(s)
	if err != nil || len(hw) != 6 {
		return ""
	}
	return hw.String()
}

// Neighbour is one LLDP neighbour that names itself by a MAC address.
type Neighbour struct {
	Local, Chassis, PortID, PortDescr string
}

// ParseLLDP reads "show lldp neighbors detail". A neighbour with another kind of chassis ID (an address, a name) is left
// out: the controller matches devices by MAC.
//
// A neighbour writes its own name and description, over several lines if it likes, and those can look like more entries.
// Within an entry the first line of a kind counts, as IOS writes the port and the chassis ID before any such text. More
// entries than IOS counts at the end are an error: which of them are real cannot be told.
func ParseLLDP(text string) ([]Neighbour, error) {
	var out []Neighbour
	var cur Neighbour
	entries, total := 0, -1
	seen := map[string]bool{}
	add := func() {
		if seen["Local Intf"] {
			entries++
		}
		clear(seen)
		if cur.Local != "" && cur.Chassis != "" {
			out = append(out, cur)
		}
		cur = Neighbour{}
	}
	for line := range strings.Lines(text) {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "----------") {
			add()
			continue
		}
		key, value, ok := strings.Cut(line, ": ")
		if key == "Total entries displayed" { // the last one is IOS's
			if n, err := strconv.Atoi(strings.TrimSpace(value)); err == nil {
				total = n
			}
		}
		if !ok || seen[key] {
			continue
		}
		seen[key] = true
		switch key {
		case "Local Intf":
			cur.Local = Short(value)
		case "Chassis id":
			cur.Chassis = macAddress(value)
		case "Port id":
			cur.PortID = value
		case "Port Description":
			cur.PortDescr = value
		}
	}
	add()
	if total >= 0 && entries > total {
		return nil, fmt.Errorf("%d entries where IOS counts %d: a neighbour's text looks like an entry", entries, total)
	}
	return out, nil
}

// Version is what the agent uses of "show version".
type Version struct {
	Release, Model, Hostname string
	Uptime                   int64 // seconds, to the minute
}

var (
	reRelease = regexp.MustCompile(`(?m)^Cisco IOS .*Version ([^\s,]+)`)
	reUptime  = regexp.MustCompile(`(?m)^(\S+) uptime is (.+)$`)
	reModel   = regexp.MustCompile(`(?m)^[Cc]isco (\S+) \(.*\) processor`)
	reSpan    = regexp.MustCompile(`(\d+) (year|week|day|hour|minute)s?`)
)

var spans = map[string]int64{"year": 365 * 86400, "week": 7 * 86400, "day": 86400, "hour": 3600, "minute": 60}

// ParseVersion reads "show version".
func ParseVersion(text string) Version {
	var v Version
	if m := reRelease.FindStringSubmatch(text); m != nil {
		v.Release = m[1]
	}
	if m := reModel.FindStringSubmatch(text); m != nil {
		v.Model = m[1]
	}
	if m := reUptime.FindStringSubmatch(text); m != nil {
		v.Hostname = m[1]
		for _, s := range reSpan.FindAllStringSubmatch(m[2], -1) {
			n, _ := strconv.ParseInt(s[1], 10, 64)
			v.Uptime += n * spans[s[2]]
		}
	}
	return v
}

var reCopper = regexp.MustCompile(`^(\d[\d./GM]*)Base-?TX?$`)

// media is a port's media and top speed for the inform. IOS names a multigigabit port TenGigabitEthernet like an SFP+
// cage; its media type tells them apart ("100/1000/2.5G/5G/10GBaseTX" against "SFP-10GBase-SR" or "Not Present").
func media(i Interface) (copper bool, top int) {
	if m := reCopper.FindStringSubmatch(i.Media); m != nil {
		last := m[1][strings.LastIndex(m[1], "/")+1:]
		if g, ok := strings.CutSuffix(last, "G"); ok {
			f, _ := strconv.ParseFloat(g, 64)
			return true, int(f * 1000)
		}
		n, _ := strconv.Atoi(strings.TrimSuffix(last, "M"))
		return true, n
	}
	switch {
	case strings.HasPrefix(i.Name, "Gi"):
		// Without a media type it is one of the many copper ports; an empty or filled SFP slot says so.
		return i.Media == "" || i.Media == "unknown", 1000
	case strings.HasPrefix(i.Name, "Two"), strings.HasPrefix(i.Name, "Five"):
		return true, map[bool]int{true: 2500, false: 5000}[strings.HasPrefix(i.Name, "Two")]
	case strings.HasPrefix(i.Name, "Twenty"):
		return false, 25000
	case strings.HasPrefix(i.Name, "Forty"):
		return false, 40000
	case strings.HasPrefix(i.Name, "Hundred"):
		return false, 100000
	}
	return false, 10000
}

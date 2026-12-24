package openwrt

import (
	"fmt"
	"maps"
	"net/netip"
	"regexp"
	"slices"
	"strconv"
	"time"
)

// The 802.1X modes of a port (switch.port.N.dot1x.mode).
const (
	Dot1XForceAuthorized   = "force_authorized"   // the port is open
	Dot1XForceUnauthorized = "force_unauthorized" // the port takes nothing in
	Dot1XAuto              = "auto"               // Credentials: one host that authenticates opens the port to all
	Dot1XMultiHost         = "multi_host"         // Multiple Credentials: each host authenticates
	Dot1XMACBased          = "mac_based"          // MAC Address: each host authenticates, or is known by its address
)

// minIdle is the shortest idle timeout: asking whether a host is there costs it a frame (docs/switch.md, "802.1X").
const minIdle = time.Minute

// Dot1XServer is one RADIUS server. It prints without its secret.
type Dot1XServer struct {
	Addr   netip.AddrPort
	Secret string
}

func (s Dot1XServer) String() string   { return s.Addr.String() }
func (s Dot1XServer) GoString() string { return s.Addr.String() }

// Dot1XPort is one port 802.1X controls.
type Dot1XPort struct {
	Index  int
	Mode   string        // never force_authorized: such a port is not controlled
	Idle   time.Duration // how long a host may be silent; 0: for ever
	Native int           // the port's own VLANs, 0 for no native one
	Tagged []int
	// Allow is port security's list if the port has it: nobody else gets in by authenticating. nil: no list.
	Allow []string
}

// Dot1X is the 802.1X part of a system_cfg.
type Dot1X struct {
	Servers  []Dot1XServer
	Ports    map[string]Dot1XPort // the controlled ports, by netdev
	Assigned bool                 // a VLAN in the server's answer places the port
	Fallback int                  // the VLAN of hosts that fail or do not speak 802.1X; 0: none
	VLANs    []int                // the VLANs the switch carries
	Secured  map[string]string    // the addresses port security allows, each with its port's netdev
}

// dot1xCfg is switch.dot1x.* and switch.radius.auth.N.*, as sent.
type dot1xCfg struct {
	Status, DynVLAN, GuestVLAN string
	Servers                    map[int]map[string]string // ip, port, secret
}

var reRadius = regexp.MustCompile(`^switch\.radius\.auth\.(\d+)\.(ip|port|secret)$`)

func parseDot1X(kv map[string]string) dot1xCfg {
	d := dot1xCfg{Status: kv["switch.dot1x.status"], DynVLAN: kv["switch.dot1x.dynvlan"], GuestVLAN: kv["switch.dot1x.guest_vlan"],
		Servers: map[int]map[string]string{}}
	for k, v := range kv {
		if m := reRadius.FindStringSubmatch(k); m != nil {
			n, _ := strconv.Atoi(m[1])
			if d.Servers[n] == nil {
				d.Servers[n] = map[string]string{}
			}
			d.Servers[n][m[2]] = v
		}
	}
	return d
}

// Dot1XOn says whether 802.1X is on at all.
func (c Cfg) Dot1XOn() bool { return c.dot1x.Status == "enabled" }

// dot1xMode is a port's mode, "" for one 802.1X does not control. An unknown mode closes the port.
func (c Cfg) dot1xMode(idx int) string {
	mode := c.port(idx).Keys["dot1x.mode"]
	if c.dot1x.Status != "enabled" || mode == "" || mode == Dot1XForceAuthorized {
		return ""
	}
	if slices.Contains([]string{Dot1XAuto, Dot1XMultiHost, Dot1XMACBased}, mode) {
		return mode
	}
	return Dot1XForceUnauthorized
}

// OpenDot1X is cfg with the ports left open that cannot be controlled: the uplinks (the switch above does not
// authenticate, so every port would go with it), a mirror destination and a member of an aggregation.
func (c Cfg) OpenDot1X(l Layout, uplinks []string, notes *[]string) Cfg {
	ports := map[int]*Port{}
	for idx, p := range c.Ports {
		ports[idx] = p
		mode, why := c.dot1xMode(idx), ""
		switch {
		case mode == "":
			continue
		case slices.Contains(uplinks, l.Netdev(idx)):
			why = "an uplink"
		case p.Keys["opmode"] == "mirror":
			why = "a mirror destination"
		case p.Keys["opmode"] == "aggregate":
			why = "a port of an aggregation"
		default:
			continue
		}
		q := *p
		q.Keys = maps.Clone(p.Keys)
		q.Keys["dot1x.mode"] = Dot1XForceAuthorized
		ports[idx] = &q
		if notes != nil {
			*notes = append(*notes, fmt.Sprintf("port %d: 802.1X (%s) not possible on %s; the port stays open", idx, mode, why))
		}
	}
	c.Ports = ports
	return c
}

// Dot1XConfig is the 802.1X of a system_cfg after OpenDot1X. Without a usable server controlled ports admit nobody.
func Dot1XConfig(c Cfg, l Layout, notes *[]string) Dot1X {
	d := Dot1X{Ports: map[string]Dot1XPort{}, Secured: map[string]string{}, Assigned: c.dot1x.DynVLAN == "enabled"}
	if c.dot1x.Status != "enabled" {
		return d
	}
	var all []string // SecuredPorts' notes are port security's to log
	secured := SecuredPorts(c, l, nil, &all)
	for dev, a := range secured {
		for _, m := range a.MACs {
			d.Secured[m] = dev
		}
	}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		mode := c.dot1xMode(idx)
		if mode == "" {
			continue
		}
		if raw := c.port(idx).Keys["dot1x.mode"]; raw != mode {
			*notes = append(*notes, fmt.Sprintf("port %d: 802.1X mode %q not known; the port admits nobody", idx, raw))
		}
		p := Dot1XPort{Index: idx, Mode: mode}
		if native, has, tagged, err := PortVLANs(c, idx); err == nil {
			if has && vidInRange(native) {
				p.Native = native
			}
			p.Tagged = slices.DeleteFunc(tagged, func(v int) bool { return !vidInRange(v) })
		}
		if mode == Dot1XMACBased {
			raw := c.port(idx).Keys["dot1x.idle_timeout"]
			if s, err := strconv.Atoi(raw); err == nil && s >= 1 && s <= 65535 {
				p.Idle = max(time.Duration(s)*time.Second, minIdle)
				if p.Idle == minIdle && s < 60 {
					*notes = append(*notes, fmt.Sprintf("port %d: 802.1X idle timeout %d s: 60 s used", idx, s))
				}
			} else if raw != "" && raw != "0" {
				*notes = append(*notes, fmt.Sprintf("port %d: 802.1X idle timeout %q not possible (1 to 65535 s); none", idx, raw))
			}
		}
		if a, ok := secured[l.Netdev(idx)]; ok {
			p.Allow = append([]string{}, a.MACs...)
		}
		d.Ports[l.Netdev(idx)] = p
	}
	for _, v := range c.VLANs {
		if id, err := strconv.Atoi(v.ID); err == nil && vidInRange(id) {
			d.VLANs = append(d.VLANs, id)
		}
	}
	if raw := c.dot1x.GuestVLAN; raw != "" {
		if id, err := strconv.Atoi(raw); err == nil && slices.Contains(d.VLANs, id) {
			d.Fallback = id
		} else {
			*notes = append(*notes, fmt.Sprintf("802.1X fallback VLAN %q is not one of the switch's; none", raw))
		}
	}
	for _, n := range slices.Sorted(maps.Keys(c.dot1x.Servers)) {
		raw := c.dot1x.Servers[n]
		ip, err := netip.ParseAddr(raw["ip"])
		port, err2 := uint64(1812), error(nil)
		if raw["port"] != "" {
			port, err2 = strconv.ParseUint(raw["port"], 10, 16)
		}
		// The secret stays out of the note.
		if err != nil || err2 != nil || port == 0 || raw["secret"] == "" || len(raw["secret"]) > 255 {
			*notes = append(*notes, fmt.Sprintf("RADIUS server %d (%q) not usable: it needs an address, a port and a secret of 1 to 255 characters", n, raw["ip"]))
			continue
		}
		d.Servers = append(d.Servers, Dot1XServer{Addr: netip.AddrPortFrom(ip.Unmap(), uint16(port)), Secret: raw["secret"]})
	}
	if len(d.Servers) == 0 && len(d.Ports) > 0 {
		*notes = append(*notes, "802.1X is on without a usable RADIUS server: controlled ports admit nobody")
	}
	return d
}

package agent

import (
	"net/netip"
	"slices"
	"strconv"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/bridge"
)

// maxHostRoutes is the hosts the agent gives a route of their own: the RTL930x's table has 1536 places, and the driver
// needs some for the switch's own addresses. The rest are routed by the processor.
const maxHostRoutes = 1400

// syncHosts gives every host seen on a routed network a route of its own, which is what the realtek driver can put in the
// chip (docs/switch.md, "Routing in the chip"). Only between networks that may all reach each other: one in the chip
// passes no firewall. devices is the routed networks while the firewall holds, and none otherwise.
func (a *Agent) syncHosts(devices []string) {
	have, err := a.host.HostRoutes()
	if err != nil {
		a.logOnce("hosts", "host routes not read: %v", err)
		return
	}
	a.logOnce("hosts", "")
	want := map[bridge.HostRoute]bool{}
	left := 0
	if a.cfg.L3Offload && len(devices) > 0 {
		devices = slices.DeleteFunc(slices.Clone(devices), a.show.Isolated)
		for _, h := range parseARP(a.tel.File("proc/net/arp")) {
			switch {
			case !slices.Contains(devices, h.Dev):
			case len(want) == maxHostRoutes:
				left++
			default:
				want[h] = true
			}
		}
	}
	set := func(h bridge.HostRoute, on bool) {
		if err := a.host.SetHostRoute(h, on); err != nil {
			a.logOnce("host "+h.Dev, "%s: %v", h.Dev, err)
		}
	}
	// What goes comes first: an address that moved to another network has one route.
	inChip := 0
	for h, offloaded := range have {
		if !want[h] {
			set(h, false)
		} else if offloaded {
			inChip++
		}
	}
	for h := range want {
		if _, ok := have[h]; !ok {
			set(h, true)
		}
	}
	if left > 0 {
		a.logOnce("hosts left", "routing: more than %d hosts on the routed networks; the processor routes to the others", maxHostRoutes)
	} else {
		a.logOnce("hosts left", "")
	}
	switch {
	case len(devices) == 0:
		a.logOnce("in chip", "")
	case !a.cfg.L3Offload:
		a.logOnce("in chip", "routing: by the processor (l3_offload is 0)")
	case len(have) == 0:
	case inChip == 0:
		a.logOnce("in chip", "routing: by the processor: the switch driver has taken none of its host routes")
	default:
		a.logOnce("in chip", "routing: between hosts in the chip")
	}
}

// parseARP is the hosts of /proc/net/arp whose address is known.
func parseARP(text string) []bridge.HostRoute {
	var out []bridge.HostRoute
	for _, line := range strings.Split(text, "\n") {
		f := strings.Fields(line) // address, hardware type, flags, MAC, mask, device
		if len(f) != 6 {
			continue
		}
		ip, err := netip.ParseAddr(f[0])
		flags, ferr := strconv.ParseUint(strings.TrimPrefix(f[2], "0x"), 16, 32)
		if err != nil || ferr != nil || !ip.Is4() || flags&2 == 0 || f[3] == "00:00:00:00:00:00" {
			continue
		}
		out = append(out, bridge.HostRoute{Dev: f[5], IP: ip})
	}
	return out
}

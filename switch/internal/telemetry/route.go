package telemetry

import (
	"encoding/binary"
	"encoding/hex"
	"fmt"
	"net/netip"
	"strconv"
	"strings"
)

// Route is the IPv4 default route; its fields are "" when there is none or the gateway's MAC is not known.
type Route struct{ Netdev, Gateway, MAC string }

// DefaultRoute reads /proc/net/route, and the gateway's MAC from /proc/net/arp.
func (r Reader) DefaultRoute() Route {
	var out Route
	for line := range strings.Lines(r.readTrim("proc/net/route")) {
		f := strings.Fields(line)
		if len(f) < 8 || f[1] != "00000000" || f[7] != "00000000" || f[2] == "00000000" {
			continue
		}
		n, err := strconv.ParseUint(f[2], 16, 32) // the address as the CPU keeps a network-order word
		if err != nil {
			continue
		}
		b := nativeBytes(uint32(n))
		out.Netdev, out.Gateway = f[0], netip.AddrFrom4(b).String()
		break
	}
	for line := range strings.Lines(r.readTrim("proc/net/arp")) {
		if f := strings.Fields(line); len(f) > 3 && f[0] == out.Gateway && f[3] != "00:00:00:00:00:00" {
			out.MAC = f[3]
		}
	}
	return out
}

// IPv6 is a netdev's IPv6 addresses with their prefix lengths, from /proc/net/if_inet6.
func (r Reader) IPv6(netdev string) []string {
	out := []string{}
	for line := range strings.Lines(r.readTrim("proc/net/if_inet6")) {
		f := strings.Fields(line)
		if len(f) < 6 || f[5] != netdev || len(f[0]) != 32 {
			continue
		}
		var a [16]byte
		bits, err := strconv.ParseUint(f[2], 16, 8)
		if _, e := hex.Decode(a[:], []byte(f[0])); e != nil || err != nil {
			continue
		}
		out = append(out, fmt.Sprintf("%s/%d", netip.AddrFrom16(a), bits))
	}
	return out
}

// Counters is one netdev's counters, all 0 when it is not there.
func (r Reader) Counters(netdev string) Counters {
	all, err := r.netDev()
	if err != nil {
		return Counters{}
	}
	return all[netdev]
}

func nativeBytes(n uint32) (b [4]byte) {
	binary.NativeEndian.PutUint32(b[:], n)
	return b
}

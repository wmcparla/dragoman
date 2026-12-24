package bridge

import (
	"encoding/binary"
	"fmt"
	"net"
	"net/netip"
	"syscall"
)

const (
	// hostProto marks the agent's host routes (rtm_protocol; 4-255 are free for routing daemons), so it finds its own again.
	hostProto   = 0xd2
	rtnhOnlink  = 4      // RTNH_F_ONLINK
	rtmOffload  = 0x4000 // RTM_F_OFFLOAD
	rtMsgLen    = 12     // struct rtmsg
	hostRouteTO = 32
)

// HostRoute is one host the switch routes to by a route of its own.
type HostRoute struct {
	Dev string
	IP  netip.Addr
}

// HostRoutes is the agent's host routes, each with whether the switch driver says the chip does it.
func (Netlink) HostRoutes() (map[HostRoute]bool, error) {
	ifaces, err := net.Interfaces()
	if err != nil {
		return nil, err
	}
	names := map[uint32]string{}
	for _, i := range ifaces {
		names[uint32(i.Index)] = i.Name
	}
	out := map[HostRoute]bool{}
	body := make([]byte, rtMsgLen)
	body[0] = syscall.AF_INET
	err = request(syscall.RTM_GETROUTE, syscall.NLM_F_DUMP, body, func(m syscall.NetlinkMessage) {
		if r, offloaded, ok := parseHostRoute(m, names); ok {
			out[r] = offloaded
		}
	})
	return out, err
}

func parseHostRoute(m syscall.NetlinkMessage, names map[uint32]string) (r HostRoute, offloaded, ok bool) {
	if m.Header.Type != syscall.RTM_NEWROUTE || len(m.Data) < rtMsgLen || m.Data[0] != syscall.AF_INET ||
		m.Data[1] != hostRouteTO || m.Data[5] != hostProto {
		return r, false, false
	}
	offloaded = binary.NativeEndian.Uint32(m.Data[8:12])&rtmOffload != 0
	attrs(m.Data[rtMsgLen:], func(typ uint16, v []byte) {
		switch {
		case typ == syscall.RTA_DST && len(v) == 4:
			r.IP = netip.AddrFrom4([4]byte(v))
		case typ == syscall.RTA_OIF && len(v) == 4:
			r.Dev = names[binary.NativeEndian.Uint32(v)]
		}
	})
	return r, offloaded, r.IP.IsValid()
}

// SetHostRoute adds or removes a route to one host by way of itself. That says nothing new to the kernel, which has the
// host's network, but the switch driver puts a route in the chip only if it has a gateway.
func (Netlink) SetHostRoute(r HostRoute, on bool) error {
	b := make([]byte, rtMsgLen)
	b[0], b[1], b[4], b[5], b[7] = syscall.AF_INET, hostRouteTO, syscall.RT_TABLE_MAIN, hostProto, syscall.RTN_UNICAST
	binary.NativeEndian.PutUint32(b[8:12], rtnhOnlink)
	ip := r.IP.As4()
	b = append(b, attr(syscall.RTA_DST, ip[:])...)
	b = append(b, attr(syscall.RTA_GATEWAY, ip[:])...)
	ifc, err := net.InterfaceByName(r.Dev)
	if err != nil && on {
		return err
	}
	if err == nil {
		b = append(b, attr(syscall.RTA_OIF, binary.NativeEndian.AppendUint32(nil, uint32(ifc.Index)))...)
	}
	typ, flags := syscall.RTM_NEWROUTE, syscall.NLM_F_ACK|syscall.NLM_F_CREATE|syscall.NLM_F_REPLACE
	if !on {
		typ, flags = syscall.RTM_DELROUTE, syscall.NLM_F_ACK
	}
	err = request(typ, flags, b, nil)
	if !on && err == syscall.ESRCH {
		return nil
	}
	if err != nil {
		return fmt.Errorf("route to %s: %w", r.IP, err)
	}
	return nil
}

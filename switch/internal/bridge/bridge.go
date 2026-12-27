// Package bridge sets what netifd has no option for on the kernel's bridge ports, over rtnetlink: the locked flag and
// static MAC addresses (docs/switch.md, "Port security, BPDU guard and edge ports").
package bridge

import (
	"encoding/binary"
	"fmt"
	"net"
	"syscall"
)

// Netlink constants from linux/if_link.h, linux/neighbour.h and linux/netlink.h that package syscall does not have.
const (
	iflaProtinfo     = 12
	iflaBrportLearn  = 8
	iflaBrportFlush  = 24
	iflaBrportLocked = 39
	nlaNested        = 0x8000
	nlaTypeMask      = 0x3fff
	ndaLLAddr        = 2
	ndaVLAN          = 5
	ntfMaster        = 0x04
	nudNoARP         = 0x40
	nlaHdr           = 4
)

// Netlink is the kernel's bridge.
type Netlink struct{}

// SetLocked sets or clears a bridge port's locked flag: a locked port takes in only frames whose source address has a
// static entry on that port. Locking also drops the addresses the port learned while it was open, which would pass until
// they age out. The switch driver refuses the flag if the chip cannot do it. A locked port does not learn: the bridge learns
// the sender of a frame to a reserved address (LLDP, EAPOL) on a locked port too, and one such frame would open it to him.
func (Netlink) SetLocked(netdev string, on bool) error {
	body, err := ifinfo(netdev)
	if err != nil {
		return err
	}
	flags := append(attr(iflaBrportLocked, []byte{0}), attr(iflaBrportLearn, []byte{1})...)
	if on {
		flags = append(attr(iflaBrportLocked, []byte{1}), attr(iflaBrportLearn, []byte{0})...)
		flags = append(flags, attr(iflaBrportFlush, nil)...)
	}
	body = append(body, attr(iflaProtinfo|nlaNested, flags)...)
	return request(syscall.RTM_SETLINK, syscall.NLM_F_ACK, body, nil)
}

// Locked is the bridge ports whose locked flag is set.
func (Netlink) Locked() (map[string]bool, error) {
	out := map[string]bool{}
	err := request(syscall.RTM_GETLINK, syscall.NLM_F_DUMP, make([]byte, syscall.SizeofIfInfomsg), func(m syscall.NetlinkMessage) {
		if m.Header.Type != syscall.RTM_NEWLINK || len(m.Data) < syscall.SizeofIfInfomsg {
			return
		}
		name, locked := "", false
		attrs(m.Data[syscall.SizeofIfInfomsg:], func(typ uint16, v []byte) {
			switch typ {
			case syscall.IFLA_IFNAME:
				name = string(v[:max(len(v)-1, 0)])
			case iflaProtinfo:
				attrs(v, func(typ uint16, v []byte) {
					locked = locked || typ == iflaBrportLocked && len(v) > 0 && v[0] != 0
				})
			}
		})
		if locked {
			out[name] = true
		}
	})
	return out, err
}

// AddStatic makes mac a static address of a bridge port in a VLAN; an entry of the same address and VLAN moves here.
func (Netlink) AddStatic(netdev, mac string, vlan int) error {
	return neigh(syscall.RTM_NEWNEIGH, syscall.NLM_F_CREATE|syscall.NLM_F_REPLACE, netdev, mac, vlan)
}

// DelStatic takes the address off the port; one that is not there is no error.
func (Netlink) DelStatic(netdev, mac string, vlan int) error {
	err := neigh(syscall.RTM_DELNEIGH, 0, netdev, mac, vlan)
	if err == syscall.ENOENT {
		return nil
	}
	return err
}

func neigh(typ, flags int, netdev, mac string, vlan int) error {
	ifc, err := net.InterfaceByName(netdev)
	if err != nil {
		return err
	}
	hw, err := net.ParseMAC(mac)
	if err != nil {
		return err
	}
	b := make([]byte, 12) // struct ndmsg
	b[0] = syscall.AF_BRIDGE
	binary.NativeEndian.PutUint32(b[4:8], uint32(ifc.Index))
	binary.NativeEndian.PutUint16(b[8:10], nudNoARP)
	b[10] = ntfMaster
	b = append(b, attr(ndaLLAddr, hw)...)
	b = append(b, attr(ndaVLAN, binary.NativeEndian.AppendUint16(nil, uint16(vlan)))...)
	return request(typ, flags|syscall.NLM_F_ACK, b, nil)
}

// ifinfo is a struct ifinfomsg of family AF_BRIDGE for one interface.
func ifinfo(netdev string) ([]byte, error) {
	ifc, err := net.InterfaceByName(netdev)
	if err != nil {
		return nil, err
	}
	b := make([]byte, syscall.SizeofIfInfomsg)
	b[0] = syscall.AF_BRIDGE
	binary.NativeEndian.PutUint32(b[4:8], uint32(ifc.Index))
	return b, nil
}

// attr is one attribute, padded.
func attr(typ uint16, v []byte) []byte {
	b := binary.NativeEndian.AppendUint16(nil, uint16(nlaHdr+len(v)))
	b = binary.NativeEndian.AppendUint16(b, typ)
	b = append(b, v...)
	for len(b)%4 != 0 {
		b = append(b, 0)
	}
	return b
}

// attrs calls f with each attribute of b.
func attrs(b []byte, f func(typ uint16, v []byte)) {
	for len(b) >= nlaHdr {
		l := int(binary.NativeEndian.Uint16(b[0:2]))
		if l < nlaHdr || l > len(b) {
			return
		}
		f(binary.NativeEndian.Uint16(b[2:4])&nlaTypeMask, b[nlaHdr:l])
		b = b[min((l+3)&^3, len(b)):]
	}
}

// request sends one message and reads its answer: the acknowledgement, or every message of a dump, each given to f.
func request(typ, flags int, body []byte, f func(syscall.NetlinkMessage)) error {
	if typ == syscall.RTM_GETLINK {
		body[0] = syscall.AF_BRIDGE
	}
	fd, err := syscall.Socket(syscall.AF_NETLINK, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, syscall.NETLINK_ROUTE)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	if err := syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 5}); err != nil {
		return err
	}
	msg := make([]byte, syscall.NLMSG_HDRLEN, syscall.NLMSG_HDRLEN+len(body))
	binary.NativeEndian.PutUint32(msg[0:4], uint32(syscall.NLMSG_HDRLEN+len(body)))
	binary.NativeEndian.PutUint16(msg[4:6], uint16(typ))
	binary.NativeEndian.PutUint16(msg[6:8], uint16(flags|syscall.NLM_F_REQUEST))
	binary.NativeEndian.PutUint32(msg[8:12], 1) // sequence number
	msg = append(msg, body...)
	if err := syscall.Sendto(fd, msg, 0, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK}); err != nil {
		return err
	}
	buf := make([]byte, 64<<10)
	for {
		n, _, err := syscall.Recvfrom(fd, buf, 0)
		if err != nil {
			return fmt.Errorf("no answer from the kernel: %w", err)
		}
		msgs, err := syscall.ParseNetlinkMessage(buf[:n])
		if err != nil {
			return err
		}
		for _, m := range msgs {
			switch m.Header.Type {
			case syscall.NLMSG_DONE, syscall.NLMSG_ERROR:
				if len(m.Data) >= 4 {
					if e := int32(binary.NativeEndian.Uint32(m.Data[0:4])); e < 0 {
						return syscall.Errno(-e)
					}
				}
				return nil
			}
			if f != nil {
				f(m)
			}
		}
	}
}

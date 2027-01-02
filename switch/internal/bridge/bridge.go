// Package bridge sets what netifd has no option for on the kernel's bridge ports, over rtnetlink: the locked flag and
// static MAC addresses (docs/switch.md, "Port security, BPDU guard and edge ports").
package bridge

import (
	"encoding/binary"
	"errors"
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
	nudReachable     = 0x02
	nudNoARP         = 0x40
	nudPermanent     = 0x80
	ndmsgLen         = 12 // struct ndmsg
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
	body := make([]byte, syscall.SizeofIfInfomsg)
	body[0] = syscall.AF_BRIDGE
	err := request(syscall.RTM_GETLINK, syscall.NLM_F_DUMP, body, func(m syscall.NetlinkMessage) {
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

// errPermanent is AddStatic's answer for an address the bridge has as its own.
var errPermanent = errors.New("the bridge has it as an address of the switch")

// AddStatic makes mac a static address of a bridge port in a VLAN; an entry of the same address and VLAN moves here. A permanent
// one does not: it is how the bridge knows the switch's own address, and the kernel would replace it and never make it again.
func (Netlink) AddStatic(netdev, mac string, vlan int) error {
	index, hw, err := station(netdev, mac)
	if err != nil {
		return err
	}
	flags := syscall.NLM_F_CREATE | syscall.NLM_F_REPLACE
	switch own, err := permanent(index, hw, vlan); {
	case err == syscall.ENOENT:
		flags = syscall.NLM_F_CREATE | syscall.NLM_F_EXCL // one the kernel makes meanwhile stays
	case err != nil:
		return err
	case own:
		return errPermanent
	}
	return neigh(syscall.RTM_NEWNEIGH, flags|syscall.NLM_F_ACK, nudNoARP, index, hw, vlan, nil)
}

// DelStatic takes the address off the port; one that is not there is no error. A permanent entry stays: the kernel, which makes one
// when a port gets the address, may have put it in the place of ours.
func (Netlink) DelStatic(netdev, mac string, vlan int) error {
	index, hw, err := station(netdev, mac)
	if err != nil {
		return err
	}
	own, err := permanent(index, hw, vlan)
	if err == nil && !own {
		err = neigh(syscall.RTM_DELNEIGH, syscall.NLM_F_ACK, nudNoARP, index, hw, vlan, nil)
	}
	if err == syscall.ENOENT {
		return nil
	}
	return err
}

// Unpin makes the entry of an address on a port one that ages out, as if the bridge had learned it there. A permanent entry stays as it is.
func (Netlink) Unpin(netdev, mac string, vlan int) error {
	index, hw, err := station(netdev, mac)
	if err != nil {
		return err
	}
	own, err := permanent(index, hw, vlan)
	if err == nil && !own {
		err = neigh(syscall.RTM_NEWNEIGH, syscall.NLM_F_REPLACE|syscall.NLM_F_ACK, nudReachable, index, hw, vlan, nil)
	}
	if err == syscall.ENOENT {
		return nil
	}
	return err
}

// Permanent says whether the bridge of a port has mac as an address of its own in one of the VLANs. It asks for that address only: a
// dump of the table makes the driver read the chip's.
func (Netlink) Permanent(netdev, mac string, vlans []int) (bool, error) {
	index, hw, err := station(netdev, mac)
	if err != nil {
		return false, err
	}
	for _, v := range vlans {
		if own, err := permanent(index, hw, v); own || err != nil && err != syscall.ENOENT {
			return own, err
		}
	}
	return false, nil
}

// Where is the port that has the address in the VLAN, in the bridge of the port netdev, "" for none. An entry AddStatic made does not stay for
// sure: when the host is heard on a port that learns, the bridge moves the entry there. It asks for that address only, as Permanent does.
func (Netlink) Where(netdev, mac string, vlan int) (string, error) {
	index, hw, err := station(netdev, mac)
	if err != nil {
		return "", err
	}
	on := 0
	err = neigh(syscall.RTM_GETNEIGH, syscall.NLM_F_ACK, 0, index, hw, vlan, func(m syscall.NetlinkMessage) {
		if m.Header.Type == syscall.RTM_NEWNEIGH && len(m.Data) >= ndmsgLen {
			on = int(binary.NativeEndian.Uint32(m.Data[4:8]))
		}
	})
	if err == syscall.ENOENT || err == nil && on == 0 {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	if on == index {
		return netdev, nil
	}
	ifc, err := net.InterfaceByIndex(on)
	if err != nil {
		return "", err
	}
	return ifc.Name, nil
}

// permanent is whether the entry of an address and VLAN, on whatever port it is, is a permanent one; ENOENT if there is none.
func permanent(index int, hw net.HardwareAddr, vlan int) (own bool, err error) {
	err = neigh(syscall.RTM_GETNEIGH, syscall.NLM_F_ACK, 0, index, hw, vlan, func(m syscall.NetlinkMessage) {
		own = m.Header.Type == syscall.RTM_NEWNEIGH && len(m.Data) >= ndmsgLen && binary.NativeEndian.Uint16(m.Data[8:10])&nudPermanent != 0
	})
	return own, err
}

func station(netdev, mac string) (int, net.HardwareAddr, error) {
	ifc, err := net.InterfaceByName(netdev)
	if err != nil {
		return 0, nil, err
	}
	hw, err := net.ParseMAC(mac)
	return ifc.Index, hw, err
}

func neigh(typ, flags int, state uint16, index int, hw net.HardwareAddr, vlan int, f func(syscall.NetlinkMessage)) error {
	b := make([]byte, ndmsgLen)
	b[0] = syscall.AF_BRIDGE
	binary.NativeEndian.PutUint32(b[4:8], uint32(index))
	binary.NativeEndian.PutUint16(b[8:10], state)
	b[10] = ntfMaster
	b = append(b, attr(ndaLLAddr, hw)...)
	b = append(b, attr(ndaVLAN, binary.NativeEndian.AppendUint16(nil, uint16(vlan)))...)
	return request(typ, flags, b, f)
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

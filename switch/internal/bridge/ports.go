package bridge

import (
	"encoding/binary"
	"os"
	"strconv"
	"strings"
	"syscall"
)

// More netlink constants, from linux/if_link.h, linux/if_bridge.h and linux/rtnetlink.h.
const (
	iflaAFSpec          = 26
	iflaExtMask         = 29
	extFilterBRVLAN     = 2
	iflaBrportUcast     = 9
	iflaBrportMcast     = 27
	iflaBrportBcast     = 30
	iflaBridgeVLANInfo  = 2
	vlanInfoPVID        = 2
	vlanInfoUntagged    = 4
	rtnlgrpLink         = 1
	netlinkAddMembers   = 1
	netlinkSocketOption = 270 // SOL_NETLINK
)

// VLAN is one VLAN of a bridge port. The native one is both the port's PVID and sent without a tag.
type VLAN struct {
	ID     int
	Native bool
}

// PortState is what the kernel says of one bridge port.
type PortState struct {
	Locked bool // and does not learn (SetLocked)
	Flood  bool // it is sent broadcasts and frames for unknown addresses
	VLANs  map[int]bool
}

// States is every bridge port in the kernel. An interface that is in no bridge is not in the result. PortState.VLANs maps
// a VLAN to whether it is native.
func (Netlink) States() (map[string]PortState, error) {
	out := map[string]PortState{}
	body := append(make([]byte, syscall.SizeofIfInfomsg), attr(iflaExtMask, binary.NativeEndian.AppendUint32(nil, extFilterBRVLAN))...)
	err := request(syscall.RTM_GETLINK, syscall.NLM_F_DUMP, body, func(m syscall.NetlinkMessage) {
		if m.Header.Type != syscall.RTM_NEWLINK || len(m.Data) < syscall.SizeofIfInfomsg {
			return
		}
		name, port, locked, learns := "", false, false, false
		st := PortState{VLANs: map[int]bool{}}
		attrs(m.Data[syscall.SizeofIfInfomsg:], func(typ uint16, v []byte) {
			switch typ {
			case syscall.IFLA_IFNAME:
				name = string(v[:max(len(v)-1, 0)])
			case iflaProtinfo:
				port = true
				attrs(v, func(typ uint16, v []byte) {
					on := len(v) > 0 && v[0] != 0
					switch typ {
					case iflaBrportLocked:
						locked = on
					case iflaBrportLearn:
						learns = on
					case iflaBrportBcast:
						st.Flood = on
					}
				})
			case iflaAFSpec:
				attrs(v, func(typ uint16, v []byte) {
					if typ == iflaBridgeVLANInfo && len(v) >= 4 {
						flags := binary.NativeEndian.Uint16(v[0:2])
						st.VLANs[int(binary.NativeEndian.Uint16(v[2:4]))] = flags&vlanInfoPVID != 0 && flags&vlanInfoUntagged != 0
					}
				})
			}
		})
		if port {
			st.Locked = locked && !learns
			out[name] = st
		}
	})
	return out, err
}

// SetFlood says whether a bridge port is sent broadcasts, multicast without a member and frames for unknown addresses.
func (Netlink) SetFlood(netdev string, on bool) error {
	body, err := ifinfo(netdev)
	if err != nil {
		return err
	}
	v := []byte{0}
	if on {
		v[0] = 1
	}
	flags := append(attr(iflaBrportUcast, v), attr(iflaBrportMcast, v)...)
	flags = append(flags, attr(iflaBrportBcast, v)...)
	return request(syscall.RTM_SETLINK, syscall.NLM_F_ACK, append(body, attr(iflaProtinfo|nlaNested, flags)...), nil)
}

// AddVLAN puts a bridge port in a VLAN; a native one replaces the port's native VLAN, which stays on it as a tagged one.
func (Netlink) AddVLAN(netdev string, v VLAN) error { return vlan(syscall.RTM_SETLINK, netdev, v) }

// DelVLAN takes a bridge port out of a VLAN.
func (Netlink) DelVLAN(netdev string, id int) error {
	return vlan(syscall.RTM_DELLINK, netdev, VLAN{ID: id})
}

func vlan(typ int, netdev string, v VLAN) error {
	body, err := ifinfo(netdev)
	if err != nil {
		return err
	}
	flags := uint16(0)
	if v.Native {
		flags = vlanInfoPVID | vlanInfoUntagged
	}
	info := binary.NativeEndian.AppendUint16(nil, flags)
	info = binary.NativeEndian.AppendUint16(info, uint16(v.ID))
	body = append(body, attr(iflaAFSpec|nlaNested, attr(iflaBridgeVLANInfo, info))...)
	return request(typ, syscall.NLM_F_ACK, body, nil)
}

// Link is an interface's carrier, how often it was lost since the interface was made, and the frames received on it.
type Link struct {
	Up    bool
	Downs uint64
	Rx    uint64
}

// Link reads a port's link from sysfs. What cannot be read is a link that is down.
func (Netlink) Link(netdev string) Link {
	read := func(name string) (uint64, bool) {
		b, err := os.ReadFile("/sys/class/net/" + netdev + "/" + name)
		if err != nil {
			return 0, false
		}
		n, err := strconv.ParseUint(strings.TrimSpace(string(b)), 10, 64)
		return n, err == nil
	}
	carrier, ok := read("carrier")
	downs, ok2 := read("carrier_down_count")
	rx, _ := read("statistics/rx_packets")
	return Link{Up: ok && ok2 && carrier == 1, Downs: downs, Rx: rx}
}

// Changes calls f after each message the kernel sends about its links, until stop is closed. It returns an error if it
// cannot listen; the caller then has only its own clock.
func (Netlink) Changes(stop <-chan struct{}, f func()) error {
	fd, err := syscall.Socket(syscall.AF_NETLINK, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, syscall.NETLINK_ROUTE)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	if err := syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 1}); err != nil {
		return err
	}
	if err := syscall.Bind(fd, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK}); err != nil {
		return err
	}
	if err := syscall.SetsockoptInt(fd, netlinkSocketOption, netlinkAddMembers, rtnlgrpLink); err != nil {
		return err
	}
	buf := make([]byte, 64<<10)
	for {
		select {
		case <-stop:
			return nil
		default:
		}
		_, _, err := syscall.Recvfrom(fd, buf, 0)
		if err == nil || err == syscall.ENOBUFS { // messages were lost: something changed
			f()
		} else if err != syscall.EAGAIN && err != syscall.EINTR {
			return err
		}
	}
}

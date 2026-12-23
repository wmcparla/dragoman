package telemetry

import (
	"encoding/binary"
	"fmt"
	"net"
	"os"
	"strconv"
	"syscall"
)

// FDBEntry is one address learned on a port.
type FDBEntry struct {
	MAC    string
	Netdev string
	VLAN   int  // 0 when the entry carries none
	Static bool // added by hand, not learned
	Age    int  // seconds since the last frame from it; 0 when the table does not say
}

// Netlink constants from linux/neighbour.h and linux/rtnetlink.h that package syscall does not have.
const (
	ndaLLAddr    = 2
	ndaCacheInfo = 3
	ndaVLAN      = 5
	ntfSelf      = 0x02
	nudNoARP     = 0x40
	nudPermanent = 0x80
	ndmsgLen     = 12 // struct ndmsg: family u8, pad u8, pad u16, ifindex s32, state u16, flags u8, type u8
	userHZ       = 100
)

// FDB is every address learned on a bridge port, from one RTM_GETNEIGH dump of family AF_BRIDGE: what
// "bridge fdb show" prints. It holds two tables. The bridge's own has each address the CPU saw, with its VLAN and
// age. The switch chip's (NTF_SELF, through the DSA driver) has the addresses the chip learned by itself, which never
// reach the CPU: on a hardware switch that is most of them. It has the VLAN but no age. An address in both is listed
// once, with the age from the bridge's table. The bridge's own addresses (NUD_PERMANENT) are left out.
//
// The dump is not cheap on a big switch: the realtek DSA driver walks the chip's whole table once per port, about
// 2 s of kernel time for 26 ports on an RTL9302D. Callers read it seldom.
func (r Reader) FDB() ([]FDBEntry, error) {
	ports, err := r.portIndexes()
	if err != nil {
		return nil, err
	}
	dump := r.NeighDump
	if dump == nil {
		dump = neighDump
	}
	rib, err := dump()
	if err != nil {
		return nil, fmt.Errorf("RTM_GETNEIGH: %w", err)
	}
	msgs, err := syscall.ParseNetlinkMessage(rib)
	if err != nil {
		return nil, fmt.Errorf("RTM_GETNEIGH: %w", err)
	}
	return parseNeigh(msgs, ports), nil
}

// neighDump asks the kernel for every bridge FDB entry and returns the answer's messages, up to NLMSG_DONE. The
// request carries a whole struct ndmsg: syscall.NetlinkRIB sends a one-byte rtgenmsg, which the kernel's FDB dump
// rejects (EINVAL, reported in NLMSG_DONE, which NetlinkRIB does not read).
func neighDump() ([]byte, error) {
	fd, err := syscall.Socket(syscall.AF_NETLINK, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, syscall.NETLINK_ROUTE)
	if err != nil {
		return nil, err
	}
	defer syscall.Close(fd)
	if err := syscall.Bind(fd, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK}); err != nil {
		return nil, err
	}
	req := make([]byte, syscall.NLMSG_HDRLEN+ndmsgLen)
	binary.NativeEndian.PutUint32(req[0:4], uint32(len(req)))
	binary.NativeEndian.PutUint16(req[4:6], syscall.RTM_GETNEIGH)
	binary.NativeEndian.PutUint16(req[6:8], syscall.NLM_F_REQUEST|syscall.NLM_F_DUMP)
	binary.NativeEndian.PutUint32(req[8:12], 1) // sequence number
	req[syscall.NLMSG_HDRLEN] = syscall.AF_BRIDGE
	if err := syscall.Sendto(fd, req, 0, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK}); err != nil {
		return nil, err
	}
	var out []byte
	buf := make([]byte, 64<<10)
	for {
		n, _, err := syscall.Recvfrom(fd, buf, 0)
		if err != nil {
			return nil, err
		}
		msgs, err := syscall.ParseNetlinkMessage(buf[:n])
		if err != nil {
			return nil, err
		}
		for _, m := range msgs {
			switch m.Header.Type {
			case syscall.NLMSG_DONE, syscall.NLMSG_ERROR:
				if len(m.Data) >= 4 {
					if e := int32(binary.NativeEndian.Uint32(m.Data[0:4])); e < 0 {
						return nil, syscall.Errno(-e)
					}
				}
				return out, nil
			}
		}
		out = append(out, buf[:n]...)
		if len(out) > 4<<20 {
			return nil, fmt.Errorf("over 4 MB")
		}
	}
}

// parseNeigh turns RTM_NEWNEIGH messages into entries on the ports in ports ({ifindex: netdev}), in dump order.
func parseNeigh(msgs []syscall.NetlinkMessage, ports map[int32]string) []FDBEntry {
	var out []FDBEntry
	at := map[string]int{} // mac|netdev|vlan: index in out
	for _, m := range msgs {
		if m.Header.Type != syscall.RTM_NEWNEIGH || len(m.Data) < ndmsgLen || m.Data[0] != syscall.AF_BRIDGE {
			continue
		}
		dev, ok := ports[int32(binary.NativeEndian.Uint32(m.Data[4:8]))]
		state := binary.NativeEndian.Uint16(m.Data[8:10])
		if !ok || state&nudPermanent != 0 {
			continue
		}
		e := FDBEntry{Netdev: dev, Static: state&nudNoARP != 0}
		hasAge := false
		for a := m.Data[ndmsgLen:]; len(a) >= 4; {
			l := int(binary.NativeEndian.Uint16(a[0:2]))
			if l < 4 || l > len(a) {
				break
			}
			v := a[4:l]
			switch binary.NativeEndian.Uint16(a[2:4]) {
			case ndaLLAddr:
				if len(v) == 6 {
					e.MAC = net.HardwareAddr(v).String()
				}
			case ndaVLAN:
				if len(v) >= 2 {
					e.VLAN = int(binary.NativeEndian.Uint16(v))
				}
			case ndaCacheInfo: // struct nda_cacheinfo: confirmed, used, updated, refcnt (u32, USER_HZ); updated = last frame from it
				if len(v) >= 12 {
					e.Age, hasAge = int(binary.NativeEndian.Uint32(v[8:12])/userHZ), true
				}
			}
			a = a[min((l+3)&^3, len(a)):]
		}
		if e.MAC == "" {
			continue
		}
		key := e.MAC + "|" + e.Netdev + "|" + strconv.Itoa(e.VLAN)
		if i, seen := at[key]; seen {
			if hasAge {
				out[i].Age = e.Age
			}
			continue
		}
		at[key] = len(out)
		out = append(out, e)
	}
	return out
}

// portIndexes is {ifindex: netdev} for the bridge's ports (/sys/class/net/<bridge>/brif/*, each with
// /sys/class/net/<port>/ifindex). A port whose ifindex cannot be read is left out: it is going away.
func (r Reader) portIndexes() (map[int32]string, error) {
	entries, err := os.ReadDir(r.path("sys/class/net", r.Bridge, "brif"))
	if err != nil {
		return nil, err
	}
	out := map[int32]string{}
	for _, e := range entries {
		n, err := strconv.ParseInt(r.readTrim("sys/class/net", e.Name(), "ifindex"), 10, 32)
		if err == nil {
			out[int32(n)] = e.Name()
		}
	}
	return out, nil
}

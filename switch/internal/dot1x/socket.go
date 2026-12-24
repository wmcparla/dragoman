package dot1x

import (
	"encoding/binary"
	"net"
	"slices"
	"syscall"
	"time"
	"unsafe"
)

// maxFrames is how many frames a second the agent reads from one socket of a port. What is over it is dropped by the kernel, whose
// buffer for the socket is small, so a host that floods costs the switch little and only its own port anything.
const maxFrames = 100

// listener is one packet socket on one port. It sees frames as they come in, before the bridge.
type listener struct {
	fd   int
	done chan struct{}
}

// listen opens a socket for the frames filter passes, cut to size bytes, and gives each to f from a goroutine of its own.
func listen(netdev string, filter []syscall.SockFilter, size int, f func([]byte)) (*listener, error) {
	ifc, err := net.InterfaceByName(netdev)
	if err != nil {
		return nil, err
	}
	// Without a protocol it takes nothing until the filter is on it.
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	l := &listener{fd: fd, done: make(chan struct{})}
	if err = l.setFilter(filter); err == nil {
		err = syscall.SetsockoptInt(fd, syscall.SOL_SOCKET, syscall.SO_RCVBUF, 32<<10)
	}
	if err == nil {
		err = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 1})
	}
	if err == nil {
		// Every protocol: a socket bound to one sees a frame only after the bridge has taken it.
		err = syscall.Bind(fd, &syscall.SockaddrLinklayer{Protocol: htons(syscall.ETH_P_ALL), Ifindex: ifc.Index})
	}
	if err != nil {
		_ = syscall.Close(fd)
		return nil, err
	}
	go l.read(size, f)
	return l, nil
}

func (l *listener) read(size int, f func([]byte)) {
	defer syscall.Close(l.fd)
	buf := make([]byte, size)
	since, count := time.Now(), 0
	for {
		n, _, err := syscall.Recvfrom(l.fd, buf, 0)
		select {
		case <-l.done:
			return
		default:
		}
		if err != nil {
			if err != syscall.EAGAIN && err != syscall.EINTR { // ENETDOWN with the port down, for one
				time.Sleep(time.Second)
			}
			continue
		}
		f(slices.Clone(buf[:n]))
		if now := time.Now(); now.Sub(since) > time.Second {
			since, count = now, 0
		} else if count++; count >= maxFrames {
			time.Sleep(time.Second - now.Sub(since))
			since, count = time.Now(), 0
		}
	}
}

// close stops the reading; the socket is closed within a second.
func (l *listener) close() { close(l.done) }

func (l *listener) setFilter(filter []syscall.SockFilter) error {
	prog := syscall.SockFprog{Len: uint16(len(filter)), Filter: &filter[0]}
	_, _, e := syscall.Syscall6(syscall.SYS_SETSOCKOPT, uintptr(l.fd), syscall.SOL_SOCKET, syscall.SO_ATTACH_FILTER,
		uintptr(unsafe.Pointer(&prog)), unsafe.Sizeof(prog), 0)
	if e != 0 {
		return e
	}
	return nil
}

func (l *listener) send(netdev string, b []byte) error {
	ifc, err := net.InterfaceByName(netdev)
	if err != nil {
		return err
	}
	return syscall.Sendto(l.fd, b, 0, &syscall.SockaddrLinklayer{Protocol: htons(etherType), Ifindex: ifc.Index, Halen: 6})
}

const (
	ldW       = syscall.BPF_LD | syscall.BPF_W | syscall.BPF_ABS
	ldH       = syscall.BPF_LD | syscall.BPF_H | syscall.BPF_ABS
	jeq       = syscall.BPF_JMP | syscall.BPF_JEQ | syscall.BPF_K
	ret       = syscall.BPF_RET | syscall.BPF_K
	adPktType = 0xfffff000 + 4 // SKF_AD_OFF + SKF_AD_PKTTYPE
	outgoing  = 4              // PACKET_OUTGOING
	allBytes  = 0xffff
)

func received() []syscall.SockFilter {
	return []syscall.SockFilter{{Code: ldW, K: adPktType}, {Code: jeq, Jf: 1, K: outgoing}, {Code: ret, K: 0}}
}

// eapolFilter passes received EAPOL frames.
func eapolFilter() []syscall.SockFilter {
	return append(received(), syscall.SockFilter{Code: ldH, K: 12}, syscall.SockFilter{Code: jeq, Jf: 1, K: etherType},
		syscall.SockFilter{Code: ret, K: allBytes}, syscall.SockFilter{Code: ret, K: 0})
}

// hostFilter passes every other received frame but those from the known hosts, whose traffic is not the agent's business.
func hostFilter(known []mac) []syscall.SockFilter {
	f := append(received(), syscall.SockFilter{Code: ldH, K: 12}, syscall.SockFilter{Code: jeq, Jf: 1, K: etherType},
		syscall.SockFilter{Code: ret, K: 0})
	for _, m := range known {
		f = append(f, syscall.SockFilter{Code: ldW, K: 8}, syscall.SockFilter{Code: jeq, Jf: 3, K: binary.BigEndian.Uint32(m[2:])},
			syscall.SockFilter{Code: ldH, K: 6}, syscall.SockFilter{Code: jeq, Jf: 1, K: uint32(binary.BigEndian.Uint16(m[:2]))},
			syscall.SockFilter{Code: ret, K: 0})
	}
	return append(f, syscall.SockFilter{Code: ret, K: allBytes})
}

// htons is v in network byte order, as the kernel wants a protocol number.
func htons(v uint16) uint16 {
	return binary.NativeEndian.Uint16(binary.BigEndian.AppendUint16(nil, v))
}

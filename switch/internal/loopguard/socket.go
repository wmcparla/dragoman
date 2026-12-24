package loopguard

import (
	"encoding/binary"
	"syscall"
	"unsafe"
)

const (
	ethPAll        = 0x0003 // ETH_P_ALL
	packetOutgoing = 4      // PACKET_OUTGOING
	// Classic BPF's way to ask for a packet's type: SKF_AD_OFF + SKF_AD_PKTTYPE.
	adPktType = 0xfffff000 + 4
)

// listen opens the socket both guards read, with filter on it.
//
// It takes every protocol, as only such a socket sees a frame on the port it came in by. One bound to a protocol gets it
// after the bridge has taken it, as the bridge's own (or, for a spanning tree frame with spanning tree off, not at all).
// The filter runs in the kernel, so the rest of the traffic never reaches the agent. The socket takes nothing until the
// filter is on it: it is made without a protocol and bound after.
func listen(filter []syscall.SockFilter) (int, error) {
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return 0, err
	}
	if err = setFilter(fd, filter); err == nil {
		err = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 1})
	}
	if err == nil {
		err = syscall.Bind(fd, &syscall.SockaddrLinklayer{Protocol: htons(ethPAll)})
	}
	if err != nil {
		_ = syscall.Close(fd)
		return 0, err
	}
	return fd, nil
}

func setFilter(fd int, filter []syscall.SockFilter) error {
	prog := syscall.SockFprog{Len: uint16(len(filter)), Filter: &filter[0]}
	_, _, e := syscall.Syscall6(syscall.SYS_SETSOCKOPT, uintptr(fd), syscall.SOL_SOCKET, syscall.SO_ATTACH_FILTER,
		uintptr(unsafe.Pointer(&prog)), unsafe.Sizeof(prog), 0)
	if e != 0 {
		return e
	}
	return nil
}

// frameFilter passes received probes when loop is set and spanning tree frames when bpdu is, and nothing else: with both
// guards off no frame costs the agent anything.
func frameFilter(loop, bpdu bool) []syscall.SockFilter {
	const (
		ldW  = syscall.BPF_LD | syscall.BPF_W | syscall.BPF_ABS
		ldH  = syscall.BPF_LD | syscall.BPF_H | syscall.BPF_ABS
		jeq  = syscall.BPF_JMP | syscall.BPF_JEQ | syscall.BPF_K
		ret  = syscall.BPF_RET | syscall.BPF_K
		all  = 0xffff
		drop = 0
	)
	f := []syscall.SockFilter{
		{Code: ldW, K: adPktType},
		{Code: jeq, Jf: 1, K: packetOutgoing},
		{Code: ret, K: drop},
	}
	if loop {
		f = append(f,
			syscall.SockFilter{Code: ldH, K: 12},
			syscall.SockFilter{Code: jeq, Jf: 1, K: EtherType},
			syscall.SockFilter{Code: ret, K: all})
	}
	if bpdu {
		f = append(f,
			syscall.SockFilter{Code: ldW, K: 0},
			syscall.SockFilter{Code: jeq, Jf: 5, K: binary.BigEndian.Uint32(bpduGroup)},
			syscall.SockFilter{Code: ldH, K: 4},
			syscall.SockFilter{Code: jeq, Jf: 3, K: uint32(binary.BigEndian.Uint16(bpduGroup[4:]))},
			syscall.SockFilter{Code: ldH, K: 14},
			syscall.SockFilter{Code: jeq, Jf: 1, K: uint32(binary.BigEndian.Uint16(bpduLLC))},
			syscall.SockFilter{Code: ret, K: all})
	}
	return append(f, syscall.SockFilter{Code: ret, K: drop})
}

// htons is v in network byte order, as the kernel wants a protocol number (a no-op on big-endian MIPS).
func htons(v uint16) uint16 {
	var b [2]byte
	binary.BigEndian.PutUint16(b[:], v)
	return binary.NativeEndian.Uint16(b[:])
}

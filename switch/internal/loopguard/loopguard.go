// Package loopguard is UniFi's per-port loop protection (docs/switch.md, "Loop protection"): it sends a probe frame on
// each watched port and shuts a port on which its own probe comes back.
package loopguard

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/binary"
	"errors"
	"log"
	"net"
	"slices"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

const (
	// EtherType and Group are the Ethernet Configuration Testing Protocol's (loopback) type and multicast address:
	// a switch without a loop floods the frame once, and hosts ignore it.
	EtherType = 0x9000

	Interval     = 5 * time.Second
	RecoverAfter = 5 * time.Minute // a shut port is tried again after this, as the Catalyst backend's errdisable recovery
	minFrame     = 60
)

var Group = net.HardwareAddr{0xcf, 0, 0, 0, 0, 0}

var magic = []byte("dragoman-loop")

// Links is the kernel's side of a port.
type Links interface {
	// Up says whether the port is administratively up and whether it has a link.
	Up(netdev string) (admin, running bool, index int)
	SetAdmin(netdev string, up bool) error
}

// Service watches ports. The zero value with MAC, Links and Log set watches none.
type Service struct {
	MAC   net.HardwareAddr
	Links Links
	Log   *log.Logger

	mu      sync.Mutex
	watched []string
	down    map[string]time.Time // shut ports, since when
	nonce   [8]byte              // of this run: a probe recorded earlier does not count
	now     func() time.Time
	sendErr map[string]string // the last send error per port, so a lasting one is logged once
}

func (s *Service) clock() time.Time {
	if s.now == nil {
		return time.Now()
	}
	return s.now()
}

// Watch makes ports the watched ones: only those the controller has loop protection on for and does not have
// disabled. A shut port that is no longer watched is opened again. A newly watched port that is down is opened: an
// agent that was killed leaves a port it had shut down.
func (s *Service) Watch(ports []string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for dev := range s.down {
		if !slices.Contains(ports, dev) {
			s.open(dev, "loop protection is off")
		}
	}
	for _, dev := range ports {
		if slices.Contains(s.watched, dev) {
			continue
		}
		if admin, _, index := s.Links.Up(dev); index != 0 && !admin {
			if err := s.Links.SetAdmin(dev, true); err != nil {
				s.Log.Printf("loop protection: %s not opened: %v", dev, err)
			}
		}
	}
	s.watched = slices.Clone(ports)
}

// Release opens every shut port without watching fewer: the ports stay open after the agent stops.
func (s *Service) Release() {
	s.mu.Lock()
	defer s.mu.Unlock()
	for dev := range s.down {
		s.open(dev, "the agent stops")
	}
}

// Down is the ports shut for a loop.
func (s *Service) Down() map[string]bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make(map[string]bool, len(s.down))
	for dev := range s.down {
		out[dev] = true
	}
	return out
}

// Recover opens a port the controller's Re-enable names; false when it is not shut.
func (s *Service) Recover(dev string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.down[dev]; !ok {
		return false
	}
	s.open(dev, "re-enabled by the controller")
	return true
}

// open brings a shut port up. The caller holds the lock.
func (s *Service) open(dev, why string) {
	if err := s.Links.SetAdmin(dev, true); err != nil {
		s.Log.Printf("loop protection: %s not opened: %v", dev, err)
		return // stays in the list: tried again
	}
	delete(s.down, dev)
	s.Log.Printf("loop protection: %s opened: %s", dev, why)
}

// probe is the frame for one port: an ECTP reply (function 1, which no station answers) carrying this run's nonce and
// the port it left by.
func (s *Service) probe(dev string) []byte {
	b := make([]byte, 0, minFrame)
	b = append(b, Group...)
	b = append(b, s.MAC...)
	b = binary.BigEndian.AppendUint16(b, EtherType)
	b = append(b, 0, 0, 1, 0, 0, 0) // skip count 0, function 1, receipt number 0: little-endian
	b = append(b, magic...)
	b = append(b, s.nonce[:]...)
	b = append(b, byte(len(dev)))
	b = append(b, dev...)
	for len(b) < minFrame {
		b = append(b, 0)
	}
	return b
}

// received acts on one frame from a port: our own probe of this run, back on the port it left by, shuts the port. A
// probe that comes in on another port is a loop through two of our ports, which spanning tree handles.
func (s *Service) received(dev string, frame []byte) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !slices.Contains(s.watched, dev) || !bytes.HasPrefix(frame, s.probe(dev)) {
		return
	}
	if _, ok := s.down[dev]; ok {
		return
	}
	if err := s.Links.SetAdmin(dev, false); err != nil {
		s.Log.Printf("LOOP on %s, but the port could not be shut: %v", dev, err)
		return
	}
	if s.down == nil {
		s.down = map[string]time.Time{}
	}
	s.down[dev] = s.clock()
	s.Log.Printf("LOOP on %s: its own probe came back; port shut (tried again in %s, or by Re-enable)", dev, RecoverAfter)
}

// tick opens the ports whose time is up, shuts again what a network reload opened, and returns the ports to probe.
func (s *Service) tick() map[string]int {
	s.mu.Lock()
	defer s.mu.Unlock()
	for dev, since := range s.down {
		if s.clock().Sub(since) >= RecoverAfter {
			s.open(dev, "trying it again")
			continue
		}
		if admin, _, _ := s.Links.Up(dev); admin {
			if err := s.Links.SetAdmin(dev, false); err != nil {
				s.Log.Printf("loop protection: %s not shut again: %v", dev, err)
			}
		}
	}
	out := map[string]int{}
	for _, dev := range s.watched {
		if _, shut := s.down[dev]; shut {
			continue
		}
		if admin, running, index := s.Links.Up(dev); admin && running {
			out[dev] = index
		}
	}
	return out
}

// Run probes until ctx ends, then opens the shut ports. It returns an error only if the socket cannot be opened.
func (s *Service) Run(ctx context.Context) error {
	if _, err := rand.Read(s.nonce[:]); err != nil {
		return err
	}
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, int(htons(EtherType)))
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	tv := syscall.Timeval{Sec: 1}
	if err := syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &tv); err != nil {
		return err
	}
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		s.receive(ctx, fd)
	}()
	defer s.Release()
	defer wg.Wait()
	t := time.NewTicker(Interval)
	defer t.Stop()
	for {
		for dev, index := range s.tick() {
			to := &syscall.SockaddrLinklayer{Protocol: htons(EtherType), Ifindex: index, Halen: 6}
			copy(to.Addr[:], Group)
			s.sent(dev, syscall.Sendto(fd, s.probe(dev), 0, to))
		}
		select {
		case <-ctx.Done():
			return nil
		case <-t.C:
		}
	}
}

// sent logs a port's send error when it differs from the last one.
func (s *Service) sent(dev string, err error) {
	msg := ""
	if err != nil {
		msg = err.Error()
	}
	if s.sendErr == nil {
		s.sendErr = map[string]string{}
	}
	if msg != "" && msg != s.sendErr[dev] {
		s.Log.Printf("loop protection: send on %s: %s", dev, msg)
	}
	s.sendErr[dev] = msg
}

func (s *Service) receive(ctx context.Context, fd int) {
	buf := make([]byte, 1600)
	for ctx.Err() == nil {
		n, from, err := syscall.Recvfrom(fd, buf, 0)
		if err != nil {
			if !errors.Is(err, syscall.EAGAIN) && !errors.Is(err, syscall.EINTR) {
				s.Log.Printf("loop protection: receive: %v", err)
				time.Sleep(time.Second)
			}
			continue
		}
		ll, ok := from.(*syscall.SockaddrLinklayer)
		if !ok || ll.Pkttype == syscall.PACKET_OUTGOING {
			continue
		}
		if ifc, err := net.InterfaceByIndex(ll.Ifindex); err == nil {
			s.received(ifc.Name, buf[:n])
		}
	}
}

// htons is v in network byte order, as the kernel wants a protocol number (a no-op on big-endian MIPS).
func htons(v uint16) uint16 {
	var b [2]byte
	binary.BigEndian.PutUint16(b[:], v)
	return binary.NativeEndian.Uint16(b[:])
}

// Kernel is the real Links: interface flags over ioctl.
type Kernel struct{}

func (Kernel) Up(dev string) (admin, running bool, index int) {
	ifc, err := net.InterfaceByName(dev)
	if err != nil {
		return false, false, 0
	}
	return ifc.Flags&net.FlagUp != 0, ifc.Flags&net.FlagRunning != 0, ifc.Index
}

// ifreq is the kernel's struct ifreq as SIOCGIFFLAGS and SIOCSIFFLAGS use it.
type ifreq struct {
	name  [syscall.IFNAMSIZ]byte
	flags uint16
	_     [22]byte
}

func (Kernel) SetAdmin(dev string, up bool) error {
	if len(dev) >= syscall.IFNAMSIZ {
		return syscall.EINVAL
	}
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	var r ifreq
	copy(r.name[:], dev)
	if _, _, e := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), syscall.SIOCGIFFLAGS, uintptr(unsafe.Pointer(&r))); e != 0 {
		return e
	}
	if up {
		r.flags |= syscall.IFF_UP
	} else {
		r.flags &^= syscall.IFF_UP
	}
	if _, _, e := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), syscall.SIOCSIFFLAGS, uintptr(unsafe.Pointer(&r))); e != 0 {
		return e
	}
	return nil
}

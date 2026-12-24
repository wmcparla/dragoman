package lldp

import (
	"context"
	"encoding/binary"
	"errors"
	"log"
	"net"
	"sort"
	"sync"
	"syscall"
	"time"
)

const (
	Interval   = 30 * time.Second // between our frames on each port, as UniFi switches send
	TTL        = 120              // seconds neighbours keep us: four intervals
	logPerPort = 10               // neighbours logged as new or gone per port and minute; a device can make up any number
	maxPerPort = 8                // neighbours kept per port; more is a broken or hostile device
)

// Port is one switch port the service works on.
type Port struct {
	Netdev string // lan1
	Name   string // "Port 1": our port ID and description
}

// Heard is a neighbour on one of our ports.
type Heard struct {
	Port string // our netdev
	Neighbour
	expires time.Time
}

// Service keeps the neighbour table and, with Transmit, sends our frames.
type Service struct {
	Local    Local
	Ports    []Port
	Transmit bool
	Log      *log.Logger

	mu      sync.Mutex
	med     map[string]MED   // per netdev, what LLDP-MED endpoints there are told; a port not in it has LLDP-MED off
	table   map[string]Heard // port|chassis|port id
	now     func() time.Time
	notes   map[string]note   // per netdev, what was logged and sent lately
	sendErr map[string]string // the last send error logged per port, so a lasting one is logged once
}

// note is how often a port was in the log this minute, and when a new endpoint there was last answered at once.
type note struct {
	since    time.Time
	lines    int
	answered time.Time
}

// logf logs a change of a port's neighbours, at most logPerPort a minute. Caller holds the lock.
func (s *Service) logf(port, format string, args ...any) {
	n := s.notes[port]
	if now := s.clock(); now.Sub(n.since) >= time.Minute {
		n.since, n.lines = now, 0
	}
	if n.lines++; n.lines <= logPerPort {
		s.Log.Printf("lldp: "+port+": "+format, args...)
	} else if n.lines == logPerPort+1 {
		s.Log.Printf("lldp: %s: more changes of neighbour, not logged for a minute", port)
	}
	s.note(port, n)
}

func (s *Service) note(port string, n note) {
	if s.notes == nil {
		s.notes = map[string]note{}
	}
	s.notes[port] = n
}

// Neighbours is every neighbour whose TTL has not run out, by port, then chassis.
func (s *Service) Neighbours() []Heard {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.expire()
	out := make([]Heard, 0, len(s.table))
	for _, h := range s.table {
		out = append(out, h)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Port != out[j].Port {
			return out[i].Port < out[j].Port
		}
		return out[i].ChassisID+out[i].PortID < out[j].ChassisID+out[j].PortID
	})
	return out
}

func (s *Service) clock() time.Time {
	if s.now == nil {
		return time.Now()
	}
	return s.now()
}

// SetMED sets what each port tells LLDP-MED endpoints, from the next frame on.
func (s *Service) SetMED(med map[string]MED) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.med = med
}

// frame is our frame for a port. The LLDP-MED part is there only while a neighbour on the port speaks LLDP-MED, as
// the standard has it for a network device.
func (s *Service) frame(p Port, ttl uint16) []byte {
	s.mu.Lock()
	defer s.mu.Unlock()
	var med *MED
	if m, ok := s.med[p.Netdev]; ok {
		for _, h := range s.table {
			if h.Port == p.Netdev && h.MED {
				med = &m
			}
		}
	}
	return Encode(s.Local, p.Name, ttl, med)
}

// heard records one decoded frame from a port. It is true for a new LLDP-MED endpoint, which gets our frame at once: a
// phone waits only a few seconds for its voice VLAN. Caller holds no lock.
func (s *Service) heard(port string, n Neighbour) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.table == nil {
		s.table = map[string]Heard{}
	}
	key := port + "|" + n.ChassisID + "|" + n.PortID
	_, known := s.table[key]
	if n.TTL == 0 {
		if known {
			delete(s.table, key)
			s.logf(port, "%s %s left", n.ChassisID, n.PortID)
		}
		return false
	}
	if !known {
		count := 0
		for _, h := range s.table {
			if h.Port == port {
				count++
			}
		}
		if count >= maxPerPort {
			return false
		}
		s.logf(port, "neighbour %s %s (%s)", n.ChassisID, n.PortID, n.SystemName)
	}
	s.table[key] = Heard{Port: port, Neighbour: n, expires: s.clock().Add(time.Duration(n.TTL) * time.Second)}
	if known || !n.MED {
		return false
	}
	at := s.notes[port]
	if s.clock().Sub(at.answered) < time.Second { // one answer a second is enough for a phone
		return false
	}
	at.answered = s.clock()
	s.note(port, at)
	return true
}

// forget drops every neighbour of a port (its link went down).
func (s *Service) forget(port string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for k, h := range s.table {
		if h.Port == port {
			delete(s.table, k)
		}
	}
}

func (s *Service) expire() {
	now := s.clock()
	for k, h := range s.table {
		if now.After(h.expires) {
			delete(s.table, k)
		}
	}
}

// htons is v in network byte order, as the kernel wants a protocol number (a no-op on big-endian MIPS).
func htons(v uint16) uint16 {
	var b [2]byte
	binary.BigEndian.PutUint16(b[:], v)
	return binary.NativeEndian.Uint16(b[:])
}

// Run receives and sends LLDP until ctx ends; on the way out it sends a TTL-0 frame on each port with a link, so
// neighbours forget the switch at once. It returns an error only if the socket cannot be opened.
func (s *Service) Run(ctx context.Context) error {
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, int(htons(EtherType)))
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	tv := syscall.Timeval{Sec: 1}
	if err := syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &tv); err != nil {
		return err
	}
	byIndex := map[int]string{}
	for _, p := range s.Ports {
		if ifc, err := net.InterfaceByName(p.Netdev); err == nil {
			byIndex[ifc.Index] = p.Netdev
		}
	}
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		s.receive(ctx, fd, byIndex)
	}()
	t := time.NewTicker(Interval)
	defer t.Stop()
	for {
		s.send(fd, TTL)
		select {
		case <-ctx.Done():
			if s.Transmit {
				s.send(fd, 0)
			}
			wg.Wait()
			return nil
		case <-t.C:
		}
	}
}

// address is where our frames go on one interface.
func address(ifindex int) *syscall.SockaddrLinklayer {
	to := &syscall.SockaddrLinklayer{Protocol: htons(EtherType), Ifindex: ifindex, Halen: 6}
	copy(to.Addr[:], Multicast)
	return to
}

// receive reads frames until ctx ends. A frame from a netdev that is not one of the ports is ignored.
func (s *Service) receive(ctx context.Context, fd int, byIndex map[int]string) {
	buf := make([]byte, 1600)
	for ctx.Err() == nil {
		n, from, err := syscall.Recvfrom(fd, buf, 0)
		if err != nil {
			if !errors.Is(err, syscall.EAGAIN) && !errors.Is(err, syscall.EINTR) {
				s.Log.Printf("lldp: receive: %v", err)
				time.Sleep(time.Second)
			}
			continue
		}
		ll, ok := from.(*syscall.SockaddrLinklayer)
		if !ok || ll.Pkttype == syscall.PACKET_OUTGOING {
			continue
		}
		port, ok := byIndex[ll.Ifindex]
		if !ok {
			continue
		}
		if nb, err := Decode(buf[:n]); err == nil {
			if s.heard(port, nb) && s.Transmit {
				for _, p := range s.Ports {
					if p.Netdev == port {
						_ = syscall.Sendto(fd, s.frame(p, TTL), 0, address(ll.Ifindex)) // the next round logs an error
					}
				}
			}
		}
	}
}

// send sends our frame (when Transmit is on) on every port with a link, and forgets the neighbours of ports
// without one.
func (s *Service) send(fd int, ttl uint16) {
	// One listing for all ports: net.InterfaceByName dumps every interface on each call (~15 ms each here).
	all, err := net.Interfaces()
	if err != nil {
		s.Log.Printf("lldp: %v", err)
		return
	}
	byName := make(map[string]net.Interface, len(all))
	for _, ifc := range all {
		byName[ifc.Name] = ifc
	}
	for _, p := range s.Ports {
		ifc, ok := byName[p.Netdev]
		if !ok || ifc.Flags&net.FlagRunning == 0 {
			s.forget(p.Netdev)
			continue
		}
		if !s.Transmit {
			continue
		}
		msg := ""
		if err := syscall.Sendto(fd, s.frame(p, ttl), 0, address(ifc.Index)); err != nil {
			msg = err.Error()
		}
		if s.sendErr == nil {
			s.sendErr = map[string]string{}
		}
		if msg != s.sendErr[p.Netdev] && msg != "" {
			s.Log.Printf("lldp: send on %s: %s", p.Netdev, msg)
		}
		s.sendErr[p.Netdev] = msg
	}
}

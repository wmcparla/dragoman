package dot1x

import (
	"bytes"
	"context"
	"encoding/binary"
	"log"
	"os"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/bridge"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// lab is a real bridge with a service on it: host1 and host2 are cables to the controlled ports lan1 and lan2, host3 to lan3, which 802.1X leaves
// alone, and uphost to the uplink "trunk", which has VLAN 1 untagged and 20 and 30 tagged.
type lab struct {
	t    *testing.T
	run  func(string) string
	ends map[string]*end
	*Service
	kernel *dying
	logs   logBuffer
	cancel context.CancelFunc
	done   chan struct{}
}

// logBuffer is a log that is read while the service writes it.
type logBuffer struct {
	sync.Mutex
	b bytes.Buffer
}

func (b *logBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.b.Write(p)
}

func (l *lab) text() string {
	l.logs.Lock()
	defer l.logs.Unlock()
	return l.logs.b.String()
}

// end is the far end of a cable: it hears frames and speaks for any number of hosts, as a small switch between them and the port would let them.
type end struct {
	name   string
	l      *listener
	frames chan []byte
}

func newLab(t *testing.T) *lab {
	if os.Getenv("DOT1X_CHILD") == "" {
		t.Parallel() // each is a process of its own that mostly waits
	}
	run := onABridge(t)
	if run == nil {
		return nil
	}
	for _, c := range []string{"ip link add lan3 type veth peer name host3", "ip link set lan3 master switch", "ip link set lan3 up", "ip link set host3 up",
		"ip link add trunk type veth peer name uphost", "ip link set trunk master switch", "ip link set trunk up", "ip link set uphost up",
		"bridge vlan add dev trunk vid 20", "bridge vlan add dev trunk vid 30", "bridge vlan add dev switch vid 30 self", "bridge vlan add dev switch vid 20 self"} {
		run(c)
	}
	l := &lab{t: t, run: run, ends: map[string]*end{}}
	for _, name := range []string{"host1", "host2", "host3", "uphost"} {
		e := &end{name: name, frames: make(chan []byte, 1000)}
		var err error
		if e.l, err = listen(name, received2(), 300, func(f []byte) {
			select {
			case e.frames <- f:
			default:
			}
		}); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(e.l.close)
		l.ends[name] = e
	}
	time.Sleep(200 * time.Millisecond)
	return l
}

// dying is a kernel whose agent can be killed: what it does on its way out does not arrive.
type dying struct {
	bridge.Netlink
	dead atomic.Bool
}

func (b *dying) SetLocked(dev string, on bool) error {
	if b.dead.Load() {
		return nil
	}
	return b.Netlink.SetLocked(dev, on)
}

func (b *dying) DelStatic(dev, m string, vlan int) error {
	if b.dead.Load() {
		return nil
	}
	return b.Netlink.DelStatic(dev, m, vlan)
}

// start runs a service of its own on the bridge, as an agent that starts does.
func (l *lab) start(d openwrt.Dot1X) {
	kernel := &dying{}
	l.kernel = kernel
	l.Service = &Service{MAC: ownMAC, Bridge: kernel, Wire: &Sockets{}, Changes: kernel.Changes, Old: telemetry.Reader{Root: "/", Bridge: "switch"}.FDB, Log: log.New(&l.logs, "", log.Lmicroseconds)}
	l.Set(d, nil)
	ctx, cancel := context.WithCancel(context.Background())
	l.cancel, l.done = cancel, make(chan struct{})
	go func() { defer close(l.done); l.Run(ctx) }()
	time.Sleep(300 * time.Millisecond)
}

func (l *lab) stop() {
	l.cancel()
	<-l.done
	if l.t.Failed() {
		l.t.Log(l.text())
	}
}

func (l *lab) kill() {
	l.kernel.dead.Store(true)
	l.stop()
}

// supplicant answers at an end for a host, as wpa_supplicant and the like do, whenever it is asked who it is.
func (l *lab) supplicant(end string, m mac, user string) {
	var s *listener
	s, err := listen(end, eapolFilter(), 300, func(f []byte) {
		if to := mac(f[:6]); (to == m || to == paeGroup) && len(f) > 22 && f[15] == eapolEAP && f[18] == eapRequest {
			_ = s.send(end, frame(paeGroup, m, append([]byte{eapResponse, f[19], 0, byte(5 + len(user)), eapIdentity}, user...)))
		}
	})
	if err != nil {
		l.t.Fatal(err)
	}
	l.t.Cleanup(s.close)
}

func (l *lab) send(end string, f []byte) {
	if err := l.ends[end].l.send(end, f); err != nil {
		l.t.Fatal(err)
	}
}

// broadcast is one a host sends, such as a DHCP request.
func broadcast(m mac) []byte {
	return append(append(append(bytes.Repeat([]byte{0xff}, 6), m[:]...), 0x12, 0x34), make([]byte, 60)...)
}

func tagged(f []byte, vlan int) []byte {
	return slices.Concat(f[:12], []byte{0x81, 0}, binary.BigEndian.AppendUint16(nil, uint16(vlan)), f[12:])
}

// hears says whether a frame that is right comes out of an end within d.
func (l *lab) hears(end string, d time.Duration, right func(f []byte) bool) bool {
	for late := time.After(d); ; {
		select {
		case f := <-l.ends[end].frames:
			if right(f) {
				return true
			}
		case <-late:
			return false
		}
	}
}

func (l *lab) drain() {
	time.Sleep(30 * time.Millisecond)
	for _, e := range l.ends {
		for len(e.frames) > 0 {
			<-e.frames
		}
	}
}

// works says whether a host has a connection: a broadcast of its own arrives at the uplink, and what the uplink sends to it, and to all, comes back.
func (l *lab) works(end string, m mac) bool {
	server := mac{2, 0, 0, 0, 0, 0x77}
	l.drain()
	l.send(end, broadcast(m))
	if !l.hears("uphost", 100*time.Millisecond, func(f []byte) bool { return mac(f[6:12]) == m }) {
		return false
	}
	answer := broadcast(server)
	for _, to := range []mac{m, mac(bytes.Repeat([]byte{0xff}, 6))} {
		copy(answer, to[:])
		out := answer
		if v := l.vlanOf(end); v > 1 {
			out = tagged(answer, v)
		}
		l.send("uphost", out)
		if !l.hears(end, 100*time.Millisecond, func(f []byte) bool { return mac(f[:6]) == to && mac(f[6:12]) == server }) {
			return false
		}
	}
	return true
}

// vlanOf is the native VLAN of the port at an end.
func (l *lab) vlanOf(end string) int {
	st, err := bridge.Netlink{}.States()
	if err != nil {
		l.t.Fatal(err)
	}
	for v, native := range st["lan"+end[4:]].VLANs {
		if native {
			return v
		}
	}
	return 0
}

// after is how long it takes until f, or -1 if it does not come within d.
func after(d time.Duration, f func() bool) time.Duration {
	for t0 := time.Now(); time.Since(t0) < d; time.Sleep(20 * time.Millisecond) {
		if f() {
			return time.Since(t0)
		}
	}
	return -1
}

// login is a supplicant's: EAPOL-Start, and its name to whoever asks.
func (l *lab) login(end string, m mac, user string) {
	l.drain()
	f := frame(paeGroup, m, nil)
	f[15] = eapolStart
	l.send(end, f)
	var id byte
	if !l.hears(end, 2*time.Second, func(f []byte) bool {
		if binary.BigEndian.Uint16(f[12:14]) != etherType || f[18] != eapRequest || mac(f[:6]) != m {
			return false
		}
		id = f[19]
		return true
	}) {
		l.t.Errorf("%s: %s is not asked who it is", end, m)
		return
	}
	l.send(end, frame(paeGroup, m, append([]byte{eapResponse, id, 0, byte(5 + len(user)), eapIdentity}, user...)))
	if !l.hears(end, 2*time.Second, func(f []byte) bool {
		return binary.BigEndian.Uint16(f[12:14]) == etherType && f[18] == eapSuccess && mac(f[:6]) == m
	}) {
		l.t.Errorf("%s: %s gets no EAP Success", end, m)
	}
}

func (l *lab) config(mode string, idle time.Duration, known ...mac) openwrt.Dot1X {
	p := openwrt.Dot1XPort{Index: 1, Mode: mode, Idle: idle, Native: 1, Tagged: []int{20}}
	q := p
	q.Index = 2
	return openwrt.Dot1X{Servers: []openwrt.Dot1XServer{accepts(l.t, nil, known...)}, Assigned: true, VLANs: []int{1, 20, 30}, Secured: map[string]string{},
		Ports: map[string]openwrt.Dot1XPort{"lan1": p, "lan2": q}}
}

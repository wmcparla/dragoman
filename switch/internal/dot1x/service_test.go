package dot1x

import (
	"bytes"
	"context"
	"encoding/binary"
	"io"
	"log"
	"maps"
	"net"
	"slices"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/bridge"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// world is a bridge, its wires and a clock, all modelled; the RADIUS server is a real one on the loopback.
type world struct {
	*Service
	t       *testing.T
	ports   map[string]bridge.PortState
	fdb     map[string]string // "mac vlan": netdev
	link    map[string]bridge.Link
	gate    map[string]bool
	sent    map[string][][]byte
	at      time.Time
	failOn  string // SetLocked fails on this port
	noFlood bool   // the driver knows no flood flags
	own     []mac  // of the switch's interfaces
	byHand  mac    // a permanent entry that is on none
	listed  int    // times the interfaces were listed
	logs    bytes.Buffer
	cancel  context.CancelFunc
}

func (w *world) States() (map[string]bridge.PortState, error) {
	out := map[string]bridge.PortState{}
	for dev, st := range w.ports {
		st.VLANs = maps.Clone(st.VLANs)
		out[dev] = st
	}
	return out, nil
}
func (w *world) SetLocked(dev string, on bool) error {
	st, ok := w.ports[dev]
	if !ok || dev == w.failOn {
		return io.ErrUnexpectedEOF
	}
	st.Locked = on
	w.ports[dev] = st
	return nil
}
func (w *world) SetFlood(dev string, on bool) error {
	if w.noFlood {
		return syscall.EOPNOTSUPP
	}
	st := w.ports[dev]
	st.Flood = on
	w.ports[dev] = st
	return nil
}
func key(mac string, vlan int) string {
	return mac + " " + string(rune('0'+vlan/10)) + string(rune('0'+vlan%10))
}
func (w *world) AddStatic(dev, mac string, vlan int) error {
	w.fdb[key(mac, vlan)] = dev
	return nil
}
func (w *world) DelStatic(dev, mac string, vlan int) error {
	if w.fdb[key(mac, vlan)] == dev {
		delete(w.fdb, key(mac, vlan))
	}
	return nil
}
func (w *world) Where(_, mac string, vlan int) (string, error) { return w.fdb[key(mac, vlan)], nil }
func (w *world) AddVLAN(dev string, v bridge.VLAN) error {
	w.ports[dev].VLANs[v.ID] = v.Native
	return nil
}
func (w *world) DelVLAN(dev string, id int) error { delete(w.ports[dev].VLANs, id); return nil }
func (w *world) Link(dev string) bridge.Link      { return w.link[dev] }

func (w *world) Own() (out []net.HardwareAddr, err error) {
	w.listed++
	for _, m := range w.own {
		out = append(out, m[:])
	}
	return out, nil
}
func (w *world) Permanent(_, mac string, _ []int) (bool, error) { return mac == w.byHand.String(), nil }

func (w *world) Watch(string, []mac, bool, func([]byte, bool)) error { return nil }
func (w *world) Unwatch(string)                                      {}
func (w *world) Send(dev string, f []byte) error {
	w.sent[dev] = append(w.sent[dev], f)
	return nil
}

var ownMAC = mac{2, 0, 0, 0, 0, 1}

func newWorld(t *testing.T) *world {
	w := &world{t: t, ports: map[string]bridge.PortState{}, fdb: map[string]string{}, link: map[string]bridge.Link{},
		gate: map[string]bool{}, sent: map[string][][]byte{}, at: time.Unix(1e9, 0)}
	for _, dev := range []string{"lan1", "lan2", "lan3"} {
		w.ports[dev] = bridge.PortState{Flood: true, VLANs: map[int]bool{1: true, 20: false}}
		w.link[dev] = bridge.Link{Up: true}
	}
	w.Service = &Service{MAC: ownMAC, Bridge: w, Wire: w, Log: log.New(&w.logs, "", 0), Wait: 100 * time.Millisecond,
		Gate: func(dev string, on bool) error { w.gate[dev] = on; return nil }, now: func() time.Time { return w.at }}
	w.init()
	ctx, cancel := context.WithCancel(context.Background())
	w.cancel = cancel
	t.Cleanup(cancel)
	w.ctx, w.Service.ports, w.gone, w.logged = ctx, map[string]*port{}, map[string]bool{}, map[string]string{}
	return w
}

func dot1x(srv openwrt.Dot1XServer, modes map[string]string) openwrt.Dot1X {
	d := openwrt.Dot1X{Servers: []openwrt.Dot1XServer{srv}, Assigned: true, VLANs: []int{1, 20, 30}, Ports: map[string]openwrt.Dot1XPort{}}
	for dev, m := range modes {
		d.Ports[dev] = openwrt.Dot1XPort{Index: 1, Mode: m, Native: 1, Tagged: []int{20}}
	}
	return d
}

// pass moves the clock on, a second at a time.
func (w *world) pass(d time.Duration) {
	for ; d > 0; d -= time.Second {
		w.at = w.at.Add(time.Second)
		w.step(true)
	}
}

// settle takes the RADIUS answers that are on their way.
func (w *world) settle() {
	w.t.Helper()
	for range 100 {
		busy := false
		for _, p := range w.Service.ports {
			busy = busy || p.busy() > 0
		}
		if !busy {
			w.step(false)
			w.step(false)
			return
		}
		select {
		case f := <-w.events:
			f()
		case <-time.After(3 * time.Second):
			w.t.Fatal("no answer")
		}
	}
}

func (w *world) data(dev string, m mac) {
	w.heard(w.Service.ports[dev], append(append(bytes.Repeat([]byte{0xff}, 6), m[:]...), make([]byte, 50)...))
	w.settle()
}

func (w *world) eap(dev string, m mac, typ byte, eap []byte) {
	f := frame(paeGroup, m, eap)
	f[15] = typ
	w.eapol(w.Service.ports[dev], f)
	w.settle()
}

func (w *world) lastTo(dev string) []byte {
	f := w.sent[dev][len(w.sent[dev])-1]
	return whole(f[18:])
}

// login goes through one EAP exchange with the server of accepts.
func (w *world) login(dev string, m mac, user string) {
	w.eap(dev, m, eapolStart, nil)
	id := w.lastTo(dev)[1]
	w.eap(dev, m, eapolEAP, append([]byte{eapResponse, id, 0, byte(5 + len(user)), eapIdentity}, user...))
}

func (w *world) in(m mac) (out []string) {
	for k, dev := range w.fdb {
		if strings.HasPrefix(k, m.String()) {
			out = append(out, dev+k[17:])
		}
	}
	slices.Sort(out)
	return out
}

func field(req []byte, typ byte) string {
	for at := 20; at < len(req); at += int(req[at+1]) {
		if req[at] == typ {
			return string(req[at+2 : at+int(req[at+1])])
		}
	}
	return ""
}

// accepts lets in user "good", "v20" in VLAN 20, "v99" in one that is not there, "renew" and "short" for 60 s, and the addresses given.
func accepts(t *testing.T, asked *atomic.Int32, macs ...mac) openwrt.Dot1XServer {
	vlan := func(id string) []attribute {
		return []attribute{{attrTunnelType, u32(0, 13)}, {attrTunnelMedium, u32(0, 6)}, {attrTunnelGroup, []byte(id)}}
	}
	return server(t, func(req []byte) [][]byte {
		if asked != nil {
			asked.Add(1)
		}
		user := field(req, attrUserName)
		attrs, ok := map[string][]attribute{"good": nil, "v20": vlan("20"), "v99": vlan("99"), "short": {{attrSessionTimeout, u32(0, 60)}},
			"renew": {{attrSessionTimeout, u32(0, 60)}, {attrTerminationAction, u32(0, 1)}}}[user]
		for _, m := range macs {
			ok = ok || user == m.plain() && field(req, attrUserPassword) != ""
		}
		switch {
		case user == "down":
			return nil
		case !ok:
			return [][]byte{reply(req, accessReject, secret)}
		}
		return [][]byte{reply(req, accessAccept, secret, attrs...)}
	})
}

var a, b = mac{2, 0, 0, 0, 0, 0xa}, mac{2, 0, 0, 0, 0, 0xb}

func start(t *testing.T, d openwrt.Dot1X, set ...func(*world)) *world {
	w := newWorld(t)
	for _, f := range set {
		f(w)
	}
	w.Set(d, nil)
	w.pass(5 * time.Second)
	return w
}

func TestAPortIsShutUntilSomebodyIsLetIn(t *testing.T) {
	w := start(t, dot1x(accepts(t, nil), map[string]string{"lan2": openwrt.Dot1XMultiHost}))
	if st := w.ports["lan2"]; !st.Locked || st.Flood || !w.gate["lan2"] {
		t.Fatalf("%+v gate %v", st, w.gate)
	}
	if st := w.ports["lan1"]; st.Locked || !st.Flood {
		t.Errorf("a port that is not controlled: %+v", st)
	}
	w.login("lan2", a, "bad")
	if len(w.fdb) != 0 || w.lastTo("lan2")[0] != eapFailure {
		t.Errorf("refused, and yet %v", w.fdb)
	}
	w.login("lan2", b, "good")
	if got := w.in(b); !slices.Equal(got, []string{"lan2 01", "lan2 20"}) || w.lastTo("lan2")[0] != eapSuccess || !w.Authorized("lan2") {
		t.Errorf("%v", got)
	}
	if st := w.ports["lan2"]; !st.Locked || !st.Flood || len(w.in(a)) != 0 {
		t.Errorf("only the host is let in: %+v %v", st, w.fdb)
	}
	w.eap("lan2", a, eapolLogoff, nil)
	if len(w.in(b)) == 0 {
		t.Error("another host's logoff put it out")
	}
	w.eap("lan2", b, eapolLogoff, nil)
	if len(w.fdb) != 0 || w.ports["lan2"].Flood {
		t.Errorf("after the logoff: %v", w.fdb)
	}
}

func TestCredentialsOpenThePort(t *testing.T) {
	d := dot1x(accepts(t, nil), map[string]string{"lan2": openwrt.Dot1XAuto})
	w := start(t, d)
	w.login("lan2", a, "good")
	if w.ports["lan2"].Locked || len(w.fdb) != 0 {
		t.Fatalf("not opened: %+v %v", w.ports["lan2"], w.fdb)
	}
	// A cable pulled and put back between two looks.
	w.link["lan2"] = bridge.Link{Up: true, Downs: 1}
	w.step(true)
	if !w.ports["lan2"].Locked || w.Authorized("lan2") {
		t.Error("open after the link was down")
	}
	// With a port security list it opens to the list, not to everybody.
	p := d.Ports["lan2"]
	p.Allow = []string{a.String(), b.String()}
	d.Ports = map[string]openwrt.Dot1XPort{"lan2": p}
	w.Set(d, nil)
	w.pass(3 * time.Second)
	c := mac{2, 0, 0, 0, 0, 0xc}
	w.eap("lan2", c, eapolStart, nil)
	if w.Service.ports["lan2"].hosts[c] != nil {
		t.Error("a host that is not on the list may try")
	}
	w.login("lan2", a, "good")
	if !w.ports["lan2"].Locked || len(w.in(a)) != 2 || len(w.in(b)) != 2 {
		t.Errorf("%+v %v", w.ports["lan2"], w.fdb)
	}
}

func TestAlwaysUnauthorized(t *testing.T) {
	var asked atomic.Int32
	w := start(t, dot1x(accepts(t, &asked, a), map[string]string{"lan2": openwrt.Dot1XForceUnauthorized}))
	w.data("lan2", a)
	w.eap("lan2", a, eapolStart, nil)
	if st := w.ports["lan2"]; !st.Locked || st.Flood || w.gate["lan2"] || asked.Load() != 0 || len(w.sent["lan2"]) != 0 {
		t.Errorf("%+v gate %v asked %d", st, w.gate["lan2"], asked.Load())
	}
}

func TestTheVLANTheServerGives(t *testing.T) {
	w := start(t, dot1x(accepts(t, nil, b), map[string]string{"lan2": openwrt.Dot1XMACBased}))
	w.login("lan2", a, "v99")
	if len(w.fdb) != 0 || w.lastTo("lan2")[0] != eapFailure {
		t.Errorf("a VLAN that is not there: %v", w.fdb)
	}
	w.pass(11 * time.Second)
	w.login("lan2", a, "v20")
	if got := w.in(a); !slices.Equal(got, []string{"lan2 20"}) || !maps.Equal(w.ports["lan2"].VLANs, map[int]bool{20: true}) {
		t.Fatalf("%v %v", got, w.ports["lan2"].VLANs)
	}
	w.data("lan2", b) // the server knows it, without a VLAN
	if len(w.in(b)) != 0 {
		t.Error("two hosts in different VLANs on one port")
	}
	w.eap("lan2", a, eapolLogoff, nil)
	if !maps.Equal(w.ports["lan2"].VLANs, map[int]bool{1: true, 20: false}) {
		t.Errorf("the port's own VLANs are not back: %v", w.ports["lan2"].VLANs)
	}
}

func TestWhenNoServerAnswers(t *testing.T) {
	w := start(t, dot1x(accepts(t, nil), map[string]string{"lan2": openwrt.Dot1XMultiHost}))
	w.login("lan2", a, "down")
	if len(w.fdb) != 0 {
		t.Error("let in without an answer")
	}
	w.login("lan2", b, "good")
	w.login("lan2", b, "down") // as a forged EAPOL-Start would
	if len(w.in(b)) == 0 {
		t.Error("a session that has not run out ended")
	}
	w.Set(openwrt.Dot1X{Ports: w.cfg.Ports}, nil)
	w.step(true)
	if w.pass(3 * time.Second); len(w.fdb) != 0 {
		t.Error("let in under the old servers, and still in")
	}
	w.login("lan2", b, "good")
	if len(w.fdb) != 0 || !w.ports["lan2"].Locked {
		t.Error("let in without a server")
	}
}

func TestSessionsEnd(t *testing.T) {
	var asked atomic.Int32
	w := start(t, dot1x(accepts(t, &asked), map[string]string{"lan2": openwrt.Dot1XMultiHost, "lan3": openwrt.Dot1XMultiHost}))
	w.login("lan2", a, "short")
	w.login("lan3", b, "renew")
	w.pass(61 * time.Second)
	if len(w.in(a)) != 0 || len(w.in(b)) == 0 {
		t.Fatalf("after its time: %v", w.fdb)
	}
	id := w.lastTo("lan3")[1]
	w.eap("lan3", b, eapolEAP, append([]byte{eapResponse, id, 0, 10, eapIdentity}, "renew"...))
	if asked.Load() != 3 || len(w.in(b)) == 0 {
		t.Fatalf("not renewed: %v, asked %d", w.fdb, asked.Load())
	}
	w.pass(80 * time.Second)
	if len(w.in(b)) != 0 {
		t.Error("in without answering the renewal")
	}
}

func TestFallback(t *testing.T) {
	d := dot1x(accepts(t, nil, b), map[string]string{"lan2": openwrt.Dot1XMACBased, "lan3": openwrt.Dot1XMultiHost})
	d.Fallback = 30
	w := start(t, d)
	w.data("lan2", a)
	if got := w.in(a); !slices.Equal(got, []string{"lan2 30"}) || !maps.Equal(w.ports["lan2"].VLANs, map[int]bool{30: true}) || w.Authorized("lan2") {
		t.Fatalf("%v %v", got, w.ports["lan2"].VLANs)
	}
	w.data("lan2", b)
	if len(w.in(a)) != 0 || len(w.in(b)) != 2 {
		t.Errorf("a host that is let in decides on the port's VLAN: %v", w.fdb)
	}
	c := mac{2, 0, 0, 0, 0, 0xc}
	w.data("lan3", c)
	w.pass(25 * time.Second)
	if !slices.Equal(w.in(c), []string{"lan3 30"}) {
		t.Errorf("a host that does not speak 802.1X: %v", w.in(c))
	}
	w.login("lan3", c, "down")
	if got := w.in(c); !slices.Equal(got, []string{"lan3 30"}) {
		t.Errorf("%v", got)
	}
}

func TestAnAddressInUseElsewhere(t *testing.T) {
	w := start(t, dot1x(accepts(t, nil, a, b), map[string]string{"lan1": openwrt.Dot1XMultiHost, "lan2": openwrt.Dot1XMACBased, "lan3": openwrt.Dot1XMACBased}))
	w.data("lan2", a)
	w.data("lan3", a)
	if got := w.in(a); !slices.Equal(got, []string{"lan2 01", "lan2 20"}) {
		t.Fatalf("an address moved without a proof: %v", got)
	}
	w.login("lan1", a, "good")
	if got := w.in(a); !slices.Equal(got, []string{"lan1 01", "lan1 20"}) {
		t.Errorf("a host that proves itself moves: %v", got)
	}
	w.cfg.Secured = map[string]string{b.String(): "lan1"}
	w.data("lan3", b)
	if len(w.in(b)) != 0 {
		t.Error("an address port security keeps on another port let in")
	}
	w.data("lan3", ownMAC)
	w.data("lan3", mac{3, 0, 0, 0, 0, 1})
	if h := w.Service.ports["lan3"].hosts; h[ownMAC] != nil || h[mac{3, 0, 0, 0, 0, 1}] != nil {
		t.Error("the switch's own and group addresses are no hosts")
	}
}

// The bridge's address is not always the one in the settings, and a host that gets it takes the switch's place.
func TestTheSwitchsOwnAddresses(t *testing.T) {
	own, vlanDev, byHand := mac{2, 0, 0, 0, 1, 1}, mac{2, 0, 0, 0, 1, 2}, mac{2, 0, 0, 0, 1, 3}
	router := mac{0, 0, 0x5e, 0, 1, 7} // a virtual router's address (VRRP) is a host's like any other
	d := dot1x(accepts(t, nil, ownMAC, own, vlanDev, byHand, router, a), map[string]string{"lan1": openwrt.Dot1XAuto, "lan2": openwrt.Dot1XMACBased,
		"lan3": openwrt.Dot1XMultiHost})
	d.Fallback = 30
	p := d.Ports["lan1"]
	p.Allow = []string{own.String(), a.String()}
	d.Ports["lan1"] = p
	w := start(t, d, func(w *world) { w.own, w.byHand = []mac{own, own, vlanDev}, byHand })
	try := func(m mac) {
		w.data("lan2", m)                 // by its address
		w.eap("lan3", m, eapolStart, nil) // with 802.1X
		w.pass(25 * time.Second)          // and silent after it, which leads to the fallback VLAN
	}
	for _, m := range []mac{ownMAC, own, vlanDev, byHand} {
		try(m)
		if len(w.in(m)) != 0 || w.Service.ports["lan2"].hosts[m] != nil || w.Service.ports["lan3"].hosts[m] != nil {
			t.Errorf("%s is the switch's, and yet %v", m, w.in(m))
		}
	}
	w.login("lan1", a, "good") // the port opens to its list
	if len(w.in(own)) != 0 || len(w.in(a)) != 2 {
		t.Errorf("of the list: %v", w.fdb)
	}
	w.data("lan2", router)
	if len(w.in(router)) != 2 {
		t.Errorf("a virtual router: %v", w.fdb)
	}
	// A host that is in, and then the bridge gets its address.
	w.login("lan3", b, "good")
	w.own = []mac{b}
	w.pass(2 * time.Minute)
	if len(w.in(b)) != 0 {
		t.Errorf("still in: %v", w.fdb)
	}
	if w.data("lan2", own); len(w.in(own)) != 2 {
		t.Errorf("an address that is not the switch's any more: %v", w.fdb)
	}
}

func TestAFloodFromTheSwitchsAddress(t *testing.T) {
	own := mac{2, 0, 0, 0, 1, 1}
	w := start(t, dot1x(accepts(t, nil), map[string]string{"lan2": openwrt.Dot1XMACBased}), func(w *world) { w.own = []mac{own} })
	before := w.listed
	for range 60 {
		for range 50 {
			w.data("lan2", own)
			w.data("lan2", ownMAC)
			w.eap("lan2", own, eapolStart, nil)
		}
		w.pass(time.Second)
	}
	if n := strings.Count(w.logs.String(), "an address of this switch"); n != 1 || w.listed-before > 2 {
		t.Errorf("logged %d times, interfaces listed %d times", n, w.listed-before)
	}
}

func TestSilentHosts(t *testing.T) {
	d := dot1x(accepts(t, nil, a, b), map[string]string{"lan2": openwrt.Dot1XMACBased})
	p := d.Ports["lan2"]
	p.Idle = time.Minute
	d.Ports["lan2"] = p
	w := start(t, d)
	w.data("lan2", a)
	w.data("lan2", b)
	w.pass(31 * time.Second)
	if len(w.fdb) != 0 {
		t.Fatalf("half way, both are asked to show themselves: %v", w.fdb)
	}
	w.data("lan2", b)
	if len(w.in(b)) != 2 {
		t.Error("its next frame does not bring it back")
	}
	w.pass(30 * time.Second)
	if h := w.Service.ports["lan2"].hosts; h[a] != nil && h[a].in || !h[b].in {
		t.Errorf("%+v", h[a])
	}
	// Alone on the port, its counter is enough, until a stranger is heard there.
	talk := func(d time.Duration) {
		for ; d > 0; d -= time.Second {
			l := w.link["lan2"]
			l.Rx++
			w.link["lan2"] = l
			w.pass(time.Second)
		}
	}
	delete(w.Service.ports["lan2"].hosts, a)
	w.end(w.Service.ports["lan2"], w.Service.ports["lan2"].hosts[b], "for the test")
	w.data("lan2", b)
	w.pass(31 * time.Second)
	if w.Service.ports["lan2"].hosts[b].probing {
		t.Error("a host's own frames from before it was let in taken for a stranger's")
	}
	talk(3 * time.Minute)
	if h := w.Service.ports["lan2"].hosts[b]; !h.in || h.probing {
		t.Errorf("a host that talks: %+v", h)
	}
	for range 9 {
		w.data("lan2", mac{2, 0, 0, 0, 0, 0xc})
		talk(8 * time.Second)
	}
	if h := w.Service.ports["lan2"].hosts[b]; h != nil && h.in {
		t.Error("a stranger's frames count for a host that is silent")
	}
}

func TestAFloodOfHosts(t *testing.T) {
	var asked atomic.Int32
	w := start(t, dot1x(accepts(t, &asked), map[string]string{"lan2": openwrt.Dot1XMACBased}))
	for s := range 20 {
		for i := range 200 {
			w.data("lan2", mac{2, 1, byte(s), 0, 0, byte(i)})
		}
		w.pass(time.Second)
	}
	if n := len(w.Service.ports["lan2"].hosts); asked.Load() > newBurst+20 || n > maxHosts {
		t.Errorf("asked %d times, %d hosts kept", asked.Load(), n)
	}
}

func TestALockThatIsNotTaken(t *testing.T) {
	w := newWorld(t)
	w.failOn = "lan2"
	w.Set(dot1x(accepts(t, nil), map[string]string{"lan2": openwrt.Dot1XAuto}), nil)
	w.pass(5 * time.Second)
	if w.gate["lan2"] || !strings.Contains(w.logs.String(), "NOT LOCKED") {
		t.Errorf("gate %v: %s", w.gate, w.logs.String())
	}
}

func TestAPortMadeAnew(t *testing.T) {
	w := start(t, dot1x(accepts(t, nil), map[string]string{"lan2": openwrt.Dot1XMultiHost}))
	w.login("lan2", a, "good")
	w.ports["lan2"] = bridge.PortState{Flood: true, VLANs: map[int]bool{1: true, 20: false}} // as netifd makes it
	clear(w.fdb)
	w.step(false)
	if !w.ports["lan2"].Locked {
		t.Fatal("left open")
	}
	if w.pass(3 * time.Second); len(w.in(a)) != 2 {
		t.Errorf("the host is not back: %v", w.fdb)
	}
}

func TestStartingAndStopping(t *testing.T) {
	w := newWorld(t)
	w.fdb[key(a.String(), 1)] = "lan2" // of a run before
	w.fdb[key(b.String(), 1)] = "lan1"
	w.Old = func() ([]telemetry.FDBEntry, error) {
		return []telemetry.FDBEntry{{MAC: a.String(), Netdev: "lan2", VLAN: 1, Static: true}, {MAC: b.String(), Netdev: "lan1", VLAN: 1, Static: true}}, nil
	}
	w.Set(dot1x(accepts(t, nil), map[string]string{"lan2": openwrt.Dot1XAuto}), nil)
	w.step(true)
	if len(w.in(a)) != 0 || len(w.in(b)) != 1 || !w.ports["lan2"].Locked {
		t.Fatalf("%v", w.fdb)
	}
	w.pass(3 * time.Second)
	w.login("lan2", a, "good")
	w.close()
	if !w.ports["lan2"].Locked || w.gate["lan2"] {
		t.Error("a stop leaves the port open")
	}
	w.login("lan2", a, "good")
	w.Set(openwrt.Dot1X{Ports: map[string]openwrt.Dot1XPort{}}, []string{"lan2"}) // forgotten, netifd's option still there
	w.step(true)
	if st := w.ports["lan2"]; st.Locked || !st.Flood || !w.gate["lan2"] || len(w.fdb) != 1 {
		t.Errorf("not given back: %+v gate %v %v", st, w.gate, w.fdb)
	}
	w.link["lan2"] = bridge.Link{}
	w.gate["lan2"] = false // as netifd does
	w.step(true)
	w.link["lan2"] = bridge.Link{Up: true, Downs: 1}
	if w.step(true); !w.gate["lan2"] {
		t.Error("not opened again after a link change")
	}
}

func TestFilters(t *testing.T) {
	run := func(f []byte, known ...mac) bool { return bpf(t, hostFilter(known), f) }
	from := func(m mac) []byte { return append(append(make([]byte, 6), m[:]...), 8, 0, 0, 0) }
	if !run(from(a)) || run(from(a), b, a) || !run(from(mac{2, 0, 0, 0, 1, 0xa}), a) || !run(from(mac{4, 0, 0, 0, 0, 0xa}), a) {
		t.Error("the filter of known hosts")
	}
	if e := frame(paeGroup, a, identityRequest(1)); run(e) || !bpf(t, eapolFilter(), e) || bpf(t, eapolFilter(), from(a)) {
		t.Error("the EAPOL filter")
	}
}

// bpf runs a filter on a received frame.
func bpf(t *testing.T, prog []syscall.SockFilter, f []byte) bool {
	t.Helper()
	acc := uint32(0)
	for pc := 0; pc < len(prog); pc++ {
		switch i := prog[pc]; i.Code {
		case ldW:
			if acc = 0; i.K != adPktType {
				acc = binary.BigEndian.Uint32(f[i.K:])
			}
		case ldH:
			acc = uint32(binary.BigEndian.Uint16(f[i.K:]))
		case jeq:
			if acc == i.K {
				pc += int(i.Jt)
			} else {
				pc += int(i.Jf)
			}
		case ret:
			return i.K != 0
		}
	}
	t.Fatal("the filter does not end")
	return false
}

// A driver that cannot keep broadcasts from a port: one that waits for a password is in no VLAN until somebody is in. One that lets
// hosts in by address stays in its VLANs, as their first frame has to get here.
func TestWithoutFloodControl(t *testing.T) {
	d := dot1x(accepts(t, nil), map[string]string{"lan2": openwrt.Dot1XMultiHost, "lan3": openwrt.Dot1XMACBased})
	w := start(t, d, func(w *world) { w.noFlood = true })
	if v := w.ports["lan2"].VLANs; len(v) != 0 {
		t.Errorf("a shut port is in %v", v)
	}
	if len(w.ports["lan3"].VLANs) == 0 {
		t.Error("the port for addresses is in no VLAN")
	}
	w.login("lan2", a, "good")
	if v := w.ports["lan2"].VLANs; len(v) != 2 || len(w.in(a)) != 2 {
		t.Errorf("let in: VLANs %v, entries %v", v, w.fdb)
	}
	w.eap("lan2", a, eapolLogoff, nil)
	if v := w.ports["lan2"].VLANs; len(v) != 0 || len(w.fdb) != 0 {
		t.Errorf("after the logoff: %v %v", v, w.fdb)
	}
	if n := strings.Count(w.logs.String(), "cannot keep broadcasts"); n != 1 {
		t.Errorf("said %d times", n)
	}
}

func TestTheNameThatIsReported(t *testing.T) {
	var names atomic.Pointer[[]string] // in the server's answer; nil: none
	srv := server(t, func(req []byte) [][]byte {
		if field(req, attrUserName) == "stranger" {
			return [][]byte{reply(req, accessReject, secret)}
		}
		var attrs []attribute
		if all := names.Load(); all != nil {
			for _, n := range *all {
				attrs = append(attrs, attribute{attrUserName, []byte(n)})
			}
		}
		return [][]byte{reply(req, accessAccept, secret, attrs...)}
	})
	w := start(t, dot1x(srv, map[string]string{"lan1": openwrt.Dot1XMultiHost, "lan2": openwrt.Dot1XMACBased, "lan3": openwrt.Dot1XAuto}))
	answer := func(n ...string) {
		names.Store(&n)
		w.pass(2 * time.Second) // new authentications are counted
	}
	want := func(what, dev string, m mac, name string) {
		t.Helper()
		if got, ok := w.Users(dev)[m.String()]; got != name || ok != (name != "") {
			t.Errorf("%s: %q, not %q", what, got, name)
		}
	}
	in := func(what, dev string, m mac) {
		t.Helper()
		if h := w.Service.ports[dev].hosts[m]; h == nil || !h.in {
			t.Fatalf("%s: not in", what)
		}
	}
	w.login("lan1", a, "anonymous@example.org")
	want("the server names nobody", "lan1", a, "anonymous@example.org")
	answer("alice@example.org")
	w.login("lan1", a, "anonymous@example.org")
	want("the server's name", "lan1", a, "alice@example.org")
	answer("bob@example.org")
	w.login("lan1", b, "anonymous@example.org")
	want("another host", "lan1", b, "bob@example.org")
	want("the first beside it", "lan1", a, "alice@example.org")

	// Authenticating again: the name stays until the server has answered, and through a refusal that does not end the session.
	w.eap("lan1", a, eapolStart, nil)
	want("while it is asked", "lan1", a, "alice@example.org")
	answer("carol@example.org")
	w.login("lan1", a, "anonymous@example.org")
	want("somebody else at the same host", "lan1", a, "carol@example.org")
	for _, both := range [][]string{{"anonymous@example.org", "alice"}, {"alice", "anonymous@example.org"}, {"alice", "alice"}} { // FreeRADIUS sends the first
		answer(both...)
		w.login("lan1", a, "anonymous@example.org")
		want("the host's own name beside the other", "lan1", a, "alice")
	}
	answer("anonymous@example.org", "alice", "bob")
	w.login("lan1", a, "anonymous@example.org")
	want("two others", "lan1", a, "")
	answer("dave\nlan1: root let in")
	w.login("lan1", a, "anonymous@example.org")
	in("a name that cannot be used", "lan1", a)
	want("a name that cannot be used", "lan1", a, "")
	if !strings.Contains(w.logs.String(), "lan1: the server's user name for "+a.String()+" cannot be used") {
		t.Error("nothing said about the name")
	}
	answer("")
	w.login("lan1", a, "anonymous@example.org")
	want("an empty one", "lan1", a, "anonymous@example.org")
	w.login("lan1", a, "\x1b[2J")
	in("a host's own name that cannot be used", "lan1", a)
	want("a host's own name that cannot be used", "lan1", a, "")

	// By address: the address is no name, whatever way the server writes it.
	c := mac{2, 0, 0, 0, 0xab, 0xc}
	for _, n := range []string{"", c.plain(), c.String(), c.dashed()} {
		answer(n)
		w.data("lan2", c)
		in("by address", "lan2", c)
		want("by address", "lan2", c, "")
		w.end(w.Service.ports["lan2"], w.Service.ports["lan2"].hosts[c], "test")
		w.pass(time.Second)
	}
	answer("label printer")
	w.data("lan2", c)
	want("the server knows whose address it is", "lan2", c, "label printer")

	// It goes with the session, and to the port the host moves to.
	answer("carol@example.org")
	w.login("lan3", a, "anonymous@example.org")
	want("moved", "lan3", a, "carol@example.org")
	want("the port it left", "lan1", a, "")
	w.eap("lan3", a, eapolLogoff, nil)
	want("logged off", "lan3", a, "")
	w.login("lan3", a, "stranger")
	want("refused", "lan3", a, "")
	for _, n := range []string{"alice", "bob", "carol", "dave", "anonymous", "printer", "\x1b"} {
		if strings.Contains(w.logs.String(), n) {
			t.Errorf("%q is in the log", n)
		}
	}
}

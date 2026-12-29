// Package dot1x is 802.1X on the switch's ports (docs/switch.md, "802.1X"): a pass-through authenticator that carries EAP between
// the hosts and the RADIUS servers, MAC authentication, and the state of the bridge ports that follows from both.
//
// A controlled port is locked: the bridge, and the switch chip under it, take frames only from addresses with a static entry
// on the port, and those are the hosts that were let in. The agent never decides on a credential, the RADIUS server does,
// and nothing but a verified Access-Accept lets a host in.
package dot1x

import (
	"cmp"
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"log"
	"maps"
	"net"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/bridge"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// The limits on what a host nobody has authenticated can make the agent keep or do.
const (
	maxHosts    = 64 // hosts remembered on a port, let in or not
	maxIn       = 32 // of those, let in or in the fallback VLAN
	maxAsking   = 4  // conversations with a RADIUS server at a time, per port
	maxRounds   = 60 // packets of one authentication
	newBurst    = 10 // authentications begun on a port at once, and one more each second
	requestWait = 5 * time.Second
	eapWait     = 10 * time.Second
	tries       = 3 // of a request to a host
	helloEvery  = 30 * time.Second
	gateDelay   = 1500 * time.Millisecond
	minSession  = 30 * time.Second
	fallbackTry = 5 * time.Minute  // a host in the fallback VLAN is asked about by its address again
	ownEvery    = time.Minute      // the switch's own addresses are read again without a link change
	checkEvery  = 10 * time.Second // the hosts' entries are looked for in the bridge
	ownLog      = 10 * time.Minute
)

// Bridge is the kernel's bridge (bridge.Netlink).
type Bridge interface {
	States() (map[string]bridge.PortState, error)
	SetLocked(netdev string, on bool) error
	SetFlood(netdev string, on bool) error
	AddStatic(netdev, mac string, vlan int) error
	DelStatic(netdev, mac string, vlan int) error
	Where(netdev, mac string, vlan int) (string, error)
	AddVLAN(netdev string, v bridge.VLAN) error
	DelVLAN(netdev string, id int) error
	Link(netdev string) bridge.Link
	Own() ([]net.HardwareAddr, error)
	Permanent(netdev, mac string, vlans []int) (bool, error)
}

// Wire is the frames of the ports.
type Wire interface {
	// Watch gives f a port's EAPOL frames (eap) and, if others is not nil, the start of each other frame whose sender is not in it.
	// Calling it again changes others only.
	Watch(netdev string, others []mac, all bool, f func(frame []byte, eap bool)) error
	Unwatch(netdev string)
	Send(netdev string, frame []byte) error
}

// Service is the authenticator of every controlled port.
type Service struct {
	MAC     mac // the switch's, and its name, for the RADIUS server
	Name    string
	Bridge  Bridge
	Wire    Wire
	Gate    func(netdev string, open bool) error       // netifd's auth_status of a port with `option auth '1'`
	Old     func() ([]telemetry.FDBEntry, error)       // the MAC table, read once at the start
	Changes func(stop <-chan struct{}, f func()) error // calls f when a link changed; nil: the clock alone
	Log     *log.Logger
	Wait    time.Duration // for a RADIUS answer; 0: 2 s

	events chan func()
	now    func() time.Time

	mu      sync.Mutex // what the agent sets and reads
	want    openwrt.Dot1X
	release []string
	set     bool
	open    map[string]bool
	users   map[string]map[string]string // by netdev and address; made anew, never changed

	ctx    context.Context
	cfg    openwrt.Dot1X
	ports  map[string]*port
	server int             // the one that answered last
	floods bool            // the driver cannot keep broadcasts from a port
	gone   map[string]bool // ports with netifd's option that nobody controls, and are open
	logged map[string]string
	own    map[mac]bool // the addresses of the switch itself, which no host may have
	ownAt  time.Time    // when they were read; zero: a link changed since
}

type port struct {
	openwrt.Dot1XPort
	dev     string
	hosts   map[mac]*host
	link    bridge.Link
	since   time.Time // when the port was first seen in the bridge with a link
	gate    bool      // netifd was told that the port may have its VLANs
	locked  bool      // as last set here
	told    time.Time // when the log last heard of a host that was not let in
	entries map[entry]bool
	checked time.Time // when they were last looked for in the bridge
	hello   time.Time
	helloID byte
	tokens  float64 // of new authentications
	tokenAt time.Time
	rxAt    time.Time // when the port last received anything
	strange time.Time // when it last received a frame from a host that was not in, and which
	who     mac
	ownTold time.Time // when the log last heard of a host with an address of the switch
	watch   string    // what Wire was last told
}

type entry struct {
	mac  mac
	vlan int
}

// The states of a conversation.
const (
	idle     = iota
	identity // asked who it is
	asking   // waiting for the RADIUS server
	waiting  // waiting for the host's next EAP response
)

type host struct {
	mac      mac
	state    int
	turn     int    // counts conversations and requests, so that a late RADIUS answer finds nobody
	id       byte   // of the EAP request the host has to answer
	last     []byte // that request
	sent     int
	next     time.Time // when it is sent again, or given up
	user     string    // the outer identity, or the address for MAC authentication
	name     string    // who the server let in, for the controller; "": not known
	radius   []byte    // State
	server   int
	rounds   int
	eap      bool // it spoke 802.1X: its address alone does not let it in any more
	must     bool // this conversation decides on a session that has run out
	in       bool // let in by the server
	fallback bool
	vlan     int       // that the server put it in; 0: the port's own
	until    time.Time // when the session ends, or is to be renewed; zero: never
	renew    bool
	failures int
	hold     time.Time // nothing is begun for it before
	seen     time.Time // last heard, or made
	probing  bool      // its entries are off, to see whether it is still there
}

// ParseMAC is the switch's address in the form the service takes it.
func ParseMAC(b []byte) (m mac) {
	copy(m[:], b)
	return m
}

func (s *Service) init() {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.events == nil {
		s.events = make(chan func(), 64)
	}
	if s.now == nil {
		s.now = time.Now
	}
}

// Set gives the service its config; a controlled port that was not one before is closed at once. release is the ports that
// have netifd's option although the config does not control them.
func (s *Service) Set(d openwrt.Dot1X, release []string) {
	s.init()
	s.mu.Lock()
	s.want, s.release, s.set = d, release, true
	s.mu.Unlock()
	select {
	case s.events <- func() {}: // the loop looks at it after every event
	default:
	}
}

// Authorized says whether a host is let in on a port.
func (s *Service) Authorized(netdev string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.open[netdev]
}

// Users is the user names of the hosts that are in on a port, by address. The caller must not change it.
func (s *Service) Users(netdev string) map[string]string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.users[netdev]
}

// Run works until ctx ends, and then closes the controlled ports: nobody would notice when a host leaves.
func (s *Service) Run(ctx context.Context) {
	s.init()
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	s.ctx, s.ports, s.gone, s.logged = ctx, map[string]*port{}, map[string]bool{}, map[string]string{}
	changed := make(chan struct{}, 1)
	if s.Changes != nil {
		go func() {
			if err := s.Changes(ctx.Done(), func() {
				select {
				case changed <- struct{}{}:
				default:
				}
			}); err != nil {
				s.Log.Printf("802.1X: link changes not heard, looked for every second: %v", err)
			}
		}()
	}
	tick := time.NewTicker(time.Second)
	defer tick.Stop()
	s.step(true)
	for {
		look := true // at the links and the clock
		select {
		case <-ctx.Done():
			s.close()
			return
		case f := <-s.events:
			f()
			for range len(s.events) {
				(<-s.events)()
			}
			look = false
		case <-changed:
			s.ownAt = time.Time{}
		case <-tick.C:
		}
		s.step(look)
	}
}

// post hands the loop something to do. It waits for room, which holds up the port or answer it came from and no other work.
func (s *Service) post(f func()) {
	select {
	case s.events <- f:
	case <-s.ctx.Done():
	}
}

func (s *Service) once(kind, format string, a ...any) {
	msg := ""
	if format != "" {
		msg = fmt.Sprintf(format, a...)
	}
	if s.logged[kind] == msg {
		return
	}
	s.logged[kind] = msg
	if msg != "" {
		s.Log.Printf("802.1X: %s", msg)
	}
}

// step takes a new config, moves every timer on if look is set, and makes the bridge what it should be.
func (s *Service) step(look bool) {
	s.mu.Lock()
	fresh := s.set
	s.set = false
	want, release := s.want, s.release
	s.mu.Unlock()
	if fresh {
		s.configure(want)
	}
	if len(s.ports) == 0 && len(release) == 0 && len(s.gone) == 0 {
		return
	}
	states, err := s.Bridge.States()
	if err != nil {
		s.once("states", "the bridge ports not read: %v", err)
		return
	}
	s.once("states", "")
	if (look || fresh) && s.now().Sub(s.ownAt) >= ownEvery {
		s.readOwn()
	}
	open, users := map[string]bool{}, map[string]map[string]string{}
	for _, dev := range slices.Sorted(maps.Keys(s.ports)) {
		p := s.ports[dev]
		if look || fresh {
			s.timers(p)
			s.check(p)
		}
		s.listen(p)
		s.apply(p, states)
		open[dev], users[dev] = p.authorized(), p.users()
	}
	s.mu.Lock()
	s.open, s.users = open, users
	s.mu.Unlock()
	s.letGo(release)
}

// strayed is the port the bridge has a host's address on instead of p, "" for none. An entry on p does not stay for sure: when its host is heard
// on a port 802.1X leaves alone, the bridge moves it there, and p takes nothing from the host any more. What is not on p is forgotten here, so
// that apply sets it again if the host is still in.
func (s *Service) strayed(p *port, m mac) (to string) {
	for e := range p.entries {
		if e.mac != m {
			continue
		}
		on, err := s.Bridge.Where(p.dev, m.String(), e.vlan)
		if err != nil || on == p.dev {
			continue
		}
		delete(p.entries, e)
		to = cmp.Or(on, to)
	}
	return to
}

// check ends the sessions of hosts that went to another port while this one kept its link.
func (s *Service) check(p *port) {
	if s.now().Sub(p.checked) < checkEvery {
		return
	}
	p.checked = s.now()
	macs := map[mac]bool{}
	for e := range p.entries {
		macs[e.mac] = true
	}
	for m := range macs {
		if to := s.strayed(p, m); to != "" && p.hosts[m] != nil {
			s.end(p, p.hosts[m], "it is on "+to+" now")
		}
	}
}

// readOwn reads the switch's own addresses, and takes out the hosts that have one of them now. A host that got the bridge's would take
// its place: what is sent to the switch would go to the host. It is done when links change, not for a frame: it lists every interface.
func (s *Service) readOwn() {
	all, err := s.Bridge.Own()
	if err != nil {
		s.once("own", "the switch's own addresses not read: %v", err)
		if s.own == nil {
			s.own = map[mac]bool{s.MAC: true}
		}
		return
	}
	s.once("own", "")
	s.own, s.ownAt = map[mac]bool{s.MAC: true}, s.now()
	for _, m := range all {
		s.own[ParseMAC(m)] = true
	}
	for _, p := range s.ports {
		for m, h := range p.hosts {
			if s.own[m] {
				s.end(p, h, "its address is one of this switch's now")
				delete(p.hosts, m)
			}
		}
	}
}

// refuseOwn logs a host with an address of the switch, seldom: it can send as many frames as it likes.
func (s *Service) refuseOwn(p *port, m mac) {
	if now := s.now(); now.Sub(p.ownTold) >= ownLog {
		p.ownTold = now
		s.Log.Printf("802.1X: %s: %s not let in: it is an address of this switch", p.dev, m)
	}
}

// letGo opens netifd's gate of ports nobody controls any more: their option stays in the network config after a Forget, and until
// the config without it is applied.
func (s *Service) letGo(release []string) {
	for dev := range s.gone {
		if !slices.Contains(release, dev) {
			delete(s.gone, dev)
		}
	}
	for _, dev := range release {
		if s.ports[dev] != nil || s.Gate == nil {
			continue
		}
		up := s.Bridge.Link(dev).Up // netifd forgets when the link goes
		if up && !s.gone[dev] {
			if err := s.Gate(dev, true); err != nil {
				s.once("gate "+dev, "%s: not opened: %v", dev, err)
				continue
			}
		}
		s.gone[dev] = up
	}
}

func (s *Service) configure(d openwrt.Dot1X) {
	reset := !slices.Equal(d.Servers, s.cfg.Servers) || d.Assigned != s.cfg.Assigned || d.Fallback != s.cfg.Fallback
	s.cfg = d
	if s.server >= len(d.Servers) {
		s.server = 0
	}
	for dev, p := range s.ports {
		n, ok := d.Ports[dev]
		if !ok {
			s.free(p)
			delete(s.ports, dev)
			continue
		}
		// The hosts were let in under the rules from before.
		if reset || n.Mode != p.Mode || !slices.Equal(n.Allow, p.Allow) || (n.Allow == nil) != (p.Allow == nil) {
			s.endAll(p, "its settings changed")
		}
		for m, h := range p.hosts { // port security elsewhere is no other host's business
			if on := d.Secured[m.String()]; on != "" && on != dev {
				s.end(p, h, "port security allows its address on "+on+" only")
			}
		}
		p.Dot1XPort = n
	}
	var added []string
	for dev, n := range d.Ports {
		if s.ports[dev] == nil {
			s.ports[dev] = &port{Dot1XPort: n, dev: dev, hosts: map[mac]*host{}, entries: map[entry]bool{}, link: s.Bridge.Link(dev),
				tokens: newBurst, tokenAt: s.now(), rxAt: s.now()}
			added = append(added, dev)
		}
	}
	if len(added) == 0 {
		return
	}
	slices.Sort(added)
	for _, dev := range added {
		// Before anything else, and even if it is locked: learned addresses go too. A port outside the bridge refuses; it passes nothing.
		_ = s.Bridge.SetLocked(dev, true)
	}
	s.Log.Printf("802.1X: controlling %d ports: %v", len(s.ports), slices.Sorted(maps.Keys(s.ports)))
	if s.Old == nil {
		return
	}
	// Whoever an earlier run let in, or port security: nobody knows any more who that was.
	old, err := s.Old()
	if err != nil {
		s.Log.Printf("802.1X: OLD ADDRESSES NOT READ, hosts let in before the restart may still pass: %v", err)
	}
	for _, e := range old {
		if e.Static && slices.Contains(added, e.Netdev) {
			if err := s.Bridge.DelStatic(e.Netdev, e.MAC, e.VLAN); err != nil {
				s.Log.Printf("802.1X: %s: OLD ADDRESS %s NOT REMOVED: %v", e.Netdev, e.MAC, err)
			}
		}
	}
}

// free gives a port back: open, in its own VLANs, without the hosts' entries.
func (s *Service) free(p *port) {
	s.Wire.Unwatch(p.dev)
	p.Mode, p.Allow = openwrt.Dot1XForceAuthorized, nil
	clear(p.hosts)
	if states, err := s.Bridge.States(); err == nil {
		s.apply(p, states)
	}
	s.once("port "+p.dev, "")
	s.Log.Printf("802.1X: %s is not controlled any more", p.dev)
}

// close leaves every controlled port shut to everybody.
func (s *Service) close() {
	for _, p := range s.ports {
		_ = s.Bridge.SetLocked(p.dev, true)
		for e := range p.entries {
			_ = s.Bridge.DelStatic(p.dev, e.mac.String(), e.vlan)
		}
		if s.Gate != nil {
			_ = s.Gate(p.dev, false)
		}
		s.Wire.Unwatch(p.dev)
	}
}

// opened says whether everybody may use the port: Credentials, once somebody has authenticated.
func (p *port) opened() bool {
	return p.Mode == openwrt.Dot1XForceAuthorized || p.Mode == openwrt.Dot1XAuto && p.Allow == nil && p.authorized()
}

func (p *port) authorized() bool {
	for _, h := range p.hosts {
		if h.in {
			return true
		}
	}
	return p.Mode == openwrt.Dot1XForceAuthorized
}

func (p *port) users() map[string]string {
	out := map[string]string{}
	for m, h := range p.hosts {
		if h.in && h.name != "" {
			out[m.String()] = h.name
		}
	}
	return out
}

// placed is the VLAN the port is in instead of its own ones, and whether anybody at all is let in. A port has one native VLAN, so
// every host on it has the same.
func (p *port) placed(fallback int) (vlan int, any bool) {
	for _, h := range p.hosts {
		if h.in {
			return h.vlan, true
		}
		if h.fallback {
			vlan, any = fallback, true
		}
	}
	return vlan, any || p.Mode == openwrt.Dot1XForceAuthorized
}

// apply makes one bridge port what its hosts allow. What closes comes before what opens.
func (s *Service) apply(p *port, states map[string]bridge.PortState) {
	st, ok := states[p.dev]
	if !ok { // netifd takes a port without a link out of the bridge
		p.since, p.gate, p.locked = time.Time{}, false, false
		clear(p.entries)
		return
	}
	failed := func(what string, err error) { s.once(what+" "+p.dev, "%s: %s: %v", p.dev, what, err) }
	do := func(what string, err error) bool {
		if err != nil {
			if s.Bridge.Link(p.dev).Up { // without one netifd has just taken the port out of the bridge
				failed(what, err)
			}
			return false
		}
		s.once(what+" "+p.dev, "")
		return true
	}
	if !p.opened() && !st.Locked {
		if !do("NOT LOCKED", s.Bridge.SetLocked(p.dev, true)) {
			if s.Gate != nil && p.gate {
				_ = s.Gate(p.dev, false)
				p.gate = false
			}
			return
		}
		if st.Locked = true; p.locked {
			// Somebody made the port anew, without its lock and addresses, or took the lock off.
			clear(p.entries)
			p.since, p.gate = s.now(), false
		}
	}
	p.locked = st.Locked
	vlan, any := p.placed(s.cfg.Fallback)
	vlans := map[int]bool{}
	switch {
	case vlan != 0:
		vlans[vlan] = true
	default:
		for _, v := range p.Tagged {
			vlans[v] = false
		}
		if p.Native != 0 {
			vlans[p.Native] = true
		}
	}
	if !any && st.Flood && !s.floods {
		if err := s.Bridge.SetFlood(p.dev, false); errors.Is(err, syscall.EOPNOTSUPP) {
			s.floods = true
			s.Log.Printf("802.1X: this switch cannot keep broadcasts from a shut port; one that waits for a password is in no VLAN " +
				"instead, one that lets hosts in by address hears its networks' broadcasts")
		} else {
			do("still sent broadcasts", err)
		}
	}
	if !any && s.floods && !s.hears(p) {
		clear(vlans) // EAPOL needs none
	}
	want := map[entry]bool{}
	for _, h := range p.hosts {
		if !h.in && !h.fallback || h.probing {
			continue
		}
		for v := range vlans {
			want[entry{h.mac, v}] = true
		}
	}
	if p.Mode == openwrt.Dot1XAuto && p.Allow != nil && p.authorized() {
		for _, text := range p.Allow {
			m := parseMAC(text)
			if s.own[m] {
				s.refuseOwn(p, m)
				continue
			}
			for v := range vlans {
				want[entry{m, v}] = true
			}
		}
	}
	if p.opened() {
		clear(want) // an unlocked port learns, and a static entry would tie a host to it
	}
	for e := range p.entries {
		if !want[e] && do("address not removed", s.Bridge.DelStatic(p.dev, e.mac.String(), e.vlan)) {
			delete(p.entries, e)
		}
	}
	// Netifd looks at a port's VLANs a second after its link came up and makes it anew if they are not what it set.
	if p.since.IsZero() {
		p.since = s.now()
	}
	if !p.gate && s.Gate != nil && p.Mode != openwrt.Dot1XForceUnauthorized {
		if p.Mode != openwrt.Dot1XForceAuthorized && s.now().Sub(p.since) < gateDelay {
			return
		}
		if p.gate = do("netifd not told", s.Gate(p.dev, true)); p.Mode != openwrt.Dot1XForceAuthorized {
			return // its VLANs are there on the next look
		}
	}
	if p.Mode == openwrt.Dot1XForceUnauthorized {
		if s.Gate != nil && p.gate && do("netifd not told", s.Gate(p.dev, false)) {
			p.gate = false
		}
		return
	}
	ready := true
	for v := range st.VLANs {
		if _, ok := vlans[v]; !ok {
			ready = do("VLAN not removed", s.Bridge.DelVLAN(p.dev, v)) && ready
		}
	}
	for v, native := range vlans {
		if have, ok := st.VLANs[v]; !ok || have != native {
			ready = do("VLAN not set", s.Bridge.AddVLAN(p.dev, bridge.VLAN{ID: v, Native: native})) && ready
		}
	}
	if !ready {
		return
	}
	for e := range want {
		if !p.entries[e] && do("address not let in", s.Bridge.AddStatic(p.dev, e.mac.String(), e.vlan)) {
			p.entries[e] = true
		}
	}
	if any && !st.Flood && !s.floods {
		do("sent no broadcasts", s.Bridge.SetFlood(p.dev, true))
	}
	if p.opened() && st.Locked {
		p.locked = !do("still locked", s.Bridge.SetLocked(p.dev, false))
	}
}

func parseMAC(text string) (m mac) {
	_, _ = fmt.Sscanf(text, "%02x:%02x:%02x:%02x:%02x:%02x", &m[0], &m[1], &m[2], &m[3], &m[4], &m[5])
	return m
}

// timers is what time does to a port: a link that went, sessions that run out, requests nobody answered.
func (s *Service) timers(p *port) {
	now := s.now()
	link := s.Bridge.Link(p.dev)
	if !link.Up || link.Downs != p.link.Downs {
		s.endAll(p, "the link went down")
		p.hello, p.gate = time.Time{}, false // netifd has shut its gate too
	}
	if link.Rx != p.link.Rx {
		p.rxAt = now
	}
	p.link = link
	s.listen(p)
	if !link.Up || p.Mode == openwrt.Dot1XForceUnauthorized {
		return
	}
	for _, h := range p.hosts {
		if h.in || h.fallback {
			s.idleTimer(p, h, now)
		}
		if !h.until.IsZero() && now.After(h.until) {
			switch {
			case h.in && !h.renew:
				s.end(p, h, "its session ran out")
			case h.eap && h.in:
				h.until, h.must = time.Time{}, true
				s.askIdentity(p, h)
			case p.busy() < maxAsking:
				h.until, h.must = time.Time{}, h.in
				if h.fallback {
					h.until = now.Add(fallbackTry)
				}
				s.askMAC(p, h)
			}
		}
		if (h.state == identity || h.state == waiting) && now.After(h.next) {
			if h.sent < tries {
				s.request(p, h)
			} else {
				s.failed(p, h, "it stopped answering", false)
			}
		}
		if h.state == idle && !h.in && !h.fallback && now.After(h.hold) && now.Sub(h.seen) > helloEvery {
			delete(p.hosts, h.mac)
		}
	}
	// A host that was let in before the agent restarted does not begin by itself.
	if !p.authorized() && now.Sub(p.hello) >= helloEvery {
		p.hello, p.helloID = now, randomID()
		s.send(p, paeGroup, identityRequest(p.helloID))
	}
}

// idleTimer ends the session of a host that has been silent for the port's idle timeout. Who sent a frame is not known, as the chip forwards it
// alone. With one host on the port, and nothing heard from another, the port's counter says it; otherwise the host's entries come off half way, so its next frame,
// which is lost, comes to the agent.
func (s *Service) idleTimer(p *port, h *host, now time.Time) {
	if p.Idle == 0 {
		return
	}
	alone := len(p.hosts) == 1 && (p.who == h.mac || now.Sub(p.strange) >= p.Idle)
	if alone && p.rxAt.After(h.seen) {
		h.seen, h.probing = p.rxAt, false
	}
	switch silent := now.Sub(h.seen); {
	case silent >= p.Idle:
		s.end(p, h, "it was silent for "+p.Idle.String())
	case silent >= p.Idle/2 && !alone:
		h.probing = true
	}
}

// hears says whether hosts that do not speak 802.1X matter on the port: their first frame has to reach the agent.
func (s *Service) hears(p *port) bool {
	return !p.opened() && (p.Mode == openwrt.Dot1XMACBased || s.cfg.Fallback != 0)
}

// listen tells Wire what to hear on the port.
func (s *Service) listen(p *port) {
	if p.Mode == openwrt.Dot1XForceUnauthorized || !p.link.Up {
		if p.watch != "" {
			s.Wire.Unwatch(p.dev)
			p.watch = ""
		}
		return
	}
	var known []mac
	for m, h := range p.hosts {
		if (h.in || h.fallback) && !h.probing {
			known = append(known, m)
		}
	}
	slices.SortFunc(known, func(a, b mac) int { return cmp.Compare(a.String(), b.String()) })
	all := s.hears(p)
	text := fmt.Sprint(all, known)
	if text == p.watch {
		return
	}
	if err := s.Wire.Watch(p.dev, known, all, func(f []byte, eap bool) {
		s.post(func() {
			if s.ports[p.dev] != p { // the port was given back since
				return
			}
			if eap {
				s.eapol(p, f)
			} else {
				s.heard(p, f)
			}
		})
	}); err != nil {
		s.once("listen "+p.dev, "%s: NOT LISTENING, nobody can authenticate: %v", p.dev, err)
		return
	}
	s.once("listen "+p.dev, "")
	p.watch = text
}

func (s *Service) send(p *port, to mac, eap []byte) {
	if err := s.Wire.Send(p.dev, frame(to, s.MAC, eap)); err != nil && s.Bridge.Link(p.dev).Up {
		s.once("send "+p.dev, "%s: not sent: %v", p.dev, err)
		return
	}
	s.once("send "+p.dev, "")
}

func randomID() byte {
	var b [1]byte
	_, _ = rand.Read(b[:])
	return b[0]
}

// find is the host with an address, made if there is room for it and the address is not the switch's. No host is made anywhere else.
func (s *Service) find(p *port, m mac) *host {
	if h := p.hosts[m]; h != nil {
		return h
	}
	if p.Allow != nil && !slices.Contains(p.Allow, m.String()) {
		return nil // port security has a list, and it is not on it
	}
	// An entry somebody made by hand is on no interface. An error says that the port is not in the bridge yet; AddStatic looks again.
	if own, _ := s.Bridge.Permanent(p.dev, m.String(), s.cfg.VLANs); own {
		s.refuseOwn(p, m)
		return nil
	}
	if len(p.hosts) >= maxHosts {
		var oldest *host
		for _, h := range p.hosts {
			if !h.in && !h.fallback && h.state == idle && (oldest == nil || h.seen.Before(oldest.seen)) {
				oldest = h
			}
		}
		if oldest == nil {
			return nil
		}
		delete(p.hosts, oldest.mac)
	}
	h := &host{mac: m, seen: s.now()}
	p.hosts[m] = h
	return h
}

// begin says whether a new authentication may start on the port now.
func (s *Service) begin(p *port) bool {
	now := s.now()
	p.tokens = min(newBurst, p.tokens+now.Sub(p.tokenAt).Seconds())
	p.tokenAt = now
	if p.tokens < 1 {
		return false
	}
	p.tokens--
	return true
}

// heard is a frame, not EAPOL, from an address that is not let in.
func (s *Service) heard(p *port, f []byte) {
	if len(f) < 14 || p.opened() || p.Mode == openwrt.Dot1XForceUnauthorized {
		return
	}
	m := mac(f[6:12])
	if !m.station() {
		return
	}
	if s.own[m] {
		s.refuseOwn(p, m)
		return
	}
	now := s.now()
	h := p.hosts[m]
	if h != nil && (h.in || h.fallback) {
		h.seen, h.probing = now, false
		return
	}
	p.strange, p.who = now, m
	if h != nil && (h.state != idle || now.Before(h.hold)) || p.busy() >= maxAsking || !s.begin(p) {
		return
	}
	if h = s.find(p, m); h == nil {
		return
	}
	h.seen = now
	if p.Mode == openwrt.Dot1XMACBased && !h.eap {
		s.askMAC(p, h)
	} else {
		s.askIdentity(p, h)
	}
}

func (p *port) busy() int {
	n := 0
	for _, h := range p.hosts {
		if h.state == asking {
			n++
		}
	}
	return n
}

// eapol is one EAPOL frame from a host.
func (s *Service) eapol(p *port, f []byte) {
	if p.Mode == openwrt.Dot1XForceUnauthorized {
		return
	}
	m, e, ok := parseEAPOL(f, s.MAC)
	if !ok {
		return
	}
	if s.own[m] {
		s.refuseOwn(p, m)
		return
	}
	now := s.now()
	h := p.hosts[m]
	if e.Type == eapolLogoff {
		if h != nil && h.eap && h.in {
			s.end(p, h, "it logged off")
		}
		return
	}
	hello := e.Type == eapolEAP && (h == nil || h.state == idle) && e.EAP[4] == eapIdentity && e.EAP[1] == p.helloID && !p.hello.IsZero()
	if e.Type == eapolStart || hello {
		if h != nil && (h.state == asking || h.state == waiting || h.state == identity && h.sent < 2 ||
			h.eap && now.Before(h.hold)) || !s.begin(p) { // refused by its address, it may still have a password
			return
		}
		if h = s.find(p, m); h == nil {
			return
		}
		h.seen = now
		if !hello {
			s.askIdentity(p, h)
			return
		}
		s.fresh(h)
		h.state, h.id, h.last, h.sent, h.next = identity, p.helloID, identityRequest(p.helloID), 1, now.Add(requestWait)
	}
	if h == nil || (h.state != identity && h.state != waiting) || e.EAP[1] != h.id {
		return
	}
	h.seen = now
	if h.state == identity {
		if e.EAP[4] != eapIdentity {
			return
		}
		// 253 bytes is all User-Name holds.
		if h.user = string(e.EAP[5:]); h.user == "" || len(h.user) > 253 {
			s.failed(p, h, "it has no usable user name", false)
			return
		}
		h.eap = true
	}
	if h.rounds++; h.rounds > maxRounds {
		s.failed(p, h, "its authentication does not end", false)
		return
	}
	s.ask(p, h, request{User: h.user, EAP: e.EAP, State: h.radius}, h.rounds > 1)
}

// fresh starts a conversation from nothing. Whether the host is in stays as it is.
func (s *Service) fresh(h *host) {
	h.turn++
	h.state, h.sent, h.rounds, h.user, h.radius, h.server = idle, 0, 0, "", nil, s.server
}

func (s *Service) askIdentity(p *port, h *host) {
	s.fresh(h)
	h.state, h.id = identity, randomID()
	h.last = identityRequest(h.id)
	s.request(p, h)
}

// request sends the host the EAP request it has to answer, again if need be.
func (s *Service) request(p *port, h *host) {
	h.sent++
	wait := eapWait
	if h.state == identity {
		wait = requestWait
	}
	h.next = s.now().Add(wait)
	s.send(p, h.mac, h.last)
}

func (s *Service) askMAC(p *port, h *host) {
	s.fresh(h)
	s.ask(p, h, request{User: h.mac.plain(), Password: h.mac.plain(), CallCheck: true}, false)
}

// ask gives the RADIUS server a request, and the loop its answer.
func (s *Service) ask(p *port, h *host, r request, same bool) {
	if p.busy() >= maxAsking {
		if h.state == idle { // MAC authentication: the next frame asks again
			return
		}
		h.rounds--
		return // the host sends its answer again
	}
	h.state = asking
	h.turn++
	turn := h.turn
	r.Host, r.OwnMAC, r.NASIdentity, r.PortIndex, r.PortName = h.mac, s.MAC, s.Name, p.Index, p.dev
	c := client{Servers: s.cfg.Servers, Wait: cmp.Or(s.Wait, 2*time.Second), Tries: 3}
	first, ctx := h.server, s.ctx
	go func() {
		a, server, err := c.ask(ctx, r, first, same)
		s.post(func() {
			if s.ports[p.dev] != p || p.hosts[h.mac] != h || h.turn != turn {
				return // the host, or the port, is gone since
			}
			s.answered(p, h, r, a, server, err)
		})
	}()
}

func (s *Service) answered(p *port, h *host, r request, a answer, server int, err error) {
	if err != nil {
		s.once("radius", "%v", err)
		h.state = idle
		s.failed(p, h, "no RADIUS server answered", false)
		return
	}
	s.once("radius", "")
	s.server, h.server = server, server
	h.state = idle
	eap := whole(a.EAP)
	switch a.Code {
	case accessChallenge:
		if r.EAP == nil || len(eap) < 5 || len(eap) > eapMax || eap[0] != eapRequest {
			s.failed(p, h, "the server's challenge is not an EAP request", false)
			return
		}
		h.state, h.id, h.last, h.sent, h.radius = waiting, eap[1], eap, 0, a.State
		s.request(p, h)
	case accessAccept:
		if r.EAP != nil && len(a.EAP) > 0 && (eap == nil || eap[0] != eapSuccess) {
			s.failed(p, h, "the server accepts it with something else than EAP Success", true)
			return
		}
		if why := s.admit(p, h, a); why != "" {
			s.failed(p, h, why, true)
			return
		}
		if r.EAP != nil {
			if eap == nil {
				eap = result(eapSuccess, r.EAP[1])
			}
			s.send(p, h.mac, eap)
		}
	default:
		s.failed(p, h, "the server refused it", true)
	}
}

// admit lets a host in, or says why it cannot.
func (s *Service) admit(p *port, h *host, a answer) string {
	vlan := 0
	if s.cfg.Assigned {
		if vlan = a.VLAN; a.BadVLAN || vlan != 0 && !slices.Contains(s.cfg.VLANs, vlan) {
			return "the server puts it in a VLAN this switch does not have"
		}
	}
	in := 0
	for _, o := range p.hosts {
		if o == h || !o.in {
			continue
		}
		if in++; o.vlan != vlan {
			return fmt.Sprintf("the server puts it in another VLAN than %s, and a port has one", o.mac)
		}
	}
	if in >= maxIn {
		return fmt.Sprintf("%d hosts are in already", maxIn)
	}
	if dev := s.cfg.Secured[h.mac.String()]; dev != "" && dev != p.dev {
		return "port security allows its address on " + dev + " only"
	}
	for _, q := range s.ports {
		if o := q.hosts[h.mac]; q != p && o != nil && (o.in || o.fallback) {
			if o.fallback {
				s.end(q, o, "it was let in on "+p.dev)
				continue
			}
			if !h.eap { // an address is no proof, and somebody is using it
				return "its address is in use on " + q.dev
			}
			s.end(q, o, "it authenticated on "+p.dev)
		}
	}
	for _, o := range p.hosts {
		if o.fallback && o != h && vlan != s.cfg.Fallback {
			s.end(p, o, "another host on the port was let in")
		}
	}
	h.name = s.nameOf(p, h, a)
	now := s.now()
	was := h.in
	if was {
		s.strayed(p, h.mac) // it may be back from another port
	}
	h.in, h.fallback, h.must, h.probing, h.vlan = true, false, false, false, vlan
	h.failures, h.hold, h.seen, h.until, h.renew = 0, time.Time{}, now, time.Time{}, a.Reauthenticate
	if a.SessionTimeout > 0 {
		h.until = now.Add(max(a.SessionTimeout, minSession))
	}
	if !was {
		where := ""
		if vlan != 0 {
			where = fmt.Sprintf(" in VLAN %d", vlan)
		}
		how := "by its address"
		if h.eap {
			how = "with 802.1X"
		}
		s.Log.Printf("802.1X: %s: %s let in %s%s", p.dev, h.mac, how, where)
	}
	return ""
}

// nameOf is the user name to report for a host the server lets in: the one in its answer, as the host's own may be an anonymous outer
// identity, else the host's. FreeRADIUS answers with the host's own name and adds the other as a second User-Name, so the one that is not the
// host's counts. An address is no user name. The log never has a name.
func (s *Service) nameOf(p *port, h *host, a answer) string {
	name, others := h.user, 0
	for _, n := range a.Users {
		if n != h.user && n != name {
			name = n
			others++
		}
	}
	name = userName(name)
	if others > 1 || others == 1 && name == "" {
		s.once("name "+p.dev, "%s: the server's user name for %s cannot be used; none reported", p.dev, h.mac)
		return ""
	}
	s.once("name "+p.dev, "")
	if !h.eap && strings.EqualFold(strings.NewReplacer(":", "", "-", "", ".", "").Replace(name), h.mac.plain()) {
		return ""
	}
	return name
}

// failed ends a conversation without an Access-Accept. final says that the server, or the switch, refuses the host; otherwise a
// session that has not run out goes on, so a forged EAPOL-Start or a server that is down does not end it.
func (s *Service) failed(p *port, h *host, why string, final bool) {
	silent := h.state == identity && !h.eap // nobody there speaks 802.1X
	s.fresh(h)
	if h.in && !final && !h.must {
		return
	}
	if h.eap {
		s.send(p, h.mac, result(eapFailure, h.id))
	}
	h.failures++
	now := s.now()
	h.hold, h.seen = now.Add(min(10*time.Second<<min(h.failures-1, 3), time.Minute)), now
	if h.in {
		s.end(p, h, why)
	} else if !h.fallback && !silent && now.Sub(p.told) > 10*time.Second { // or one host could fill the log
		p.told = now
		s.Log.Printf("802.1X: %s: %s not let in: %s", p.dev, h.mac, why)
	}
	if !h.fallback {
		s.fallback(p, h, final || silent, now)
	}
}

// fallback puts a host that the server refused, or that does not speak 802.1X, in the fallback VLAN. Not while the port is
// somebody's in another VLAN, and not because no server answered.
func (s *Service) fallback(p *port, h *host, wanted bool, now time.Time) {
	if s.cfg.Fallback == 0 || !wanted || p.hosts[h.mac] != h {
		return
	}
	n := 0
	for _, o := range p.hosts {
		if o.in && o.vlan != s.cfg.Fallback {
			return
		}
		if o.in || o.fallback {
			n++
		}
	}
	for _, q := range s.ports {
		if o := q.hosts[h.mac]; q != p && o != nil && (o.in || o.fallback) {
			return
		}
	}
	if dev := s.cfg.Secured[h.mac.String()]; dev != "" && dev != p.dev {
		return
	}
	if n >= maxIn {
		return
	}
	h.fallback, h.probing, h.seen = true, false, now
	h.until, h.renew = time.Time{}, false
	if p.Mode == openwrt.Dot1XMACBased && !h.eap {
		h.until = now.Add(fallbackTry)
	}
	s.Log.Printf("802.1X: %s: %s put in the fallback VLAN %d", p.dev, h.mac, s.cfg.Fallback)
}

// end takes a host out. The next step takes its entries off the port.
func (s *Service) end(p *port, h *host, why string) {
	if h.in || h.fallback {
		s.Log.Printf("802.1X: %s: %s is out: %s", p.dev, h.mac, why)
	}
	s.fresh(h)
	h.in, h.fallback, h.must, h.probing, h.vlan, h.until, h.renew, h.eap, h.name = false, false, false, false, 0, time.Time{}, false, false, ""
}

func (s *Service) endAll(p *port, why string) {
	for _, h := range p.hosts {
		s.end(p, h, why)
	}
	clear(p.hosts)
}

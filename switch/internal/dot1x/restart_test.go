package dot1x

import (
	"maps"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// inVLAN30 is config with a server that puts every host in VLAN 30: user "good", and the addresses given.
func (l *lab) inVLAN30(known ...mac) openwrt.Dot1X {
	d := l.config(openwrt.Dot1XMACBased, 5*time.Minute)
	d.Servers = []openwrt.Dot1XServer{server(l.t, func(req []byte) [][]byte {
		user := field(req, attrUserName)
		if user != "good" && !slices.ContainsFunc(known, func(m mac) bool { return user == m.plain() }) {
			return [][]byte{reply(req, accessReject, secret)}
		}
		return [][]byte{reply(req, accessAccept, secret, attribute{attrTunnelType, u32(0, 13)}, attribute{attrTunnelMedium, u32(0, 6)},
			attribute{attrTunnelGroup, []byte("30")})}
	})}
	return d
}

// outs is how many sessions have ended.
func (l *lab) outs() int { return strings.Count(l.text(), " is out: ") }

// gap is the longest time a host had no connection while f ran and for d after it, -1 if it had none at the end.
func (l *lab) gap(end string, m mac, d time.Duration, f func()) (longest time.Duration) {
	var done atomic.Bool
	go func() { f(); time.Sleep(d); done.Store(true) }()
	last, ok := time.Now(), true
	for !done.Load() {
		if ok = l.works(end, m); ok {
			longest, last = max(longest, time.Since(last)), time.Now()
		}
	}
	if !ok {
		return -1
	}
	return longest
}

func TestOtherSettingsLeaveAHostAloneOnABridge(t *testing.T) {
	l := newLab(t)
	if l == nil {
		return
	}
	d := l.inVLAN30(b)
	l.start(d)
	defer l.stop()
	l.login("host1", a, "good")
	l.supplicant("host1", a, "good")
	l.send("host1", broadcast(b))
	if after(3*time.Second, func() bool { return l.works("host1", a) && l.works("host1", b) }) < 0 || l.vlanOf("host1") != 30 {
		t.Fatalf("not in VLAN 30 to begin with: %d", l.vlanOf("host1"))
	}
	set := func(f func(d *openwrt.Dot1X)) func() {
		return func() {
			d.Ports, d.Secured = maps.Clone(d.Ports), maps.Clone(d.Secured)
			f(&d)
			l.Set(d, nil)
		}
	}
	port := func(dev string, f func(p *openwrt.Dot1XPort)) func() {
		return set(func(d *openwrt.Dot1X) { p := d.Ports[dev]; f(&p); d.Ports[dev] = p })
	}
	for _, c := range []struct {
		what string
		f    func()
	}{
		{"nothing", func() {}},
		{"the same settings again", set(func(*openwrt.Dot1X) {})},
		{"another port's mode", port("lan2", func(p *openwrt.Dot1XPort) { p.Mode = openwrt.Dot1XMultiHost })},
		{"another port's VLANs", port("lan2", func(p *openwrt.Dot1XPort) { p.Native, p.Tagged = 20, []int{1} })},
		{"another port given up", set(func(d *openwrt.Dot1X) { delete(d.Ports, "lan2") })},
		{"a VLAN more on the switch", set(func(d *openwrt.Dot1X) { d.VLANs = append(slices.Clone(d.VLANs), 40) })},
		{"its port's own VLANs", port("lan1", func(p *openwrt.Dot1XPort) { p.Native, p.Tagged = 20, nil })},
		{"its port's idle timeout", port("lan1", func(p *openwrt.Dot1XPort) { p.Idle = 10 * time.Minute })},
		{"another port controlled", set(func(d *openwrt.Dot1X) {
			d.Ports["lan3"] = openwrt.Dot1XPort{Index: 3, Mode: openwrt.Dot1XMultiHost, Native: 1}
		})},
		{"port security on another port", set(func(d *openwrt.Dot1X) { d.Secured["02:00:00:00:00:99"] = "lan3" })},
	} {
		for _, m := range []mac{a, b} {
			before := l.outs()
			g := l.gap("host1", m, 600*time.Millisecond, c.f)
			t.Logf("%s, %s: longest gap %v", c.what, m, g)
			if n := l.outs() - before; g < 0 || g > time.Second || n > 0 {
				t.Errorf("%s: %s without a connection for %v, %d sessions ended", c.what, m, g, n)
			}
			c.f = func() {} // it is done
		}
	}
	set(func(d *openwrt.Dot1X) { d.Secured[b.String()] = "lan3" })()
	time.Sleep(300 * time.Millisecond)
	if l.works("host1", b) || !l.works("host1", a) {
		t.Error("an address that port security now allows on another port only is still in, or the other host is not")
	}
	set(func(d *openwrt.Dot1X) { delete(d.Secured, b.String()) })()
	if after(15*time.Second, func() bool { return l.works("host1", b) }) < 0 {
		t.Error("the address is not let in again")
	}
	// What netifd does to a port when the network is loaded again.
	for _, c := range []struct {
		what string
		cmds []string
		most time.Duration
	}{
		{"the port's own VLANs set again", []string{"bridge vlan add dev lan1 vid 1 pvid untagged", "bridge vlan add dev lan1 vid 20"}, 1500 * time.Millisecond},
		{"and the server's taken off", []string{"bridge vlan del dev lan1 vid 30", "bridge vlan add dev lan1 vid 1 pvid untagged"}, 1500 * time.Millisecond},
		{"the port made anew", []string{"ip link set lan1 nomaster", "ip link set lan1 master switch"}, 3 * time.Second},
	} {
		g := l.gap("host1", b, 2500*time.Millisecond, func() {
			for _, x := range c.cmds {
				l.run(x)
			}
		})
		t.Logf("%s: %v", c.what, g)
		if g < 0 || g > c.most || l.vlanOf("host1") != 30 {
			t.Errorf("%s: without a connection for %v, then in VLAN %d", c.what, g, l.vlanOf("host1"))
		}
	}
}

func TestAHostInTheServersVLANAfterARestartOnABridge(t *testing.T) {
	l := newLab(t)
	if l == nil {
		return
	}
	d := l.inVLAN30(b)
	for _, end := range []string{"host1", "host2"} { // one with a password, one known by its address
		m := map[string]mac{"host1": a, "host2": b}[end]
		in := func() bool {
			if m == a && !l.Authorized("lan1") {
				l.login(end, a, "good")
			}
			return l.works(end, m) && l.vlanOf(end) == 30
		}
		l.start(d)
		if after(3*time.Second, in) < 0 {
			t.Fatalf("%s: no connection to begin with", m)
		}
		for _, how := range []string{"stopped", "killed", "the switch restarted"} {
			switch how {
			case "killed":
				l.kill()
				l.start(d)
			case "the switch restarted":
				l.stop()
				for _, c := range []string{"ip link set lan1 nomaster", "ip link set lan2 nomaster", "ip link set lan1 master switch", "ip link set lan2 master switch"} {
					l.run(c)
				}
				l.start(d)
			default:
				l.stop()
				l.start(d)
			}
			took := after(10*time.Second, in)
			t.Logf("%s, %s: back in VLAN 30 after %v", m, how, took)
			if took < 0 {
				t.Errorf("%s: no connection after the agent was %s; its port is in VLAN %d", m, how, l.vlanOf(end))
			}
		}
		l.stop()
	}
}

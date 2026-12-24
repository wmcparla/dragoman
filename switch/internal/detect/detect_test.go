package detect

import (
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"syscall"
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// Link modes as switches report them, words of ETHTOOL_LINK_MODE_* bits.
var (
	modes1G    = []uint32{1<<0 | 1<<1 | 1<<2 | 1<<3 | 1<<5 | 1<<6 | 1<<7, 0}       // an internal or RTL8218 PHY
	modes2G5   = []uint32{1<<0 | 1<<1 | 1<<2 | 1<<3 | 1<<5 | 1<<6 | 1<<7, 1 << 15} // an RTL8224 PHY, read from one
	modesCage  = []uint32{1<<5 | 1<<6 | 1<<9 | 1<<17, 1 << 9}                      // an empty SFP+ cage, read from one
	modesDAC   = []uint32{1<<6 | 1<<15, 1<<9 | 1<<10}                              // an SFP+ cage with a DAC, read from one
	modesCombo = []uint32{1<<0 | 1<<1 | 1<<2 | 1<<3 | 1<<5 | 1<<6 | 1<<7 | 1<<10, 1 << 9}
	modesFibre = []uint32{1<<6 | 1<<10, 1 << 9}
)

// fakePort is one port of a fake switch.
type fakePort struct {
	name  string
	props map[string]string // device-tree properties; nil: no device tree
	modes []uint32          // nil: ethtool fails
	mtu   int
	up    bool
}

func copper(n int, modes []uint32, mtu int) fakePort {
	return fakePort{name: fmt.Sprintf("lan%d", n), props: map[string]string{"phy-handle": "\x00\x00\x00\x01",
		"phy-mode": "internal\x00"}, modes: modes, mtu: mtu}
}

func cage(n int, modes []uint32, mtu int) fakePort {
	return fakePort{name: fmt.Sprintf("lan%d", n), props: map[string]string{"sfp": "\x00\x00\x00\x02",
		"phy-mode": "1000base-x\x00"}, modes: modes, mtu: mtu}
}

// board is a run of copper ports and cages.
func board(coppers int, modes []uint32, cages int, mtu int) (out []fakePort) {
	for n := range coppers {
		out = append(out, copper(n+1, modes, mtu))
	}
	for n := range cages {
		out = append(out, cage(coppers+n+1, modesCage, mtu))
	}
	return out
}

func write(t *testing.T, root, name, text string) {
	t.Helper()
	p := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
}

const (
	snapshot = "DISTRIB_RELEASE='SNAPSHOT'\nDISTRIB_REVISION='r0-7f6df9c'\n"
	recent   = "#0 SMP Wed Dec 23 17:40:34 2026"
)

// fakeSwitch is a /sys tree with a DSA switch of the given chip ("" for ports with no switch driver), and eth0, the
// bridge and its VLAN device beside the ports.
func fakeSwitch(t *testing.T, chip string, ports []fakePort) telemetry.Reader {
	t.Helper()
	root := t.TempDir()
	links := []fakePort{{name: "eth0", mtu: 12262}, {name: "switch", mtu: 65535}, {name: "switch.1", mtu: 65535}}
	for _, l := range links {
		write(t, root, "sys/class/net/"+l.name+"/uevent", "INTERFACE="+l.name+"\n")
	}
	modes := map[string][]uint32{}
	var rib []byte
	for i, p := range append(links, ports...) {
		rib = append(rib, linkMsg(int32(i+1), p.name, p.mtu)...)
	}
	for _, p := range ports {
		dir := "sys/class/net/" + p.name + "/"
		uevent := "INTERFACE=" + p.name + "\n"
		if chip != "" {
			uevent = "DEVTYPE=dsa\nOF_NAME=port\n" + uevent
			write(t, root, dir+"device/of_node/compatible", chip+"\x00realtek,otto-switch\x00syscon\x00")
		}
		write(t, root, dir+"uevent", uevent)
		write(t, root, dir+"carrier", map[bool]string{true: "1\n", false: "0\n"}[p.up])
		write(t, root, dir+"brport/isolated", "0\n")
		for k, v := range p.props {
			write(t, root, dir+"of_node/"+k, v)
		}
		if p.modes != nil {
			modes[p.name] = p.modes
		}
	}
	write(t, root, "etc/openwrt_release", snapshot)
	write(t, root, "proc/sys/kernel/version", recent+"\n")
	write(t, root, "proc/sys/kernel/osrelease", "6.18.68\n")
	return telemetry.Reader{Root: root, Bridge: "switch", LinkDump: func() ([]byte, error) { return rib, nil },
		LinkSettings: func(dev string) ([]uint32, error) {
			if m, ok := modes[dev]; ok {
				return m, nil
			}
			return nil, syscall.EOPNOTSUPP
		}}
}

// linkMsg is one RTM_NEWLINK message with a name and a largest MTU.
func linkMsg(ifindex int32, name string, mtu int) []byte {
	attr := func(kind uint16, v []byte) []byte {
		b := make([]byte, 4, 4+len(v)+3)
		binary.NativeEndian.PutUint16(b[0:], uint16(4+len(v)))
		binary.NativeEndian.PutUint16(b[2:], kind)
		b = append(b, v...)
		for len(b)%4 != 0 {
			b = append(b, 0)
		}
		return b
	}
	m := make([]byte, 16+16)
	binary.NativeEndian.PutUint16(m[4:], syscall.RTM_NEWLINK)
	binary.NativeEndian.PutUint32(m[20:], uint32(ifindex))
	m = append(m, attr(3, append([]byte(name), 0))...)
	limit := make([]byte, 4)
	binary.NativeEndian.PutUint32(limit, uint32(mtu))
	m = append(m, attr(51, limit)...)
	binary.NativeEndian.PutUint32(m[0:], uint32(len(m)))
	return m
}

func want(coppers, speed, cages, cageSpeed, mtu int) openwrt.Layout {
	l := openwrt.Layout{MaxMTU: mtu}
	for n := range coppers + cages {
		p := openwrt.PortInfo{Netdev: fmt.Sprintf("lan%d", n+1), Kind: openwrt.Copper, Speed: speed}
		if n >= coppers {
			p.Kind, p.Speed = openwrt.SFP, cageSpeed
		}
		l.Ports = append(l.Ports, p)
	}
	return l
}

func TestPortsOfEachSize(t *testing.T) {
	nicWithDAC := board(24, modes2G5, 2, 12258)
	nicWithDAC[25].modes = modesDAC
	for name, c := range map[string]struct {
		chip  string
		ports []fakePort
		want  openwrt.Layout
	}{
		"8 x 1G":                      {"realtek,rtl8380-switch", board(8, modes1G, 0, 9970), want(8, 1000, 0, 0, 9970)},
		"8 x 1G, 2 SFP":               {"realtek,rtl8380-switch", board(8, modes1G, 2, 9970), want(8, 1000, 2, 1000, 9970)},
		"24 x 1G, 4 SFP":              {"realtek,rtl8380-switch", board(24, modes1G, 4, 9970), want(24, 1000, 4, 1000, 9970)},
		"48 x 1G, 4 SFP":              {"realtek,rtl8392-switch", board(48, modes1G, 4, 12258), want(48, 1000, 4, 1000, 12258)},
		"24 x 1G, 4 SFP+":             {"realtek,rtl9301-switch", board(24, modes1G, 4, 12258), want(24, 1000, 4, 10000, 12258)},
		"24 x 2.5G, 2 SFP+, one used": {"realtek,rtl9301-switch", nicWithDAC, want(24, 2500, 2, 10000, 12258)},
	} {
		got, sw, notes, err := Ports(fakeSwitch(t, c.chip, c.ports), PortSettings{})
		if err != nil || !sw.DSA || !sw.otto() || len(notes) != 0 || !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: %+v %+v %q %v", name, got, sw, notes, err)
		}
	}
}

// Copper and cages in no order, a PHY that does fibre only, a combo port, a cage with neither PHY nor module reader, and
// a port nothing can be read of.
func TestMixedPorts(t *testing.T) {
	fibre, combo, unread := copper(4, modesFibre, 9970), copper(5, modesCombo, 9970), copper(7, nil, 1500)
	blind := fakePort{name: "lan-sfp1", props: map[string]string{"phy-mode": "1000base-x\x00"}, modes: modesFibre, mtu: 9970}
	r := fakeSwitch(t, "realtek,rtl8380-switch", []fakePort{blind, unread, cage(1, modesCage, 9970), copper(2, modes1G, 9970),
		cage(3, modesCage, 9970), fibre, combo, copper(10, modes1G, 9970)})
	l, _, notes, err := Ports(r, PortSettings{})
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, p := range l.Ports {
		got = append(got, fmt.Sprintf("%s %s %d", p.Netdev, p.Kind, p.Speed))
	}
	if w := []string{"lan1 sfp 1000", "lan2 copper 1000", "lan3 sfp 1000", "lan4 sfp 1000", "lan5 copper 1000",
		"lan7 copper 1000", "lan10 copper 1000", "lan-sfp1 sfp 1000"}; !slices.Equal(got, w) {
		t.Errorf("got %q", got)
	}
	if len(notes) != 2 || !strings.HasPrefix(notes[0], "lan5: a combo port") || !strings.HasPrefix(notes[1], "lan7: speed not known") {
		t.Errorf("notes %q", notes)
	}
	if l.MaxMTU != 1500 {
		t.Errorf("largest MTU %d, want the smallest port's", l.MaxMTU)
	}
}

func TestPortSettingsOverride(t *testing.T) {
	r := fakeSwitch(t, "realtek,rtl9301-switch", board(8, modes2G5, 2, 12258))
	l, _, _, err := Ports(r, PortSettings{Names: []string{"lan10", "lan1"},
		Ports: []openwrt.PortInfo{{Netdev: "lan10", Speed: 2500}, {Netdev: "lan1", Kind: openwrt.SFP, Speed: 1000}}})
	if err != nil || !slices.Equal(l.Ports, []openwrt.PortInfo{{Netdev: "lan10", Kind: "sfp", Speed: 2500},
		{Netdev: "lan1", Kind: "sfp", Speed: 1000}}) {
		t.Errorf("%+v %v", l, err)
	}
	for _, bad := range []PortSettings{{Names: []string{"lan1", "lan99"}}, {Ports: []openwrt.PortInfo{{Netdev: "eth0"}}}} {
		if _, _, _, err := Ports(r, bad); err == nil {
			t.Errorf("%+v accepted", bad)
		}
	}
	if _, _, _, err := Ports(fakeSwitch(t, "", nil), PortSettings{}); err == nil {
		t.Error("a machine without ports accepted")
	}
}

// driver is tc and the bridge flags of a switch: what it refuses, and what is on it now.
type driver struct {
	refuse  map[string]bool // "police-in", "police-out", "mirror", "drop", "num_of_vlans", "isolated", "tc"
	qdiscs  map[string]string
	filters map[string]string // "lan2 ingress": what tc shows
	now     []string          // rules and flags in place
	calls   int
	used    map[string]bool // devices touched
	secured map[string]bool // ports that are locked already
	ets     map[string]bool // ports whose queues are served in order
}

func (d *driver) TCShow(args ...string) (string, error) {
	if d.refuse["tc"] {
		return "", errors.New(`tc qdisc show: exec: "tc": executable file not found in $PATH: `)
	}
	if args[0] == "filter" {
		return d.filters[args[3]+" "+args[4]], nil
	}
	dev := args[3]
	if d.ets[dev] {
		return "qdisc ets 5d1: root refcnt 2 offloaded bands 8 strict 8 \n", nil
	}
	return "qdisc noqueue 0: dev " + dev + " root refcnt 2 \n" + d.qdiscs[dev], nil
}

func (d *driver) TC(args ...string) error {
	d.calls++
	dev := args[slices.Index(args, "dev")+1]
	d.used[dev] = true
	switch args[0] + " " + args[1] {
	case "qdisc add":
		if d.qdiscs[dev] != "" {
			return errors.New("Exclusivity flag on")
		}
		d.now = append(d.now, dev)
	case "qdisc replace":
		if d.ets = map[string]bool{dev: !d.refuse["ets"]}; d.refuse["ets"] {
			return nil // the kernel does it by itself
		}
	case "qdisc del":
		if args[len(args)-1] == "root" {
			delete(d.ets, dev)
			return nil
		}
		if strings.HasPrefix(d.qdiscs[dev], "qdisc clsact") {
			delete(d.qdiscs, dev)
		}
		d.now = slices.DeleteFunc(d.now, func(s string) bool { return s == dev })
	default:
		text := strings.Join(args, " ")
		if !strings.Contains(text, "skip_sw") {
			return errors.New("a test rule the CPU could take")
		}
		kind := map[bool]string{true: "police-in", false: "police-out"}[strings.Contains(text, "ingress")]
		if strings.HasSuffix(text, "drop") && !strings.Contains(text, "police") || strings.HasSuffix(text, "trap") {
			kind = "drop"
		}
		for _, k := range []string{"l2_miss", "01:00:00:00:00:00/01", "skbedit", "num_of_vlans"} {
			if strings.Contains(text, k) && !strings.Contains(text, "00:00:00:00:00:00/01") || k == "l2_miss" && strings.Contains(text, k) {
				kind = k
			}
		}
		if strings.Contains(text, "matchall") {
			kind = "mirror"
			d.used[args[len(args)-1]] = true
		}
		if d.refuse[kind] || d.refuse["police-in"] && strings.Contains(text, "police") && strings.Contains(text, "ingress") {
			return errors.New("exit status 2: RTNETLINK answers: Operation not supported\nWe have an error talking to the kernel")
		}
	}
	return nil
}

func (d *driver) SetIsolated(dev string, on bool) error {
	d.calls++
	d.used[dev] = true
	if d.refuse["isolated"] {
		return errors.New("write: operation not supported")
	}
	if on {
		d.now = append(d.now, dev+" isolated")
	} else {
		d.now = slices.DeleteFunc(d.now, func(s string) bool { return s == dev+" isolated" })
	}
	return nil
}

func (d *driver) SetLocked(dev string, on bool) error {
	d.calls++
	d.used[dev] = true
	if d.refuse["locked"] {
		return errors.New("operation not supported")
	}
	if on {
		d.now = append(d.now, dev+" locked")
	} else {
		d.now = slices.DeleteFunc(d.now, func(s string) bool { return s == dev+" locked" })
	}
	return nil
}

func (d *driver) Locked() (map[string]bool, error) { return d.secured, nil }

func (d *driver) TakesEdge() bool    { return !d.refuse["edge"] }
func (d *driver) TakesPortSTP() bool { return !d.refuse["port-stp"] }

func newDriver(refuse ...string) *driver {
	d := &driver{refuse: map[string]bool{}, qdiscs: map[string]string{}, used: map[string]bool{}}
	for _, r := range refuse {
		d.refuse[r] = true
	}
	return d
}

func request(t *testing.T, chip string, ports []fakePort, d *driver) Request {
	t.Helper()
	r := fakeSwitch(t, chip, ports)
	l, sw, _, err := Ports(r, PortSettings{})
	if err != nil {
		t.Fatal(err)
	}
	q := Request{Reader: r, Layout: l, Switch: sw, Uplink: "lan1", StateDir: t.TempDir()}
	if d != nil {
		q.Host = d
	}
	return q
}

var all = openwrt.Features{Isolation: true, StormControl: true, StormMulticast: true, StormUnicast: true, EgressLimit: true, Mirroring: true, IGMPSnooping: true, Jumbo: true, BlockedClients: true, DHCPSnooping: true, LoopProtection: true, PortSecurity: true, EdgePorts: true, ACL: true, MACACL: true, Dot1X: true, PortSTP: true}

func TestFeaturesAreWhatTheDriverTakes(t *testing.T) {
	d := newDriver()
	q := request(t, "realtek,rtl9301-switch", board(24, modes2G5, 2, 12258), d)
	if f, r := Features(q); f != all {
		t.Errorf("RTL930x: %+v %+v", f, r)
	}
	if len(d.now) != 0 || d.used["lan1"] || !d.used["lan2"] {
		t.Errorf("left behind %q, touched %v", d.now, d.used)
	}

	// OpenWrt's own driver knows no frame without a tag, so a MAC rule cannot be done on every port.
	d = newDriver("num_of_vlans")
	want := all
	want.MACACL = false
	if f, r := Features(request(t, "realtek,rtl9301-switch", board(24, modes2G5, 2, 12258), d)); f != want || len(d.now) != 0 {
		t.Errorf("without the patch: %+v %+v, left %q", f, r, d.now)
	}

	// RTL838x with the same driver: mirroring and drops, no policing.
	d = newDriver("police-in", "police-out", "num_of_vlans")
	f, res := Features(request(t, "realtek,rtl8380-switch", board(8, modes1G, 2, 9970), d))
	if f != (openwrt.Features{Isolation: true, Mirroring: true, IGMPSnooping: true, Jumbo: true, BlockedClients: true, DHCPSnooping: true, LoopProtection: true, PortSecurity: true, EdgePorts: true, ACL: true, Dot1X: true, PortSTP: true}) {
		t.Errorf("RTL838x: %+v", f)
	}
	if !strings.Contains(res[1].Why, "refused:") || strings.Contains(res[1].Why, "\n") || len(d.now) != 0 {
		t.Errorf("%+v, left %q", res[1], d.now)
	}

	// Everything refused, and a driver with a small MTU.
	d = newDriver("police-in", "police-out", "mirror", "drop", "num_of_vlans", "isolated", "locked", "edge")
	if f, _ := Features(request(t, "other,switch", board(4, modes1G, 0, 1500), d)); f != (openwrt.Features{PortSTP: true}) || len(d.now) != 0 {
		t.Errorf("another chip: %+v, left %q", f, d.now)
	}

	// No switch chip: nothing is asked. Its MTU is read all the same.
	d = newDriver()
	if f, _ := Features(request(t, "", board(4, modes1G, 0, 65535), d)); f != (openwrt.Features{Jumbo: true, EdgePorts: true, PortSTP: true}) || d.calls != 0 {
		t.Errorf("no chip: %+v after %d calls", f, d.calls)
	}

	// tc not installed.
	d = newDriver("tc")
	f, res = Features(request(t, "realtek,rtl9301-switch", board(4, modes1G, 0, 12258), d))
	if f.StormControl || f.Mirroring || f.EgressLimit || res[1].Why != "the tc command is not installed" || !f.PortSecurity || d.calls != 2 { // the lock, on and off
		t.Errorf("without tc: %+v %+v", f, res)
	}
}

func TestATestNeverTouchesAPortInUse(t *testing.T) {
	d := newDriver()
	ports := board(6, modes1G, 0, 9970)
	ports[1].up = true
	d.qdiscs["lan3"] = "qdisc clsact ffff: parent ffff:fff1 \n" // somebody's rules
	d.qdiscs["lan4"] = "qdisc tbf 1: root rate 1Mbit \n"
	q := request(t, "realtek,rtl9301-switch", ports, d)
	if f, _ := Features(q); !f.StormControl || !f.Mirroring {
		t.Errorf("%+v", f)
	}
	for _, dev := range []string{"lan1", "lan2", "lan3", "lan4"} {
		if d.used[dev] {
			t.Errorf("%s was touched", dev)
		}
	}

	// Every port in use, on a switch never tested: nothing touched, nothing taken to work.
	d = newDriver()
	for i := range ports {
		ports[i].up = true
	}
	f, res := Features(request(t, "realtek,rtl9301-switch", ports, d))
	if d.calls != 0 || f.StormControl || f.Isolation || !strings.Contains(res[1].Why, "too few ports without a link") {
		t.Errorf("%+v %+v after %d calls", f, res, d.calls)
	}
}

func TestAnAcceptedTestIsKept(t *testing.T) {
	d := newDriver("mirror")
	q := request(t, "realtek,rtl9301-switch", board(8, modes1G, 0, 9970), d)
	Features(q)
	d.calls = 0
	for _, dev := range q.Layout.Netdevs() { // every port gets a link
		write(t, q.Reader.Root, "sys/class/net/"+dev+"/carrier", "1\n")
	}
	if f, _ := Features(q); !f.StormControl || !f.EgressLimit || !f.Isolation || f.Mirroring || d.calls != 0 {
		t.Errorf("after a restart: %+v, %d calls", f, d.calls)
	}
	// A dry run uses it too, and tests nothing.
	q.Host = nil
	if f, _ := Features(q); !f.StormControl {
		t.Errorf("dry run: %+v", f)
	}
	// Another kernel is another driver.
	write(t, q.Reader.Root, "proc/sys/kernel/version", "#0 SMP Fri Jan  1 10:00:00 2027\n")
	if f, _ := Features(q); f.StormControl {
		t.Error("kept for another kernel")
	}
}

func TestSettingsDecide(t *testing.T) {
	d := newDriver()
	q := request(t, "realtek,rtl9301-switch", board(8, modes1G, 0, 1500), d)
	q.Set = map[string]bool{Isolation: false, StormControl: false, EgressLimit: false, Mirroring: false, IGMPSnooping: false, Jumbo: true,
		BlockedClients: false, DHCPSnooping: false, LoopProtection: false, PortSecurity: false, EdgePorts: false, ACL: false, MACACL: false, Dot1X: false, PortSTP: false, DHCPGuarding: false, StormMulticast: false, StormUnicast: false}
	if f, _ := Features(q); f != (openwrt.Features{Jumbo: true}) || d.calls != 0 {
		t.Errorf("%+v after %d calls", f, d.calls)
	}
}

// The driver's yes is no proof that the frames it hands over are sent on, and without that no named server is heard.
func TestDHCPGuardingIsOnlyWhenSet(t *testing.T) {
	q := request(t, "realtek,rtl9301-switch", board(8, modes1G, 0, 9216), newDriver())
	if f, _ := Features(q); f.DHCPGuarding {
		t.Error("on by itself")
	}
	q.Set = map[string]bool{DHCPGuarding: true}
	if f, _ := Features(q); !f.DHCPGuarding {
		t.Error("off though set")
	}
}

func TestIGMPSnoopingGoesByTheBuild(t *testing.T) {
	for _, c := range []struct {
		chip, release, kernel string
		want                  bool
	}{
		{"realtek,rtl9301-switch", "SNAPSHOT", recent, true},
		{"realtek,rtl9301-switch", "SNAPSHOT", "#0 SMP Tue Dec 22 18:30:49 2026", true},
		{"realtek,rtl9301-switch", "SNAPSHOT", "#0 SMP Tue Dec 22 18:30:48 2026", false},
		{"realtek,rtl8380-switch", "SNAPSHOT", "#0 Wed Dec  2 18:30:48 2026", false},
		{"realtek,rtl9301-switch", "25.12.4", recent, false}, // a release branch: built later, from older code
		{"realtek,rtl9301-switch", "27.06.0", recent, true},
		{"realtek,rtl9301-switch", "SNAPSHOT", "", false},
		{"other,switch", "SNAPSHOT", recent, false},
	} {
		q := request(t, c.chip, board(2, modes1G, 0, 1500), nil)
		write(t, q.Reader.Root, "etc/openwrt_release", "DISTRIB_RELEASE='"+c.release+"'\n")
		write(t, q.Reader.Root, "proc/sys/kernel/version", c.kernel+"\n")
		if f, r := Features(q); f.IGMPSnooping != c.want {
			t.Errorf("%+v: %+v", c, r[slices.Index(Names, IGMPSnooping)])
		}
	}
}

func TestIsolationOnAnOldKernelIsNotTested(t *testing.T) {
	d := newDriver()
	q := request(t, "realtek,rtl9301-switch", board(8, modes1G, 0, 9970), d)
	write(t, q.Reader.Root, "proc/sys/kernel/osrelease", "6.12.60\n")
	if f, _ := Features(q); f.Isolation || !f.StormControl {
		t.Errorf("%+v", f)
	}
}

// An agent with DHCP snooping on has a rule on every port: a new version of it must still find port security.
func TestPortSecurityIsFoundBesideRules(t *testing.T) {
	d := newDriver()
	q := request(t, "realtek,rtl9301-switch", board(8, modes1G, 0, 1500), d)
	for _, dev := range q.Layout.Netdevs() {
		d.qdiscs[dev] = "qdisc clsact ffff: dev " + dev + " parent ffff:fff1 \n"
	}
	if f, r := Features(q); !f.PortSecurity || d.used["lan1"] || len(d.now) != 0 {
		t.Errorf("%+v, touched %v, left %q", r, d.used, d.now)
	}
}

// The running agent's secured ports are not unlocked by a test beside it.
func TestALockedPortIsNotTestedOn(t *testing.T) {
	d := newDriver()
	q := request(t, "realtek,rtl9301-switch", board(8, modes1G, 0, 1500), d)
	d.secured = map[string]bool{}
	for _, dev := range q.Layout.Netdevs()[:7] {
		d.secured[dev] = true
	}
	last := q.Layout.Netdevs()[7]
	if r := q.testLock(q.Layout.Netdevs()[:2]); !r.On || len(d.used) != 1 || !d.used[last] {
		t.Errorf("%+v, touched %v", r, d.used)
	}
	d.secured[last] = true
	if r := q.testLock(nil); r.Tested {
		t.Errorf("%+v", r)
	}
}

// 802.1X that goes off opens every port it closes. An upgrade with no port left to test on must not do that, nor the restart
// after it; a driver that refuses the lock does.
func TestDot1XOutlivesAnUpgrade(t *testing.T) {
	d := newDriver()
	q := request(t, "realtek,rtl9301-switch", board(8, modes1G, 0, 1500), d)
	Features(q)
	upgraded := func(day string) {
		write(t, q.Reader.Root, "proc/sys/kernel/version", "#0 SMP Fri Jan  "+day+" 10:00:00 2027\n")
	}
	for _, dev := range q.Layout.Netdevs() { // as netifd leaves a controlled port without a link
		if err := os.RemoveAll(filepath.Join(q.Reader.Root, "sys/class/net", dev, "brport")); err != nil {
			t.Fatal(err)
		}
	}
	upgraded("1")
	for range 2 {
		if f, _ := Features(q); !f.Dot1X {
			t.Error("802.1X off after an upgrade")
		}
	}
	upgraded("2")
	for _, dev := range q.Layout.Netdevs() {
		write(t, q.Reader.Root, "sys/class/net/"+dev+"/brport/isolated", "0\n")
	}
	d.refuse["locked"] = true
	if f, _ := Features(q); f.Dot1X || f.PortSecurity {
		t.Errorf("the driver refuses the lock: %+v", f)
	}
}

// An agent that starts beside the rules of an older one, with DHCP snooping on every port but the uplink and no record of
// earlier tests. It happened on the first switch: every tc feature read as missing.
func TestTheAgentsOwnRulesAreNotInItsWay(t *testing.T) {
	const snoop = "filter protocol ip pref 48003 flower chain 0 \nfilter protocol ip pref 48003 flower chain 0 handle 0x1 \n" +
		"  ip_proto udp\n  src_port 67\n  skip_sw\n  in_hw in_hw_count 1\n\taction order 1: gact action drop\n"
	setup := func() (Request, *driver) {
		d := newDriver()
		d.filters = map[string]string{}
		ports := board(6, modes1G, 0, 9970)
		ports[1].up = true
		q := request(t, "realtek,rtl9301-switch", ports, d)
		for _, dev := range q.Layout.Netdevs()[1:] {
			d.qdiscs[dev] = "qdisc clsact ffff: parent ffff:fff1 \n"
			d.filters[dev+" ingress"] = snoop
		}
		return q, d
	}
	q, d := setup()
	q.OwnRules = true
	// Somebody else's filter beside ours on lan3, and a qdisc on lan4: both stay.
	d.filters["lan3 egress"] = "filter protocol all pref 10 matchall chain 0 \n"
	d.qdiscs["lan4"] += "qdisc tbf 1: root rate 1Mbit \n"
	if f, r := Features(q); !f.StormControl || !f.EgressLimit || !f.Mirroring || !f.DHCPSnooping {
		t.Errorf("%+v", r)
	}
	for _, dev := range []string{"lan1", "lan2", "lan3", "lan4"} {
		if d.qdiscs[dev] == "" && dev != "lan1" {
			t.Errorf("%s lost its rules", dev)
		}
	}
	// -probe -test-features beside a running agent takes nothing from it.
	q, d = setup()
	if f, _ := Features(q); f.StormControl || len(d.qdiscs) != 5 {
		t.Errorf("%+v, qdiscs %v", f, d.qdiscs)
	}
}

// Neither is turned on by itself, and an aggregation without the kernel's module would lose its ports.
func TestOnlyWhenSet(t *testing.T) {
	q := request(t, "realtek,rtl9301-switch", board(24, modes2G5, 2, 12258), newDriver())
	if f, _ := Features(q); f.LAG || f.FlowControl {
		t.Errorf("on by themselves: %+v", f)
	}
	q.Set = map[string]bool{LAG: true, FlowControl: true}
	if f, _ := Features(q); f.LAG || !f.FlowControl {
		t.Errorf("without the module: %+v", f)
	}
	write(t, q.Reader.Root, "sys/module/bonding/refcnt", "0\n")
	if f, _ := Features(q); !f.LAG {
		t.Errorf("set, with the module: %+v", f)
	}
}

// A driver without the patches: broadcast is limited as before, the other two kinds each found out, and QoS is off though set.
func TestAnUnpatchedDriver(t *testing.T) {
	d := newDriver("l2_miss", "01:00:00:00:00:00/01", "skbedit")
	q := request(t, "realtek,rtl9301-switch", board(24, modes2G5, 2, 12258), d)
	q.Set = map[string]bool{QoS: true}
	f, res := Features(q)
	if !f.StormControl || f.StormMulticast || f.StormUnicast || f.QoS || len(d.now) != 0 || len(d.ets) != 0 {
		t.Errorf("%+v left %q", f, d.now)
	}
	if i := slices.IndexFunc(res, func(r Result) bool { return r.Name == QoS }); !strings.Contains(res[i].Why, "refused") {
		t.Errorf("%+v", res[i])
	}
	if f, _ := Features(request(t, "realtek,rtl9301-switch", board(24, modes2G5, 2, 12258), newDriver("l2_miss"))); !f.StormMulticast || f.StormUnicast {
		t.Errorf("only unknown unicast refused: %+v", f)
	}
}

func TestQoSIsOnlyWhenSetAndTaken(t *testing.T) {
	d := newDriver()
	q := request(t, "realtek,rtl9301-switch", board(24, modes2G5, 2, 12258), d)
	if f, _ := Features(q); f.QoS {
		t.Error("on by itself")
	}
	q.Set = map[string]bool{QoS: true}
	if f, r := Features(q); !f.QoS || len(d.now) != 0 || len(d.ets) != 0 {
		t.Errorf("%+v left %q %v", r, d.now, d.ets)
	}
	q.Host = newDriver("ets") // no kmod-sched-ets offload: queues in order are part of a profile
	if f, _ := Features(q); f.QoS {
		t.Error("on without strict queues")
	}
}

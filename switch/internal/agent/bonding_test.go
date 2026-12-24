package agent

import (
	"fmt"
	"log"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// netifdModel is which device each port is in, in a fake /sys, moved as netifd 2026.12.23 does it: on a reload a port that is still
// in the bridge is not taken into a bond, and netifd believes that it was.
type netifdModel struct {
	t        *testing.T
	root     string
	believed map[string]string // port -> bond
	stuck    bool              // a reload moves nothing
	taken    map[string]int    // how often a port was taken out of what it was in
	onReload func(n int)
	reloads  int
}

func (m *netifdModel) master(dev string) string {
	to, _ := os.Readlink(filepath.Join(m.root, "sys/class/net", dev, "master"))
	return filepath.Base(strings.TrimPrefix(to, "."))
}

func (m *netifdModel) set(dev, master string) {
	link := filepath.Join(m.root, "sys/class/net", dev, "master")
	if old, err := os.Readlink(link); err == nil {
		if filepath.Base(old) == master {
			return
		}
		m.taken[dev]++
		_ = os.Remove(link)
	}
	if master == "" {
		return
	}
	if err := os.MkdirAll(filepath.Dir(link), 0o755); err != nil {
		m.t.Fatal(err)
	}
	if err := os.Symlink("../"+master, link); err != nil {
		m.t.Fatal(err)
	}
}

func (m *netifdModel) reload(config string) {
	m.reloads++
	if m.onReload != nil {
		defer m.onReload(m.reloads)
	}
	if m.stuck {
		return
	}
	sh, err := openwrt.ParseShow(config)
	if err != nil {
		m.t.Fatal(err)
	}
	bonds, want := sh.Bonds(), sh.Masters()
	for dev, bond := range maps.Clone(m.believed) {
		if bonds[dev] != bond {
			delete(m.believed, dev)
			if m.master(dev) == bond {
				m.set(dev, "")
			}
		}
	}
	for dev, bond := range bonds {
		if m.believed[dev] == "" {
			m.believed[dev] = bond
			if link := m.master(dev); link == "" || link == "." {
				m.set(dev, bond)
			}
		}
	}
	for _, dev := range append(firstBoard().Netdevs(), "bond1", "bond2") {
		if bonds[dev] == "" {
			m.set(dev, want[dev])
		} else if m.master(dev) == "switch" {
			m.set(dev, "")
		}
	}
}

func (m *netifdModel) restart(config string) {
	m.stuck = false
	m.believed = map[string]string{}
	for _, dev := range append(firstBoard().Netdevs(), "bond1", "bond2") {
		m.set(dev, "")
	}
	m.reload(config)
}

func lag(id int, ports ...int) (out []string) {
	for _, p := range ports {
		out = append(out, fmt.Sprintf("switch.port.%d.opmode=aggregate", p), fmt.Sprintf("switch.port.%d.lag=%d", p, id))
	}
	return out
}

// bondRig is a switch with the UDM fixture's config and these aggregations applied and confirmed.
func bondRig(t *testing.T, lags ...string) *rig {
	r := newRig(t, true, true)
	r.a.features.LAG = true
	r.a.portWait = 0
	r.host.netifd = &netifdModel{t: t, root: r.a.tel.Root, believed: map[string]string{}, taken: map[string]int{}}
	r.host.netifd.restart(r.host.committed)
	r.change(t, "c1", lags...)
	r.confirm(t, "c1")
	r.host.netifd.restart(r.host.committed)
	clear(r.host.netifd.taken)
	r.host.reloads, r.host.restarts, r.host.netifd.reloads = 0, 0, 0
	return r
}

// change has the controller push a config with these aggregations, and the agent apply it.
func (r *rig) change(t *testing.T, version string, lags ...string) {
	t.Helper()
	r.ctl.queue(push(version, fixture(t, "system_cfg_us24pro2_udm.txt", lags...)))
	r.cycle(t)
	r.cycle(t)
}

func (r *rig) confirm(t *testing.T, version string) {
	t.Helper()
	r.now = r.now.Add(settle)
	r.cycle(t)
	r.cycle(t)
	if got := r.ctl.last()["cfgversion"]; got != version || r.a.probation != nil {
		t.Fatalf("config %v reported, not %s:\n%s", got, version, r.logs)
	}
}

// in checks what each port is in, and that no other port was moved.
func (r *rig) in(t *testing.T, want map[string]string) {
	t.Helper()
	for dev, master := range want {
		if got := r.a.tel.Master(dev); got != master {
			t.Errorf("%s is in %q, not in %q", dev, got, master)
		}
	}
	for dev := range r.host.netifd.taken {
		if _, ok := want[dev]; !ok {
			t.Errorf("%s was moved too", dev)
		}
	}
	if t.Failed() {
		t.Fatalf("%s", r.logs)
	}
}

func TestAnAggregationMovesOnlyItsPorts(t *testing.T) {
	for _, c := range []struct {
		name          string
		before, after []string
		reloads       int
		want          map[string]string
	}{
		{"make", nil, lag(1, 9, 10), 2, map[string]string{"lan9": "bond1", "lan10": "bond1", "bond1": "switch"}},
		{"add a member", lag(1, 9, 10), lag(1, 9, 10, 11), 2, map[string]string{"lan11": "bond1"}},
		{"remove a member", lag(1, 9, 10, 11), lag(1, 9, 10), 1, map[string]string{"lan11": "switch"}},
		{"remove", lag(1, 9, 10), nil, 1, map[string]string{"lan9": "switch", "lan10": "switch", "bond1": ""}},
		{"one of two", append(lag(1, 9, 10), lag(2, 11, 12)...), append(lag(1, 9, 10), lag(2, 11, 12, 13)...), 2,
			map[string]string{"lan13": "bond2"}},
		{"from one to another", append(lag(1, 9, 10, 11), lag(2, 12, 13)...), append(lag(1, 9, 10), lag(2, 11, 12, 13)...), 2,
			map[string]string{"lan11": "bond2"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			r := bondRig(t, c.before...)
			r.change(t, "c2", c.after...)
			if r.host.restarts != 0 || r.host.reloads != c.reloads {
				t.Fatalf("%d restarts, %d reloads:\n%s", r.host.restarts, r.host.reloads, r.logs)
			}
			r.in(t, c.want)
			if j, err := loadJournal(r.dir); err != nil || j == nil || j.Halfway {
				t.Fatalf("journal %+v %v", j, err)
			}
			r.confirm(t, "c2")
		})
	}
}

// Options of the bond's own are no change of its members: one reload, and no port moves.
func TestMulticastOptionsOfABondMoveNoPort(t *testing.T) {
	r := bondRig(t, lag(1, 9, 10)...)
	if strings.Contains(r.host.committed, "unifi_bond1.multicast_router") {
		t.Fatal("there already")
	}
	r.a.features.IGMPAdvanced = true
	r.change(t, "c2", lag(1, 9, 10)...)
	if !strings.Contains(r.host.committed, "unifi_bond1.multicast_router") {
		t.Fatalf("the bond has no multicast options:\n%s", r.logs)
	}
	if r.host.restarts != 0 || r.host.reloads != 1 {
		t.Fatalf("%d restarts, %d reloads", r.host.restarts, r.host.reloads)
	}
	r.in(t, map[string]string{"lan9": "bond1", "lan10": "bond1", "bond1": "switch"})
	if len(r.host.netifd.taken) != 0 {
		t.Fatalf("moved: %v", r.host.netifd.taken)
	}
}

// The control for the model: with one reload a new bond stays empty, as on the switch.
func TestTheModelLeavesABondEmpty(t *testing.T) {
	r := bondRig(t)
	sh, err := openwrt.ParseShow(r.host.committed)
	if err != nil {
		t.Fatal(err)
	}
	batch, err := sh.TakeOut([]string{"lan9"})
	if err != nil {
		t.Fatal(err)
	}
	batch += "set network.b=device\nset network.b.name='bond1'\nset network.b.type='bonding'\nadd_list network.b.ports='lan9'\n"
	if err := r.host.Batch(batch); err != nil {
		t.Fatal(err)
	}
	_ = r.host.Commit()
	_ = r.host.ReloadNetwork()
	r.in(t, map[string]string{"lan9": ""})
}

// The port leaves in a config that is otherwise the one before it, so nothing else can move.
func TestTheStepInBetween(t *testing.T) {
	r := bondRig(t)
	before, _ := openwrt.ParseShow(r.host.committed)
	var between openwrt.Show
	r.host.netifd.onReload = func(n int) {
		if n == 1 {
			between, _ = openwrt.ParseShow(r.host.committed)
			if j, err := loadJournal(r.dir); err != nil || j == nil || !j.Halfway {
				t.Errorf("journal in between: %+v %v", j, err)
			}
		}
	}
	r.change(t, "c2", lag(1, 9, 10)...)
	want := before.Masters()
	delete(want, "lan9")
	delete(want, "lan10")
	if got := between.Masters(); !maps.Equal(got, want) || !slices.Equal(between.Order, before.Order) {
		t.Fatalf("in between: %v\nnot %v", got, want)
	}
}

func TestAnAggregationIsRolledBack(t *testing.T) {
	for _, c := range []struct {
		name          string
		before, after []string
	}{
		{"make", nil, lag(1, 9, 10)},
		{"remove", lag(1, 9, 10), nil},
		{"add a member", lag(1, 9, 10), lag(1, 9, 10, 11)},
	} {
		t.Run(c.name, func(t *testing.T) {
			r := bondRig(t, c.before...)
			before := r.host.committed
			want, _ := openwrt.ParseShow(before)
			r.ctl.queue(push("c2", fixture(t, "system_cfg_us24pro2_udm.txt", c.after...)))
			r.cycle(t)
			r.ctl.setStatus(503)
			r.cycle(t)
			r.now = r.now.Add(91 * time.Second)
			r.cycle(t)
			if r.host.committed != before || r.host.restarts != 0 || r.a.held != "c2" {
				t.Fatalf("%d restarts, held %q:\n%s", r.host.restarts, r.a.held, r.logs)
			}
			for dev, master := range want.Masters() {
				if got := r.a.tel.Master(dev); got != master {
					t.Errorf("%s is in %q, not in %q", dev, got, master)
				}
			}
			if j, _ := loadJournal(r.dir); j != nil {
				t.Error("the journal is still there")
			}
		})
	}
}

// Killed, or without power, at any reload: the next start goes back to the config from before, without waiting for the
// controller, unless the change was complete.
func TestStoppedBetweenTheSteps(t *testing.T) {
	for _, reboot := range []bool{false, true} {
		for at := 1; at <= 2; at++ {
			t.Run(fmt.Sprintf("reload %d, reboot %v", at, reboot), func(t *testing.T) {
				r := bondRig(t)
				before := r.host.committed
				var file, saved string
				r.host.netifd.onReload = func(n int) {
					if n == at {
						file = r.host.committed
						b, err := os.ReadFile(filepath.Join(r.dir, journalFile))
						if err != nil {
							t.Fatal(err)
						}
						saved = string(b)
						panic("killed")
					}
				}
				func() {
					defer func() { _ = recover() }()
					r.change(t, "c2", lag(1, 9, 10)...)
				}()
				r.host.netifd.onReload = nil
				if file == "" || r.host.committed != file {
					t.Fatal("not killed")
				}
				if err := os.WriteFile(filepath.Join(r.dir, journalFile), []byte(saved), 0o600); err != nil {
					t.Fatal(err)
				}
				if reboot {
					r.host.netifd.restart(file)
				}
				st := r.a.session.State()
				a, err := New(r.a.cfg, r.a.layout, r.a.features, r.host, r.a.tel, r.lldp, &st, log.New(r.logs, "", 0))
				if err != nil {
					t.Fatal(err)
				}
				a.now = func() time.Time { return r.now }
				r.a = a
				r.cycle(t)
				if r.host.committed != before || r.a.probation != nil || r.host.restarts != 0 {
					t.Fatalf("not rolled back at once:\n%s", r.logs)
				}
				for _, dev := range []string{"lan9", "lan10", "lan11"} {
					if got := r.a.tel.Master(dev); got != "switch" {
						t.Errorf("%s is in %q", dev, got)
					}
				}
			})
		}
	}
}

func TestPortsThatDoNotMoveRestartTheNetwork(t *testing.T) {
	r := bondRig(t)
	r.host.netifd.stuck = true
	r.change(t, "c2", lag(1, 9, 10)...)
	if r.host.restarts != 1 {
		t.Fatalf("%d restarts", r.host.restarts)
	}
	r.logged(t, `lan9 is in "switch" and not in "" after a reload: restarting the network`)
	clear(r.host.netifd.taken) // a restart takes every port down
	r.in(t, map[string]string{"lan9": "bond1", "lan10": "bond1", "bond1": "switch"})
	r.confirm(t, "c2")
}

func TestAnUplinkGoingIntoAnAggregationRestartsTheNetwork(t *testing.T) {
	r := bondRig(t)
	r.change(t, "c2", lag(1, 23, 24)...)
	if r.host.restarts != 1 || r.host.reloads != 0 {
		t.Fatalf("%d restarts, %d reloads", r.host.restarts, r.host.reloads)
	}
	r.confirm(t, "c2")
	// Another member does not touch it, and it comes out with a reload: there is no step in between.
	r.change(t, "c3", lag(1, 22, 23, 24)...)
	r.confirm(t, "c3")
	r.change(t, "c4")
	if r.host.restarts != 1 || r.host.reloads != 3 {
		t.Fatalf("%d restarts, %d reloads", r.host.restarts, r.host.reloads)
	}
}

// Enabled and put into an aggregation at once: netifd would have it in the bridge first.
func TestADisabledPortGoesIntoAnAggregation(t *testing.T) {
	r := bondRig(t, "switch.port.9.status=disabled")
	r.host.netifd.set("lan9", "")
	r.change(t, "c2", lag(1, 9, 10)...)
	if r.host.restarts != 0 || r.host.reloads != 2 {
		t.Fatalf("%d restarts, %d reloads:\n%s", r.host.restarts, r.host.reloads, r.logs)
	}
	r.in(t, map[string]string{"lan9": "bond1", "lan10": "bond1", "bond1": "switch"})
}

// A disk that fills up between the steps: what is there is not kept, whatever the controller answers.
func TestAWriteThatFailsHalfWay(t *testing.T) {
	r := bondRig(t)
	before := r.host.committed
	r.host.failWrite = func(text string) bool { return r.host.netifd.reloads == 1 }
	r.change(t, "c2", lag(1, 9, 10)...)
	r.now = r.now.Add(settle)
	r.cycle(t)
	if r.a.probation == nil || r.ctl.last()["cfgversion"] != "c1" {
		t.Fatalf("kept:\n%s", r.logs)
	}
	r.host.failWrite = nil
	r.cycle(t)
	if r.host.committed != before || r.a.probation != nil {
		t.Fatalf("not rolled back:\n%s", r.logs)
	}
	r.in(t, map[string]string{"lan9": "switch", "lan10": "switch"})
}

// ustpd forgets the edge setting of a port that left the bridge, and only of those.
func TestEdgesOfMovedPortsAreSaidAgain(t *testing.T) {
	r := bondRig(t)
	r.change(t, "c2", lag(1, 9, 10)...)
	r.host.edges = nil
	r.confirm(t, "c2")
	if !slices.Equal(r.host.edges, []string{"bond1 auto"}) {
		t.Fatalf("made: %q", r.host.edges)
	}
	r.change(t, "c3")
	r.host.edges = nil
	r.confirm(t, "c3")
	if !slices.Equal(r.host.edges, []string{"lan10 auto", "lan9 auto"}) {
		t.Fatalf("removed: %q", r.host.edges)
	}
}

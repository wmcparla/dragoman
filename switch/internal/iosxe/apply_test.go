package iosxe

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"math/rand"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// unifi is a system_cfg for the seven ports of testdata: VLANs 1, 20 and 30, and per port "untagged/tagged,tagged name|off".
func TestPortsTheModelDoesNotHave(t *testing.T) {
	running := map[string]PortConfig{"Gi1/0/1": {}, "Gi1/0/2": {}}
	p := MakePlan(unifi("20/ desk"), []string{"Gi1/0/1", "Gi1/0/2"}, map[string]string{}, running, map[int]bool{1: true, 20: true, 30: true}, Rules{})
	if !slices.Equal(p.Ports, []string{"Gi1/0/1"}) || !strings.Contains(strings.Join(p.Notes, "\n"), "no settings for ports 2,") {
		t.Fatalf("ports %v, notes %q", p.Ports, p.Notes)
	}
}

// The controller has lines for every port the switch reports, with its defaults for those beyond the model's (docs/protocol.md).
func TestPortsBeyondTheModels(t *testing.T) {
	r := newRig(t, ModeApply)
	r.set.Model = "USMINI" // five ports
	r.restart()
	before := ParseRunning(r.read("running.txt"))
	r.c.set("v2", unifi(with(1, "30 other")...)+"switch.port.6.name=beyond\nswitch.port.6.pvid=30\n")
	r.cycles(6)
	now := ParseRunning(r.read("running.txt"))
	r.want(now["Gi1/0/1"].Access == 30, "port 1: %+v", now["Gi1/0/1"])
	r.want(now[r.a.ports[5]].Name == before[r.a.ports[5]].Name && now[r.a.ports[5]].Access == before[r.a.ports[5]].Access, "port 6 was changed: %+v", now[r.a.ports[5]])
	r.want(strings.Contains(r.out.String(), "no settings for ports 6"), "not in the log")
}

func unifi(ports ...string) string {
	ids := []int{1, 20, 30}
	var b strings.Builder
	for i, v := range ids {
		fmt.Fprintf(&b, "switch.vlan.%d.id=%d\nswitch.vlan.%d.mode=%s\nswitch.vlan.%d.status=enabled\n", i+1, v, i+1,
			map[bool]string{true: "untagged", false: "tagged"}[v == 1], i+1)
	}
	for n, p := range ports {
		vlans, name, _ := strings.Cut(p, " ")
		if name, off := strings.CutSuffix(name, "|off"); true {
			fmt.Fprintf(&b, "switch.port.%d.name=%s\nswitch.port.%d.opmode=switch\n", n+1, name, n+1)
			if off {
				fmt.Fprintf(&b, "switch.port.%d.status=disabled\n", n+1)
			}
		}
		untagged, tagged, _ := strings.Cut(vlans, "/")
		fmt.Fprintf(&b, "switch.port.%d.pvid=%s\n", n+1, untagged)
		for i, v := range ids {
			mode := "exclude"
			if fmt.Sprint(v) == untagged {
				mode = "untagged"
			} else if slices.Contains(strings.Split(tagged, ","), fmt.Sprint(v)) {
				mode = "tagged"
			}
			fmt.Fprintf(&b, "switch.vlan.%d.port.%d.mode=%s\n", i+1, n+1, mode)
		}
	}
	return b.String()
}

// asIs is what testdata/running.txt has. Ports 4, 5 and 7 are ones whose VLANs the agent leaves alone.
func asIs() []string {
	return []string{"20 desk", "1 desk is up, line protocol is up|off", "20/30 ap", "1 Port 4", "1 Port 5", "1/20,30 uplink", "1 Port 7"}
}

func with(port int, value string) []string {
	p := asIs()
	p[port-1] = value
	return p
}

type rig struct {
	t      *testing.T
	a      *Agent
	c      *controller
	dir    string // the switch
	set    Settings
	out    bytes.Buffer
	offset time.Duration
	start  string // the running config at the start
}

func newRig(t *testing.T, mode string) *rig {
	t.Helper()
	r := &rig{t: t, dir: t.TempDir(), c: &controller{}}
	t.Setenv("IOS_DIR", r.dir)
	lib, _ := filepath.Abs("testdata/pylib")
	t.Setenv("PYTHONPATH", lib)
	t.Setenv("PYTHONDONTWRITEBYTECODE", "1")
	b, _ := os.ReadFile("testdata/running.txt")
	r.write("running.txt", string(b))
	r.write("startup.txt", string(b))
	r.write("vlans.json", "[1,20,30,99]")
	srv := httptest.NewServer(r.c)
	t.Cleanup(srv.Close)
	r.set = Settings{InformURL: srv.URL + "/inform", MAC: "02:00:00:00:00:0c", Model: "US48PRO", Version: "8.0.8.17876", StateDir: t.TempDir(),
		Mode: ModeDryRun, FirstPush: "hold", Rollback: 90, Save: true, Uplink: "Te1/1/3", IP: "192.0.2.2"}
	r.c.set("v1", unifi(asIs()...))
	r.restart()
	r.start = r.read("running.txt")
	r.cycles(5) // adopted in a dry run, with a config that matches
	if mode != ModeDryRun {
		r.set.Mode = mode
		r.restart()
	}
	return r
}

func (r *rig) restart() {
	r.t.Helper()
	a, err := New(context.Background(), r.set, Dohost{Path: "testdata/dohost"}, Python{Path: "python3"}, log.New(&r.out, "", 0))
	if err != nil {
		r.t.Fatal(err)
	}
	r.a, a.now = a, func() time.Time { return time.Now().Add(r.offset) }
}

func (r *rig) cycles(n int) {
	for range n {
		r.a.cycle(context.Background())
		r.offset += 6 * time.Second
	}
}

func (r *rig) write(name, text string) {
	if err := os.WriteFile(filepath.Join(r.dir, name), []byte(text), 0o600); err != nil {
		r.t.Fatal(err)
	}
}

func (r *rig) read(name string) string {
	b, _ := os.ReadFile(filepath.Join(r.dir, name))
	return string(b)
}

// same says whether the switch runs its config from the start, in whatever order the lines are.
func (r *rig) same(file string) bool {
	norm := func(s string) string {
		all := ParseRunning(s)
		b, _ := json.Marshal(all)
		return string(b)
	}
	return norm(r.read(file)) == norm(r.start)
}

func (r *rig) want(ok bool, format string, args ...any) {
	r.t.Helper()
	if !ok {
		r.t.Errorf(format+"\n--- log\n%s\n--- running\n%s", append(args, &r.out, r.read("running.txt"))...)
	}
}

func TestAChangeIsAppliedConfirmedAndSaved(t *testing.T) {
	r := newRig(t, ModeApply)
	r.want(r.c.version() == "v1" && r.read("sent.txt") == "", "a config that matches sent something")
	ports := with(1, "1/20,30 lab; reload?")
	ports[1] = "30 Port 2"
	ports[2] = "30 ap"
	r.c.set("v2", unifi(ports...)+"switch.vlan.4.id=40\nswitch.vlan.4.mode=exclude\nswitch.vlan.4.status=enabled\n")
	r.cycles(1)
	r.want(r.c.version() == "v1", "reported before the controller confirmed it")
	r.want(r.same("startup.txt"), "saved before the controller confirmed it")
	r.cycles(5)
	r.want(r.c.version() == "v2", "not reported: %s", r.c.version())
	p := ParseRunning(r.read("running.txt"))
	r.want(p["Gi1/0/1"].Trunk && p["Gi1/0/1"].Native == 1 && len(p["Gi1/0/1"].Allowed) == 3 && p["Gi1/0/1"].Name == "lab reload", "port 1: %+v", p["Gi1/0/1"])
	r.want(!p["Gi1/0/2"].IsShutdown && p["Gi1/0/2"].Access == 30 && p["Gi1/0/2"].Name == "desk is up, line protocol is up", "port 2: %+v", p["Gi1/0/2"])
	// VLAN 99 is on the switch only: UniFi took 30 and 20 off as tagged, not that one.
	r.want(p["Te1/0/37"].Trunk && p["Te1/0/37"].Native == 30 && len(p["Te1/0/37"].Allowed) == 2 && p["Te1/0/37"].Allowed[99], "port 3: %+v", p["Te1/0/37"])
	r.want(strings.Contains(r.read("vlans.json"), "40"), "no VLAN 40")
	r.want(strings.Contains(r.read("running.txt"), "spanning-tree portfast") && strings.Contains(r.read("running.txt"), "switchport voice vlan 30"), "other lines are gone")
	r.want(r.read("startup.txt") == r.read("running.txt"), "not saved")
	r.want(!strings.Contains(r.out.String(), siteKey), "the key is in the log")
	sent := r.read("sent.txt")
	r.cycles(5)
	r.want(r.read("sent.txt") == sent, "it sends again")
}

func TestNoAnswerUndoesTheChange(t *testing.T) {
	r := newRig(t, ModeApply)
	r.c.set("v2", unifi(with(1, "30 other")...)+"switch.vlan.4.id=40\nswitch.vlan.4.status=enabled\n")
	r.a.inform(context.Background()) // brings the config
	r.c.down(true)
	r.cycles(3)
	r.want(!r.same("running.txt"), "nothing was changed")
	r.cycles(16)
	r.want(r.same("running.txt") && !strings.Contains(r.read("vlans.json"), "40"), "not undone")
	r.want(r.same("startup.txt"), "it was saved")
	r.c.down(false)
	sent := r.read("sent.txt")
	r.cycles(5)
	r.want(r.c.version() == "v1" && r.read("sent.txt") == sent, "the same config is tried again")
	r.c.set("v3", unifi(with(1, "30 other")...))
	r.cycles(5)
	r.want(r.c.version() == "v3", "a new config is not tried")
}

func TestASwitchThatDoesNotTakeIt(t *testing.T) {
	for name, fault := range map[string]string{"refused line": `{"refuse":"access vlan 30"}`, "line without effect": `{"ignore":"^switchport access vlan 30"}`,
		"no answer, but done": `{"die":"after"}`, "no answer, not done": `{"die":"before"}`, "no VLANs": `{"refuse":"^vlan"}`} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, ModeApply)
			r.write("faults.json", fault)
			r.c.set("v2", unifi(with(1, "30 other")...)+"switch.vlan.4.id=40\nswitch.vlan.4.status=enabled\n")
			r.cycles(3)
			r.want(r.c.version() == "v1", "reported as applied")
			r.write("faults.json", "{}")
			r.cycles(3)
			r.want(r.same("running.txt") && !strings.Contains(r.read("vlans.json"), "40"), "not undone")
			r.want(r.same("startup.txt") && r.a.w.change == nil, "saved, or still waiting")
		})
	}
}

func TestAnUndoIsTriedUntilItWorks(t *testing.T) {
	r := newRig(t, ModeApply)
	r.c.set("v2", unifi(with(1, "30 other")...))
	r.write("faults.json", `{"refuse":"vlan 20|mode access"}`) // it fails, and so does taking it back
	r.cycles(4)
	r.want(!r.same("running.txt") && strings.Contains(r.out.String(), "NOT UNDONE YET"), "the fault did not work")
	r.write("faults.json", "{}")
	r.cycles(1)
	r.want(r.same("running.txt"), "not undone")
}

func TestARestartInTheMiddleUndoesIt(t *testing.T) {
	r := newRig(t, ModeApply)
	r.c.set("v2", unifi(with(1, "30 other")...))
	r.a.inform(context.Background())
	r.c.down(true)
	r.cycles(1)
	r.want(!r.same("running.txt"), "nothing was changed")
	r.set.Mode = ModeShow
	if _, err := New(context.Background(), r.set, Dohost{Path: "testdata/dohost"}, Python{Path: "python3"}, log.New(&r.out, "", 0)); err == nil {
		t.Error("it starts in mode show with a change to undo")
	}
	r.set.Mode = ModeApply
	r.restart()
	r.cycles(1)
	r.want(r.same("running.txt"), "not undone")
}

func TestTheUplinkAndProtectedPortsStay(t *testing.T) {
	r := newRig(t, ModeApply)
	r.set.Protect = []string{"Te1/0/37"}
	r.restart()
	for i, ports := range [][]string{with(6, "1/20,30 uplink|off"), with(6, "20/1,30 uplink"), with(6, "20 uplink"), with(3, "20/30 other"), with(3, "20/30 ap|off"), with(3, "20 ap")} {
		r.c.set(fmt.Sprintf("w%d", i), unifi(ports...))
		r.cycles(3)
	}
	r.want(r.read("sent.txt") == "", "sent:\n%s", r.read("sent.txt"))
	r.want(r.c.version() == "v1", "reported %s", r.c.version())
	r.want(strings.Contains(r.out.String(), "is the uplink and would be turned off") && strings.Contains(r.out.String(), "is in protect"), "no reason")
}

func TestTheFirstConfigIsHeld(t *testing.T) {
	r := newRig(t, ModeDryRun)
	r.set.StateDir, r.set.Mode = t.TempDir(), ModeDryRun // adopted anew, with UniFi's defaults
	r.c.set("d1", unifi("1/20,30 Port 1", "1/20,30 Port 2", "1/20,30 Port 3", "1/20,30 Port 4", "1/20,30 Port 5", "1/20,30 Port 6", "1/20,30 Port 7"))
	r.c.forget()
	r.restart()
	r.cycles(4)
	r.want(r.c.version() != "d1" && strings.Contains(r.out.String(), "dry run, nothing was changed"), "a dry run reported it")
	r.set.Mode = ModeApply
	r.restart()
	r.cycles(15)
	r.want(r.read("sent.txt") == "" && r.c.version() != "d1" && strings.Contains(r.out.String(), "HELD"), "not held:\n%s", r.read("sent.txt"))
	r.c.set("d2", unifi(asIs()...))
	r.cycles(4)
	r.want(r.c.version() == "d2" && r.read("sent.txt") == "", "a config that matches")
	r.c.set("d3", unifi(with(1, "30 desk")...))
	r.cycles(5)
	r.want(r.c.version() == "d3", "the next one is held too")
}

func TestAnAdoptionIsRefusedWhileItApplies(t *testing.T) {
	r := newRig(t, ModeDryRun)
	r.set.StateDir, r.set.Mode, r.set.FirstPush = t.TempDir(), ModeApply, "apply"
	r.c.forget()
	r.restart()
	r.cycles(4)
	r.want(!r.a.session.Adopted() && strings.Contains(r.out.String(), "ADOPTION REFUSED"), "it was adopted")
}

// UniFi says nothing about VLANs to a switch that did not offer them, and must be made to send its config again.
func TestFromShowToDryRun(t *testing.T) {
	r := newRig(t, ModeDryRun)
	r.set.Mode = ModeShow
	r.restart()
	r.c.set("s1", "switch.port.1.name=x\n")
	r.cycles(3)
	r.want(r.c.version() == "s1" && r.read("sent.txt") == "", "mode show")
	r.set.Mode = ModeDryRun
	r.restart()
	r.cycles(1)
	r.want(r.c.version() == "0", "it still reports %s", r.c.version())
	caps := r.c.last()["switch_caps"].(map[string]any)
	r.want(caps["vlan_caps"] == 6.0, "it offers %v", caps)
}

func TestOnlyKnownLinesAreSent(t *testing.T) {
	r := newRig(t, ModeApply)
	for _, l := range []string{"reload", "no username admin", "interface GigabitEthernet0/0", "interface Vlan1", "description a\nreload", "description \x03",
		"vlan 20 ; reload", "switchport mode trunk\n", "do reload", "", "switchport trunk allowed vlan all", "end", "ip http server"} {
		if err := (Python{Path: "python3"}).Configure(context.Background(), []string{"interface GigabitEthernet1/0/1", l}); err == nil {
			t.Errorf("%q was sent", l)
		}
	}
	r.want(r.read("sent.txt") == "", "sent:\n%s", r.read("sent.txt"))
	for in, want := range map[string]string{"a\nreload": "areload", "Port 7": "", "SFP+ 1": "", " x  y? ": "x y", "ü$(x);{}\"": "(x)", "Port 7a": "Port 7a",
		strings.Repeat("a", 300): strings.Repeat("a", 200)} {
		if got := cleanName(in); got != want {
			t.Errorf("%q: %q", in, got)
		}
	}
}

func TestVLANLists(t *testing.T) {
	ids, err := parseVLANs("1,20-23,4094")
	if err != nil || joinVLANs(ids) != "1,20-23,4094" {
		t.Errorf("%v %v", ids, err)
	}
	for _, s := range []string{"", "5-2", "0", "4095", "1-", "all", "1,,2", "1-99999999999999999999"} {
		if ids, err := parseVLANs(s); err == nil {
			t.Errorf("%q: %v", s, ids)
		}
	}
	var odd []int
	for i := 1; i < 300; i += 2 {
		odd = append(odd, i)
	}
	lines := vlanLines(PortConfig{}, 1, odd[1:])
	p := PortConfig{Lines: map[string][]string{}}
	for _, l := range lines {
		if len(l) > 150 || !allowed.MatchString(l) {
			t.Errorf("a line IOS may not take: %q", l)
		}
		p.read(l)
	}
	if got := sorted(p.Allowed); !slices.Equal(got, odd) {
		t.Errorf("%v", got)
	}
}

// Whatever UniFi asks for, the switch either gets it or is as before, and ports that are not the agent's business stay.
func TestRandomConfigs(t *testing.T) {
	r := newRig(t, ModeApply)
	r.write("running.txt", strings.Replace(r.read("running.txt"), "is up\n switchport mode access\n", "is up\n", 1)) // port 2 is dynamic
	rnd := rand.New(rand.NewSource(1))
	ids := []int{1, 20, 30}
	applied := 0
	for i := range 25 {
		ports := asIs()
		for n := range ports {
			if n == 5 {
				continue
			}
			var tagged []string
			untagged := ids[rnd.Intn(3)]
			for _, v := range ids {
				if v != untagged && rnd.Intn(2) == 0 {
					tagged = append(tagged, fmt.Sprint(v))
				}
			}
			native := fmt.Sprint(untagged)
			if rnd.Intn(12) == 0 {
				native = "" // None
			}
			ports[n] = fmt.Sprintf("%s/%s n%d", native, strings.Join(tagged, ","), rnd.Intn(100))
			if rnd.Intn(4) == 0 {
				ports[n] += "|off"
			}
		}
		before := r.read("running.txt")
		r.write("faults.json", []string{"{}", "{}", `{"refuse":"mode trunk"}`, `{"ignore":"native"}`, `{"die":"after"}`, `{"refuse":"mode access"}`}[rnd.Intn(6)])
		version := fmt.Sprintf("r%d", i)
		r.c.set(version, unifi(ports...))
		r.cycles(2)
		r.write("faults.json", "{}")
		r.cycles(3)
		if r.c.version() == version {
			applied++
			running, vlans, err := r.a.readConfig(context.Background())
			plan := MakePlan(unifi(ports...), r.a.ports, r.a.fullNames(), running, vlans, Rules{})
			r.want(err == nil && plan.Empty(), "%s: reported, but %v", version, plan.Words)
		} else {
			a, _ := json.Marshal(ParseRunning(before))
			b, _ := json.Marshal(ParseRunning(r.read("running.txt")))
			r.want(string(a) == string(b), "%s: neither applied nor undone", version)
		}
		now, was := ParseRunning(r.read("running.txt")), ParseRunning(r.start)
		for _, p := range []string{"Te1/0/38", "Gi1/1/1", "Te1/1/4", "Te1/1/3"} {
			for _, o := range owned[:5] {
				r.want(slices.Equal(now[p].Lines[o.start], was[p].Lines[o.start]), "%s: VLAN lines of %s changed", version, p)
			}
		}
		if t.Failed() {
			return
		}
	}
	if applied < 5 || applied > 24 {
		t.Errorf("%d of 25 applied: the test does not test much", applied)
	}
}

// A description from before may hold what the agent may not send. The rest is undone all the same.
func TestAnUndoWithADescriptionThatCannotBeSent(t *testing.T) {
	for name, c := range map[string]struct{ was, want string }{"a letter": {"Büro 1", "Bro 1"}, "Latin-1": {"B\xfcro", "Bro"},
		"nothing left": {"üü", ""}, "a control character": {"a\x03 b", "a b"}, "too long": {strings.Repeat("a", 300), strings.Repeat("a", 240)}} {
		for _, restart := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, restart %v", name, restart), func(t *testing.T) {
				r := newRig(t, ModeApply)
				r.write("running.txt", strings.Replace(r.read("running.txt"), "description desk\n", "description "+c.was+"\n", 1))
				ports := with(1, "30 other")
				ports[2] = "30 ap"
				r.c.set("v2", unifi(ports...))
				r.a.inform(context.Background())
				r.c.down(true)
				r.cycles(1)
				r.want(ParseRunning(r.read("running.txt"))["Gi1/0/1"].Name == "other", "nothing was changed")
				if restart {
					r.restart()
				}
				r.cycles(20)
				p := ParseRunning(r.read("running.txt"))
				r.want(p["Gi1/0/1"].Access == 20 && p["Te1/0/37"].Native == 20 && r.a.w.change == nil, "not undone")
				r.want(p["Gi1/0/1"].Name == c.want, "description %q", p["Gi1/0/1"].Name)
				r.want(strings.Contains(r.out.String(), "Gi1/0/1: its description from before was"), "the log does not say so")
			})
		}
	}
}

// A port that keeps such a description through the change keeps it through the undo.
func TestAnUndoLeavesADescriptionThatDidNotChange(t *testing.T) {
	r := newRig(t, ModeApply)
	r.write("running.txt", strings.Replace(r.read("running.txt"), "description desk\n", "description B\xfcro\n", 1))
	r.start = r.read("running.txt")
	r.c.set("v2", unifi(with(1, "30 Port 1")...))
	r.a.inform(context.Background())
	r.c.down(true)
	r.cycles(1)
	r.restart()
	r.cycles(1)
	r.want(r.same("running.txt") && r.a.w.change == nil && !strings.Contains(r.read("sent.txt"), "description"), "sent:\n%s", r.read("sent.txt"))
}

// A port without "switchport mode access" is dynamic: it matches an access port only until a device asks for a trunk.
func TestADynamicPortIsFixedAsAnAccessPort(t *testing.T) {
	for _, mode := range []string{"", " switchport mode dynamic auto\n", " switchport mode dynamic desirable\n"} {
		r := newRig(t, ModeApply)
		dynamic := strings.Replace(r.read("running.txt"), " switchport access vlan 20\n switchport mode access\n spanning-tree", " switchport access vlan 20\n"+mode+" spanning-tree", 1)
		r.write("running.txt", dynamic)
		r.start = dynamic
		r.set.Mode = ModeDryRun
		r.restart()
		r.c.set("v2", unifi(asIs()...))
		r.cycles(3)
		r.want(r.read("sent.txt") == "" && r.c.version() == "v1" && strings.Contains(r.out.String(), "port 1 (Gi1/0/1): fixed as an access port"), "a dry run")
		r.set.Mode = ModeApply
		r.a.w.note.Matched = false
		r.a.saveNote()
		r.restart()
		r.cycles(3)
		r.want(r.read("sent.txt") == "" && r.c.version() == "v1" && strings.Contains(r.out.String(), "HELD"), "not held")
		r.a.matched()
		r.offset += checkEvery
		r.a.cycle(context.Background())
		r.want(r.read("sent.txt") == "interface GigabitEthernet1/0/1\nswitchport mode access\nexit\nend\n", "sent:\n%s", r.read("sent.txt"))
		r.c.down(true)
		r.cycles(20)
		r.want(r.same("running.txt"), "not undone")
		r.c.down(false)
		r.c.set("v3", unifi(asIs()...))
		r.cycles(5)
		r.want(r.c.version() == "v3" && !ParseRunning(r.read("running.txt"))["Gi1/0/1"].negotiates(), "not applied")
	}
}

func TestADynamicUplinkOrProtectedPortStays(t *testing.T) {
	r := newRig(t, ModeApply)
	r.set.Uplink, r.set.Protect = "Gi1/0/1", []string{"Gi1/0/2"}
	r.write("running.txt", strings.ReplaceAll(r.read("running.txt"), " switchport mode access\n", ""))
	r.restart()
	r.c.set("v2", unifi(with(3, "30 ap")...)) // a change elsewhere goes on
	r.cycles(5)
	r.want(r.c.version() == "v2" && !strings.Contains(r.read("sent.txt"), "GigabitEthernet1/0/1\n") && !strings.Contains(r.read("sent.txt"), "GigabitEthernet1/0/2\n"),
		"%s, sent:\n%s", r.c.version(), r.read("sent.txt"))
	r.want(strings.Contains(r.out.String(), "port 1 (Gi1/0/1): its mode is dynamic") && strings.Contains(r.out.String(), "port 2 (Gi1/0/2): its mode is dynamic"), "no word of it")
	// Nor one that the config does not name.
	running := map[string]PortConfig{"Gi1/0/3": {Access: 1, Native: 1}}
	if p := MakePlan("switch.vlan.1.id=1\nswitch.vlan.1.mode=untagged\n", []string{"Gi1/0/3"}, nil, running, map[int]bool{1: true}, Rules{}); !p.Empty() {
		t.Errorf("a port that is not in the config: %v", p.Commands)
	}
}

// IOS has no trunk without a native VLAN, so such a port stays as it is, and the log must say so.
func TestAPortWithoutANativeVLANIsNamed(t *testing.T) {
	for _, want := range []string{"/ desk", "/30 desk"} {
		r := newRig(t, ModeApply)
		r.c.set("v2", unifi(with(1, want)...))
		r.cycles(3)
		r.want(r.read("sent.txt") == "", "sent:\n%s", r.read("sent.txt"))
		r.want(strings.Contains(r.out.String(), "port 1 (Gi1/0/1): NOT DONE") && strings.Contains(r.out.String(), "keeps untagged VLAN 20, tagged none"), "no word of it")
	}
	// A switch that has it already needs no word.
	running := ParseRunning("interface GigabitEthernet1/0/1\n switchport trunk allowed vlan 30\n switchport mode trunk\n!\n")
	if p := MakePlan(unifi("/30 desk"), []string{"Gi1/0/1"}, nil, running, map[int]bool{1: true, 20: true, 30: true}, Rules{}); len(p.Notes) != 0 {
		t.Errorf("%v", p.Notes)
	}
}

// A Forget is an answer too, but it must not confirm the change that waits, nor end the hold on the next first config.
func TestAForgetWhileAChangeWaits(t *testing.T) {
	r := newRig(t, ModeApply)
	r.c.set("v2", unifi(with(1, "30 desk")...))
	r.cycles(2)
	r.want(r.a.w.change != nil, "no change waits")
	r.c.say(seal(map[string]any{"_type": "setdefault", "server_time_in_utc": clock.Add(1)}))
	r.cycles(1)
	r.want(!r.a.session.Adopted() && !r.a.w.note.Matched, "still adopted or matched")
	r.c.say(nil)
	r.c.forget()
	r.cycles(1)
	r.want(r.same("running.txt") && r.same("startup.txt") && r.a.w.change == nil, "not undone, or saved")
	r.c.set("d1", unifi("1/20,30 Port 1", "1/20,30 Port 2", "1/20,30 Port 3", "1/20,30 Port 4", "1/20,30 Port 5", "1/20,30 Port 6", "1/20,30 Port 7"))
	r.set.Mode = ModeDryRun
	r.restart()
	r.cycles(3)
	r.set.Mode = ModeApply
	r.restart()
	r.write("sent.txt", "")
	r.cycles(5)
	r.want(r.a.session.Adopted() && r.read("sent.txt") == "" && strings.Contains(r.out.String(), "HELD"), "not held:\n%s", r.read("sent.txt"))
}

// A noop has no time, so one recorded earlier can be played back: it does not show that the controller is still there.
func TestARecordedAnswerDoesNotConfirm(t *testing.T) {
	for name, answer := range map[string]map[string]any{"noop": {"_type": "noop", "interval": 28},
		"noop with a time": {"_type": "noop", "interval": 28, "server_time_in_utc": 1000}, "setparam": {"_type": "setparam", "cfgversion": "v1", "server_time_in_utc": 1000}} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, ModeApply)
			r.c.set("v2", unifi(with(1, "30 other")...))
			r.a.inform(context.Background())
			r.c.say(seal(answer))
			r.cycles(3)
			r.want(r.a.w.change != nil && r.same("startup.txt"), "confirmed")
			r.cycles(17)
			r.want(r.same("running.txt") && r.same("startup.txt"), "not undone")
		})
	}
}

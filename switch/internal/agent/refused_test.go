package agent

import (
	"fmt"
	"log"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"oddparts.dev/unifi-emu/inform"

	"github.com/wmcparla/dragoman/switch/internal/exchange"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

const board = "system_cfg_us24pro2_udm.txt"

// restart is the agent started again: its state from the files, on the same switch.
func (r *rig) restart(t *testing.T) {
	t.Helper()
	st, err := exchange.LoadState(r.dir)
	if err != nil {
		t.Fatal(err)
	}
	a, err := New(r.a.cfg, firstBoard(), allFeatures, r.host, r.a.tel, r.lldp, st, log.New(r.logs, "", 0))
	if err != nil {
		t.Fatal(err)
	}
	a.now, a.Loops = r.a.now, r.a.Loops
	r.a = a
}

func blockRule(mac string) string {
	return "filter add dev lan1 ingress pref 48002 flower skip_sw src_mac " + mac + " action drop"
}

var lockPort6 = []string{"switch.port.6.port-security=enabled", "switch.port.6.port-security.mac.1=02:00:00:00:00:66"}

// A config waiting that the switch refuses does not hold up blocking, nor the applied config's protection after a restart.
func TestARefusedConfigLeavesTheProtectionOn(t *testing.T) {
	r := newRig(t, true, true)
	applied(t, r, "c1", lockPort6...)
	cut := push("cut", fixture(t, board, "switch.port.24.status=disabled"))
	cut["blocked_sta"] = "02:00:00:00:00:aa"
	r.ctl.queue(cut)
	r.cycle(t)
	r.cycle(t)
	r.logged(t, "CONFIG cut REFUSED")
	if !slices.Contains(r.host.tc, blockRule("02:00:00:00:00:aa")) || !r.host.locks["lan6"] {
		t.Fatalf("while it waits: %v %q", r.host.locks, r.host.tc)
	}
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "block-sta", "mac": "02:00:00:00:00:bb"})
	r.cycle(t)
	r.cycle(t)
	if !slices.Contains(r.host.tc, blockRule("02:00:00:00:00:bb")) {
		t.Fatal("a client blocked while it waits is not blocked")
	}
	r.host.tc, r.host.locks, r.host.statics = nil, nil, nil // the switch rebooted
	r.restart(t)
	r.cycle(t)
	if !slices.Contains(r.host.tc, blockRule("02:00:00:00:00:aa")) || !r.host.locks["lan6"] {
		t.Fatalf("after a restart: %v %q", r.host.locks, r.host.tc)
	}
}

// Drift that may not be repaired yet does not hold up blocking either.
func TestBlockingDoesNotWaitForDrift(t *testing.T) {
	r := newRig(t, true, true)
	cfg := push("c1", fixture(t, board))
	cfg["blocked_sta"] = ""
	r.ctl.queue(cfg)
	r.cycle(t)
	r.cycle(t)
	r.now = r.now.Add(settle)
	r.cycle(t)
	r.a.lastDrift = r.now
	r.host.committed = strings.Replace(r.host.committed, "network.unifi_lan3.enabled='1'", "network.unifi_lan3.enabled='0'", 1)
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "block-sta", "mac": "02:00:00:00:00:cc"})
	r.cycle(t)
	r.cycle(t)
	if !slices.Contains(r.host.tc, blockRule("02:00:00:00:00:cc")) {
		t.Fatal("not blocked")
	}
}

// A rollback, and a batch that fails, put back the port settings that are not network config.
func TestTheOldPortSettingsComeBack(t *testing.T) {
	for _, how := range []string{"rollback", "batch fails"} {
		r := newRig(t, true, true)
		loops := &fakeLoops{}
		r.a.Loops = loops
		applied(t, r, "good", append(lockPort6, "switch.port.3.keepalive=enabled", "switch.port.5.name=good")...)
		r.host.failBatch = how == "batch fails"
		r.ctl.queue(push("bad", fixture(t, board, "switch.port.5.port-security=enabled", "switch.port.5.name=bad",
			"switch.port.5.port-security.mac.1=02:00:00:00:00:55", "switch.port.8.status=disabled")))
		r.cycle(t)
		r.ctl.setStatus(500)
		r.cycle(t)
		if how == "rollback" && !r.host.locks["lan5"] {
			t.Fatal("the bad config was not tried")
		}
		r.now = r.now.Add(100 * time.Second)
		r.cycle(t)
		if len(r.host.locks) != 1 || !r.host.locks["lan6"] || !slices.Equal(loops.watched, []string{"lan3"}) || r.host.aliases["lan5"] != "good" {
			t.Errorf("%s: locks %v, loop protection %v, name %q", how, r.host.locks, loops.watched, r.host.aliases["lan5"])
		}
	}
}

// fullFlash cannot write the network config.
type fullFlash struct {
	*fakeHost
	full bool
}

func (h *fullFlash) WriteNetwork(b []byte) error {
	if h.full {
		return fmt.Errorf("no space left on device")
	}
	return h.fakeHost.WriteNetwork(b)
}

func TestARollbackThatCannotWriteIsTriedAgain(t *testing.T) {
	r := newRig(t, true, true)
	h := &fullFlash{r.host, true}
	r.a.host = h
	r.ctl.queue(push("c9", fixture(t, board)))
	r.cycle(t)
	r.ctl.setStatus(500)
	r.cycle(t)
	before := string(r.a.probation.network)
	r.now = r.now.Add(91 * time.Second)
	r.cycle(t)
	r.cycle(t)
	if v := r.a.session.State().CfgVersion; v != "old" || r.a.probation == nil {
		t.Fatalf("cfgversion %s", v)
	}
	h.full = false
	r.cycle(t)
	if r.host.committed != before || r.a.probation != nil || r.a.session.State().CfgVersion != "old" {
		t.Fatal("not rolled back once there was room")
	}
}

// plainAt is an answer's text with the controller's time.
func plainAt(at time.Time, rest string) []byte {
	return fmt.Appendf(nil, `{"server_time_in_utc":"%d",%s}`, at.UnixMilli(), rest)
}

func TestReplayMarkOutlivesARestart(t *testing.T) {
	r := newRig(t, true, true)
	real := r.now
	reboot := plainAt(real, `"_type":"reboot"`)
	r.now = real.Add(-30 * 24 * time.Hour) // a switch has no clock of its own
	if why := r.a.guard.Replayed(reboot, siteKey); why != "" {
		t.Fatal(why)
	}
	for range 3 {
		if r.a.guard.Replayed(reboot, siteKey) == "" {
			t.Fatal("played back with the clock behind")
		}
		r.restart(t)
	}
	if b, _ := os.ReadFile(filepath.Join(r.dir, exchange.MarkFile)); strings.Contains(string(b), siteKey) || len(b) == 0 {
		t.Fatalf("mark file: %q", b)
	}
	if why := r.a.guard.Replayed(plainAt(real.Add(time.Millisecond), `"_type":"reboot"`), siteKey); why != "" {
		t.Fatal("a newer one is refused:", why)
	}
	if why := r.a.guard.Replayed(plainAt(real, `"_type":"cmd"`), strings.Repeat("ab", 16)); why != "" {
		t.Fatal("the mark outlived a new adoption:", why)
	}
	if r.a.guard.Replayed(reboot, inform.DefaultKey) != "" {
		t.Fatal("checked on the default key")
	}
}

// The mark only rises. A switch whose clock is set back to the day of a recording does not take it again, and a controller
// whose clock was ahead is heard once the mark file is deleted, not because the switch's clock says it is right now.
func TestTheSwitchsClockLowersNoMark(t *testing.T) {
	r := newRig(t, true, true)
	day := r.now
	recorded := plainAt(day, `"_type":"reboot"`)
	for _, taken := range [][]byte{recorded, plainAt(day.Add(24*time.Hour), `"_type":"cmd"`)} {
		if why := r.a.guard.Replayed(taken, siteKey); why != "" {
			t.Fatal(why)
		}
	}
	r.now = day.Add(time.Minute) // set back by a time server, which needs no key
	why := r.a.guard.Replayed(recorded, siteKey)
	if want := day.Add(24 * time.Hour).UTC().Format(time.DateTime); !strings.Contains(why, want) {
		t.Fatalf("played back with the clock set back, or the mark's time is not named: %q", why)
	}
	r.restart(t)
	if r.a.guard.Replayed(recorded, siteKey) == "" {
		t.Fatal("played back after a restart with the clock set back")
	}

	r.now = day
	r.a.guard.Replayed(plainAt(day.Add(9000*time.Hour), `"_type":"cmd"`), siteKey) // the controller's clock is wrong
	right := plainAt(day.Add(48*time.Hour), `"_type":"cmd"`)
	r.now = day.Add(48 * time.Hour)
	if r.a.guard.Replayed(right, siteKey) == "" {
		t.Fatal("an answer older than the mark is taken on the word of the switch's clock")
	}
	if err := os.Remove(filepath.Join(r.dir, exchange.MarkFile)); err != nil {
		t.Fatal(err)
	}
	r.restart(t)
	if why := r.a.guard.Replayed(right, siteKey); why != "" {
		t.Fatal("refused with the mark file deleted:", why)
	}
	if r.a.guard.Replayed(right, siteKey) == "" {
		t.Fatal("taken twice")
	}
}

// A config that comes back with every answer is written to flash once.
func TestTheSameConfigIsNotWrittenAgain(t *testing.T) {
	r := newRig(t, true, true)
	path := filepath.Join(r.dir, exchange.MarkFile)
	cfg := `"_type":"setparam","system_cfg":"x"`
	r.a.guard.Replayed(plainAt(r.now, cfg), siteKey)
	first, _ := os.ReadFile(path)
	for i := range 5 {
		if why := r.a.guard.Replayed(plainAt(r.now.Add(time.Duration(i+1)*time.Second), cfg), siteKey); why != "" {
			t.Fatal(why)
		}
	}
	if b, _ := os.ReadFile(path); string(b) != string(first) {
		t.Fatal("written again")
	}
	r.a.guard.Replayed(plainAt(r.now.Add(time.Minute), `"_type":"reboot"`), siteKey)
	if b, _ := os.ReadFile(path); string(b) == string(first) {
		t.Fatal("a command is not written")
	}
}

// A rate limit on the uplink can cut the switch off as a VLAN can, and changes no network config.
func TestARateLimitOnTheUplinkIsRolledBack(t *testing.T) {
	r := newRig(t, true, true)
	applied(t, r, "c1")
	onUplink := func() int { return len(rulesOn("lan24", r.a.tcApplied)) }
	limit := push("slow", fixture(t, board, "switch.port.24.egress_rate_limit_kbps=64"))
	r.ctl.queue(limit)
	r.cycle(t)
	r.ctl.setStatus(500)
	r.cycle(t)
	if onUplink() != 1 || r.a.probation == nil || r.a.session.State().CfgVersion != "c1" {
		t.Fatalf("not on probation: %d rules, cfgversion %s", onUplink(), r.a.session.State().CfgVersion)
	}
	reloads := r.host.reloads
	r.now = r.now.Add(91 * time.Second)
	r.cycle(t)
	if onUplink() != 0 || r.host.reloads != reloads || r.a.held != "slow" {
		t.Fatalf("not rolled back: %d rules, held %q", onUplink(), r.a.held)
	}
	// One the controller still answers over is kept, after a restart in between too.
	r.ctl.setStatus(0)
	limit["cfgversion"] = "fast"
	r.ctl.queue(limit)
	r.cycle(t)
	r.cycle(t)
	r.restart(t)
	r.cycle(t)
	if onUplink() != 1 || r.a.probation == nil {
		t.Fatal("not tried with a probation after a restart")
	}
	r.now = r.now.Add(settle)
	r.cycle(t)
	if v := r.a.session.State().CfgVersion; v != "fast" || r.a.probation != nil {
		t.Fatalf("cfgversion %s", v)
	}
}

func TestAnAddressThatWasNotTakenDoesNotHideTheOthers(t *testing.T) {
	r := newRig(t, true, true)
	h := &pickyHost{r.host, "02:00:00:00:00:0f"}
	r.a.host = h
	mac := func(n int, last string) string {
		return fmt.Sprintf("switch.port.5.port-security.mac.%d=02:00:00:00:00:%s", n, last)
	}
	applied(t, r, "c1", "switch.port.5.port-security=enabled", mac(1, "01"), mac(2, "0f"))
	if len(r.host.allowed()) == 0 {
		t.Fatal("nothing allowed")
	}
	applied(t, r, "c2", "switch.port.5.port-security=enabled", mac(1, "0f"))
	if got := r.host.allowed(); len(got) != 0 {
		t.Fatalf("still allowed: %q", got)
	}
	h.no = ""
	r.cycle(t)
	if len(r.host.allowed()) == 0 {
		t.Fatal("not tried again")
	}
}

// pickyHost refuses one address.
type pickyHost struct {
	*fakeHost
	no string
}

func (h *pickyHost) AddStatic(dev, mac string, vlan int) error {
	if mac == h.no {
		return fmt.Errorf("invalid argument")
	}
	return h.fakeHost.AddStatic(dev, mac, vlan)
}

func TestAKeyThatIsNoneIsNotTaken(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "set-adopt", "key": "zz"})
	r.cycle(t)
	if r.a.session.AuthKey() != siteKey {
		t.Fatal("taken")
	}
	r.restart(t)
	r = newRig(t, true, false)
	r.ctl.queue(map[string]any{"_type": "setparam", "mgmt_cfg": "cfgversion=a\nauthkey=1234\n"})
	r.cycle(t)
	if r.a.session.Adopted() || r.a.session.AuthKey() != inform.DefaultKey {
		t.Fatal("adopted with it")
	}
	if exchange.BadKey([]byte(`{"cmd":"set-adopt","key":"`+siteKey+`"}`), siteKey) != "" ||
		exchange.BadKey([]byte(`{"mgmt_cfg":"authkey=x\n"}`), siteKey) != "" {
		t.Fatal("a good answer refused")
	}
}

func TestForgetTakesTheProtectionOff(t *testing.T) {
	r := newRig(t, true, true)
	loops := &fakeLoops{}
	r.a.Loops = loops
	applied(t, r, "c1", append(lockPort6, "switch.port.3.keepalive=enabled")...)
	r.ctl.queue(map[string]any{"_type": "setdefault", "_key": inform.DefaultKey})
	r.cycle(t)
	r.cycle(t)
	if len(r.host.locks) != 0 || len(r.a.tcApplied) != 0 || len(loops.watched) != 0 {
		t.Fatalf("locks %v, %d rules, loop protection %v", r.host.locks, len(r.a.tcApplied), loops.watched)
	}
}

// Somebody's uncommitted changes are neither committed nor dropped; blocking goes on meanwhile.
func TestSomebodysStagedChangesAreLeftAlone(t *testing.T) {
	r := newRig(t, true, true)
	applied(t, r, "c1")
	r.host.byOthers = true
	commits, reverts := r.host.commits, r.host.reverts
	cfg := push("c2", fixture(t, board, "switch.port.5.status=disabled"))
	cfg["blocked_sta"] = "02:00:00:00:00:aa"
	r.ctl.queue(cfg)
	for range 3 {
		r.cycle(t)
	}
	if r.host.commits != commits || r.host.reverts != reverts || !slices.Contains(r.host.tc, blockRule("02:00:00:00:00:aa")) {
		t.Fatalf("%d commits, %d reverts", r.host.commits-commits, r.host.reverts-reverts)
	}
	if strings.Count(r.logs.String(), "WAITING: somebody's changes") != 1 {
		t.Fatalf("log:\n%s", r.logs)
	}
	r.host.byOthers = false
	r.cycle(t)
	if r.host.commits != commits+1 {
		t.Fatal("not applied once they were gone")
	}
}

func TestACounterResetIsForOneBoot(t *testing.T) {
	r := newRig(t, false, true)
	boot := func(id string) {
		writeTree(t, r.a.tel.Root, map[string]string{"proc/sys/kernel/random/boot_id": id + "\n"})
	}
	boot("one")
	r.a.counterBase["lan1"] = telemetry.Counters{RxBytes: 5}
	r.a.saveCounterBase()
	r.restart(t)
	if r.a.counterBase["lan1"].RxBytes != 5 {
		t.Fatal("lost by a restart of the agent")
	}
	boot("two")
	r.restart(t)
	if len(r.a.counterBase) != 0 {
		t.Fatal("kept after a reboot")
	}
	// The file of an older release.
	if err := os.WriteFile(filepath.Join(r.dir, counterFile), []byte(`{"lan2":{"RxBytes":7}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	r.restart(t)
	if r.a.counterBase["lan2"].RxBytes != 7 {
		t.Fatalf("%v", r.a.counterBase)
	}
}

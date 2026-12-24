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
)

const board = "system_cfg_us24pro2_udm.txt"

// restart is the agent started again: its state from the files, on the same switch.
func (r *rig) restart(t *testing.T) {
	t.Helper()
	st, err := LoadState(r.dir)
	if err != nil {
		t.Fatal(err)
	}
	a, err := New(r.a.cfg, firstBoard(), allFeatures, r.host, r.a.tel, r.lldp, st, log.New(r.logs, "", 0))
	if err != nil {
		t.Fatal(err)
	}
	a.now, a.synced, a.Loops = r.a.now, r.a.synced, r.a.Loops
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
	r.a.synced = func() bool { return false } // a switch has no clock of its own
	real := r.now
	reboot := plainAt(real, `"_type":"reboot"`)
	r.now = real.Add(-30 * 24 * time.Hour)
	if why := r.a.replayed(reboot, siteKey); why != "" {
		t.Fatal(why)
	}
	for range 3 {
		if r.a.replayed(reboot, siteKey) == "" {
			t.Fatal("played back with the clock behind")
		}
		r.restart(t)
	}
	if b, _ := os.ReadFile(filepath.Join(r.dir, markFile)); strings.Contains(string(b), siteKey) || len(b) == 0 {
		t.Fatalf("mark file: %q", b)
	}
	if why := r.a.replayed(plainAt(real.Add(time.Millisecond), `"_type":"reboot"`), siteKey); why != "" {
		t.Fatal("a newer one is refused:", why)
	}
	if why := r.a.replayed(plainAt(real, `"_type":"cmd"`), strings.Repeat("ab", 16)); why != "" {
		t.Fatal("the mark outlived a new adoption:", why)
	}
	if r.a.replayed(reboot, inform.DefaultKey) != "" {
		t.Fatal("checked on the default key")
	}
}

// A controller whose clock was wrong is heard again once it is right, but only by a switch that knows the time.
func TestAControllersClockSetRight(t *testing.T) {
	r := newRig(t, true, true)
	r.a.synced = func() bool { return false }
	r.a.replayed(plainAt(r.now.Add(9000*time.Hour), `"_type":"cmd"`), siteKey)
	right := plainAt(r.now, `"_type":"cmd"`)
	if r.a.replayed(right, siteKey) == "" {
		t.Fatal("taken without knowing the time")
	}
	r.a.synced = func() bool { return true }
	if r.a.replayed(plainAt(r.now.Add(-time.Hour), `"_type":"cmd"`), siteKey) == "" {
		t.Fatal("an old one is taken")
	}
	if why := r.a.replayed(right, siteKey); why != "" {
		t.Fatal(why)
	}
	if r.a.replayed(right, siteKey) == "" {
		t.Fatal("taken twice")
	}
}

// A config that comes back with every answer is written to flash once.
func TestTheSameConfigIsNotWrittenAgain(t *testing.T) {
	r := newRig(t, true, true)
	path := filepath.Join(r.dir, markFile)
	cfg := `"_type":"setparam","system_cfg":"x"`
	r.a.replayed(plainAt(r.now, cfg), siteKey)
	first, _ := os.ReadFile(path)
	for i := range 5 {
		if why := r.a.replayed(plainAt(r.now.Add(time.Duration(i+1)*time.Second), cfg), siteKey); why != "" {
			t.Fatal(why)
		}
	}
	if b, _ := os.ReadFile(path); string(b) != string(first) {
		t.Fatal("written again")
	}
	r.a.replayed(plainAt(r.now.Add(time.Minute), `"_type":"reboot"`), siteKey)
	if b, _ := os.ReadFile(path); string(b) == string(first) {
		t.Fatal("a command is not written")
	}
}

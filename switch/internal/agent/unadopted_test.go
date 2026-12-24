package agent

import (
	"encoding/json"
	"testing"

	"oddparts.dev/unifi-emu/inform"
)

// Before adoption an answer is sealed with the public default key: only one that adopts is acted on.
func TestUnadoptedIgnoresWhatDoesNotAdopt(t *testing.T) {
	cfg := fixture(t, "system_cfg_us24pro2_udm.txt")
	bad := push("evil", cfg)
	bad["mgmt_cfg"] = "mgmt.servers.1.url=http://198.51.100.7:8080/inform\ncfgversion=evil\n"
	bad["blocked_sta"] = "02:00:00:00:00:99"
	for name, answer := range map[string]map[string]any{
		"config":      bad,
		"default key": {"_type": "setparam", "mgmt_cfg": "authkey=" + inform.DefaultKey + "\n", "system_cfg": cfg},
		"two keys":    {"_type": "setparam", "mgmt_cfg": "authkey=" + siteKey + "\nauthkey=\n", "system_cfg": cfg},
		"set-adopt":   {"_type": "cmd", "cmd": "set-adopt", "key": siteKey, "uri": "http://198.51.100.7:8080/inform"},
		"power-cycle": {"_type": "cmd", "cmd": "power-cycle", "port": 1},
		"reboot":      {"_type": "reboot"},
		"upgrade":     {"_type": "upgrade", "version": "9.9.9"},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, true, false)
			before := r.a.session.State()
			r.ctl.queue(answer)
			r.cycle(t)
			r.cycle(t)
			st := r.a.session.State()
			if st.Adopted || st.Key != before.Key || st.InformURL != before.InformURL || st.PendingSystemCfg != "" ||
				st.SystemCfg != "" || len(st.BlockedSTA) != 0 || st.Firmware != before.Firmware {
				t.Fatalf("state changed: %+v", st)
			}
			if len(r.host.batches) != 0 || r.host.reloads != 0 {
				t.Fatal("the switch was changed")
			}
			r.logged(t, "answer ignored: this device is not adopted")
		})
	}
}

// A push an earlier version kept while not adopted is not applied after an upgrade.
func TestUnadoptedDoesNotApplyAKeptPush(t *testing.T) {
	r := newRig(t, true, false)
	b := push("evil", fixture(t, "system_cfg_us24pro2_udm.txt"))
	raw, _ := json.Marshal(b)
	r.a.session.Apply(r.now, raw)
	if _, _, ok := r.a.session.Pending(); !ok {
		t.Fatal("nothing pending: the test tests nothing")
	}
	r.cycle(t)
	if len(r.host.batches) != 0 {
		t.Fatal("the switch was changed")
	}
}

// While the agent applies, nobody can adopt it: not at its first start, nor after a Forget. In a dry run it is adopted.
func TestAdoptionIsRefusedWhileApplying(t *testing.T) {
	adoption := func(r *rig) map[string]any {
		a := push("evil", fixture(t, "system_cfg_us24pro2_udm.txt"))
		a["mgmt_cfg"] = "authkey=" + siteKey + "\nmgmt.servers.1.url=http://198.51.100.7:8080/inform\ncfgversion=evil\n"
		a["blocked_sta"] = "02:00:00:00:00:99"
		return a
	}
	refused := func(t *testing.T, r *rig) {
		t.Helper()
		before, batches, reloads := r.a.session.State(), len(r.host.batches), r.host.reloads
		r.ctl.queue(adoption(r))
		if wait := r.cycle(t); wait != pendingWait {
			t.Fatalf("next inform in %s", wait)
		}
		r.cycle(t)
		st := r.a.session.State()
		if st.Adopted || st.Key != before.Key || st.InformURL != before.InformURL || st.PendingSystemCfg != "" ||
			st.CfgVersion != before.CfgVersion || len(st.BlockedSTA) != 0 {
			t.Fatalf("state changed: %+v", st)
		}
		if len(r.host.batches) != batches || r.host.reloads != reloads {
			t.Fatal("the switch was changed")
		}
		r.logged(t, "ADOPTION REFUSED: apply is 1")
	}
	t.Run("first start", func(t *testing.T) { refused(t, newRig(t, true, false)) })
	t.Run("after a Forget", func(t *testing.T) {
		r := newRig(t, true, true)
		r.ctl.queue(map[string]any{"_type": "setdefault", "_key": inform.DefaultKey})
		r.cycle(t)
		if r.a.session.Adopted() {
			t.Fatal("not forgotten: the test tests nothing")
		}
		r.logged(t, "apply is 1: set it to 0")
		refused(t, r)
	})
	t.Run("dry run", func(t *testing.T) {
		r := newRig(t, false, false)
		a := adoption(r)
		a["_key"] = siteKey
		r.ctl.queue(a)
		r.cycle(t)
		if !r.a.session.Adopted() {
			t.Fatal("refused in a dry run")
		}
	})
}

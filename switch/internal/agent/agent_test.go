package agent

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"oddparts.dev/unifi-emu/inform"

	"github.com/wmcparla/dragoman/switch/internal/config"
	"github.com/wmcparla/dragoman/switch/internal/exchange"
	"github.com/wmcparla/dragoman/switch/internal/lldp"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
	"github.com/wmcparla/dragoman/switch/internal/ucisim"
)

const (
	testMAC = "02:00:00:00:00:01"
	siteKey = "0123456789abcdef0123456789abcdef"
)

// fakeHost is uci and the init scripts, modelled: a committed config, what a batch has staged, and a count of
// reloads. ReadNetwork and WriteNetwork take the file as `uci show` text.
type fakeHost struct {
	committed, staged   string
	batches             []string
	commits, reverts    int
	reloads, writes     int
	restarts            int
	failBatch, byOthers bool
	tc                  []string          // tc calls, arguments joined
	roots               map[string]string // netdev: its root qdisc, if not the plain one
	refuse              string            // filters with this in them are refused
	aliases             map[string]string
	aliasWrites         int
	locks               map[string]bool
	statics             map[string]bool // netdev|mac|vlan
	security            []string        // calls
	refuseStatic        bool
	edges               []string
	nft                 []string // scripts loaded
	table, failNFT      bool
	order               *[]string    // nft and tc calls in the order they came, if set
	netifd              *netifdModel // nil: a reload moves no port
	failWrite           func(text string) bool
	configsHost
}

func (h *fakeHost) SetAlias(dev, alias string) error {
	if h.aliases == nil {
		h.aliases = map[string]string{}
	}
	h.aliases[dev] = alias
	h.aliasWrites++
	return nil
}

func (h *fakeHost) did(what string) {
	if h.order != nil {
		*h.order = append(*h.order, what)
	}
}

func (h *fakeHost) ShowNetwork() (string, error) { return h.committed, nil }

func (h *fakeHost) Batch(batch string) error {
	h.batches = append(h.batches, batch)
	if h.failBatch {
		return fmt.Errorf("uci: Parse error")
	}
	batch, err := h.batchOthers(batch)
	if err != nil {
		return err
	}
	n, err := ucisim.Parse(h.committed)
	if err != nil {
		return err
	}
	if err := n.Batch(batch); err != nil {
		return err
	}
	h.staged = n.Show()
	return nil
}

func (h *fakeHost) Commit() error {
	h.commits++
	h.committed, h.staged = h.staged, ""
	return nil
}

func (h *fakeHost) Revert() error         { h.reverts++; h.staged = ""; return nil }
func (h *fakeHost) Staged() (bool, error) { return h.byOthers, nil }
func (h *fakeHost) ReloadNetwork() error {
	h.reloads++
	if h.netifd != nil {
		h.netifd.reload(h.committed)
	}
	return nil
}
func (h *fakeHost) RestartNetwork() error {
	h.restarts++
	if h.netifd != nil {
		h.netifd.restart(h.committed)
	}
	return nil
}
func (h *fakeHost) ReadNetwork() ([]byte, error) { return []byte(h.committed), nil }
func (h *fakeHost) WriteNetwork(b []byte) error {
	h.writes++
	if h.failWrite != nil && h.failWrite(string(b)) {
		return syscall.ENOSPC
	}
	h.committed = string(b)
	return nil
}
func (h *fakeHost) Reboot() error { return nil }

// controller is a UniFi controller as far as the agent can tell: it reads each inform with the key it expects and
// answers from a queue (a noop when it is empty).
type controller struct {
	t       *testing.T
	mu      sync.Mutex
	key     string
	status  int // when not 0, every inform gets this status and no body
	answers []map[string]any
	informs []map[string]any
	clock   int64
}

func (c *controller) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	c.mu.Lock()
	defer c.mu.Unlock()
	body, _ := io.ReadAll(r.Body)
	pkt, err := inform.Decode(body, c.key)
	if err != nil {
		c.t.Errorf("controller: inform not readable with %s: %v", c.key, err)
		w.WriteHeader(400)
		return
	}
	var payload map[string]any
	if err := json.Unmarshal(pkt.Payload, &payload); err != nil {
		c.t.Errorf("controller: payload: %v", err)
	}
	c.informs = append(c.informs, payload)
	if c.status != 0 {
		w.WriteHeader(c.status)
		return
	}
	answer := map[string]any{"_type": "noop", "interval": 28}
	if len(c.answers) > 0 {
		answer, c.answers = c.answers[0], c.answers[1:]
	}
	if answer["_type"] != "noop" {
		c.clock += 1000
		answer["server_time_in_utc"] = 1797866073000 + c.clock
	}
	b, _ := json.Marshal(answer)
	enc, err := (&inform.Packet{MAC: pkt.MAC, Payload: b}).EncodeGCM(c.key)
	if err != nil {
		c.t.Error(err)
	}
	if answer["_key"] != nil { // the key the reply is sealed with changes after this answer
		c.key = answer["_key"].(string)
	}
	_, _ = w.Write(enc)
}

func (c *controller) last() map[string]any {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.informs[len(c.informs)-1]
}

func (c *controller) queue(answers ...map[string]any) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.answers = append(c.answers, answers...)
}

func (c *controller) setStatus(s int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.status = s
}

type rig struct {
	a    *Agent
	host *fakeHost
	ctl  *controller
	logs *bytes.Buffer
	now  time.Time
	dir  string
	lldp *fakeLLDP
}

// fakeLLDP is a fixed neighbour table.
type fakeLLDP struct{ heard []lldp.Heard }

func (f *fakeLLDP) Neighbours() []lldp.Heard { return f.heard }

func handmadeShow(t *testing.T) string {
	b, err := os.ReadFile("../openwrt/testdata/uci-show-handmade.txt")
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func fixture(t *testing.T, name string, extra ...string) string {
	b, err := os.ReadFile(filepath.Join("../../../tests/fixtures", name))
	if err != nil {
		t.Fatal(err)
	}
	return string(b) + strings.Join(extra, "\n") + "\n"
}

// newRig starts an agent against a fake controller. adopted starts it on siteKey with cfgversion "old".
func newRig(t *testing.T, apply, adopted bool) *rig {
	t.Helper()
	return newRigAs(t, "US24PRO", apply, adopted)
}

// newRigAs is newRig posing as another model.
func newRigAs(t *testing.T, model string, apply, adopted bool) *rig {
	t.Helper()
	ctl := &controller{t: t, key: inform.DefaultKey}
	srv := httptest.NewServer(ctl)
	t.Cleanup(srv.Close)
	r := &rig{host: &fakeHost{committed: handmadeShow(t)}, ctl: ctl, logs: &bytes.Buffer{}, lldp: &fakeLLDP{},
		now: time.Unix(1797866073, 0), dir: t.TempDir()}
	cfg := config.Config{InformURL: srv.URL + "/inform", MAC: testMAC, Model: model, ModelDisplay: "USW-Pro-24-PoE",
		Version: "8.0.8.17876", Hostname: "sw", Uplink: "lan24", Apply: apply, Rollback: 90, L3Offload: true, StateDir: r.dir}
	var st *inform.SessionState
	if adopted {
		ctl.key = siteKey
		st = &inform.SessionState{Key: siteKey, Adopted: true, CfgVersion: "old", InformURL: cfg.InformURL}
	}
	a, err := New(cfg, firstBoard(), allFeatures, r.host, telemetryTree(t), r.lldp, st, log.New(r.logs, "", 0))
	if err != nil {
		t.Fatal(err)
	}
	a.now = func() time.Time { return r.now }
	r.a = a
	return r
}

// telemetryTree is a switch with every port down and nothing learned.
func telemetryTree(t *testing.T) telemetry.Reader {
	t.Helper()
	root := t.TempDir()
	files := map[string]string{
		"proc/net/dev": "Inter-|   Receive\n face |bytes\n",
		"proc/uptime":  "100.00 100.00\n",
		"proc/loadavg": "0.00 0.00 0.00 1/80 1\n",
		"proc/meminfo": "MemTotal: 506064 kB\nMemAvailable: 433512 kB\n",
		"proc/stat":    "cpu  1 0 1 100 0 0 0 0 0 0\n",
		"sys/class/net/switch/brif/lan24/port_no": "0x18\n",
		"sys/class/net/lan24/ifindex":             "4\n",
	}
	for name, text := range files {
		p := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(text), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	// Nothing learned: never the test machine's own bridges.
	return telemetry.Reader{Root: root, Bridge: "switch", NeighDump: func() ([]byte, error) { return nil, nil },
		ModuleEEPROM: func(string) ([]byte, error) { return nil, syscall.ENODEV }}
}

func (r *rig) cycle(t *testing.T) time.Duration {
	t.Helper()
	return r.a.cycle(t.Context())
}

func (r *rig) logged(t *testing.T, text string) {
	t.Helper()
	if !strings.Contains(r.logs.String(), text) {
		t.Fatalf("log has no %q:\n%s", text, r.logs.String())
	}
}

func push(version, cfg string) map[string]any {
	return map[string]any{"_type": "setparam", "cfgversion": version, "mgmt_cfg": "cfgversion=" + version + "\n",
		"system_cfg": cfg}
}

func TestUnknownModelIsLogged(t *testing.T) {
	const warning = "is not a UniFi model code"
	newRigAs(t, "US 8 PoE 150W", false, false).logged(t, `model "US 8 PoE 150W" `+warning)
	for _, r := range []*rig{newRig(t, false, false), newRigAs(t, "US 8 PoE 150W", false, true)} { // a known code; adopted already
		if strings.Contains(r.logs.String(), warning) {
			t.Errorf("warned:\n%s", r.logs.String())
		}
	}
}

func TestPendingThenAdoptedOverInform(t *testing.T) {
	r := newRig(t, false, false)
	r.ctl.setStatus(404)
	if wait := r.cycle(t); wait != pendingWait {
		t.Fatal(wait)
	}
	if r.ctl.last()["default"] != true {
		t.Fatal("a pending device does not report default")
	}
	r.ctl.setStatus(0)
	r.ctl.queue(map[string]any{"_type": "setparam", "mgmt_cfg": "authkey=" + siteKey + "\ncfgversion=c1\nuse_aes_gcm=true\n",
		"_key": siteKey})
	r.cycle(t)
	if !r.a.session.Adopted() || r.a.session.AuthKey() != siteKey {
		t.Fatal("not adopted")
	}
	fi, err := os.Stat(filepath.Join(r.dir, exchange.StateFile))
	if err != nil || fi.Mode().Perm() != 0o600 {
		t.Fatalf("state file: %v %v", fi, err)
	}
	r.cycle(t)
	p := r.ctl.last()
	if r.a.session.AuthKey() != siteKey || p["x_authkey"] != nil || p["cfgversion"] != "c1" || p["port_table"] == nil {
		t.Fatalf("adopted inform: sends its key %v, cfgversion %v", p["x_authkey"] != nil, p["cfgversion"])
	}
	// A noop changes nothing in the state, and nothing is written.
	before, _ := os.ReadFile(filepath.Join(r.dir, exchange.StateFile))
	os.Chtimes(filepath.Join(r.dir, exchange.StateFile), time.Unix(0, 0), time.Unix(0, 0))
	r.cycle(t)
	fi, _ = os.Stat(filepath.Join(r.dir, exchange.StateFile))
	after, _ := os.ReadFile(filepath.Join(r.dir, exchange.StateFile))
	if !fi.ModTime().Equal(time.Unix(0, 0)) || !bytes.Equal(before, after) {
		t.Fatal("the state file was written without a change")
	}
}

func TestDryRunLogsTheBatchAndReportsNothing(t *testing.T) {
	r := newRig(t, false, true)
	r.ctl.queue(push("c2", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t) // the push arrives
	r.ctl.queue(push("c2", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t) // dry run, and the controller sends it again
	r.cycle(t)
	r.logged(t, "dry run: config c2 would run this uci batch")
	r.logged(t, "  delete network.switch\n")
	r.logged(t, "  set network.unifi_switch.macaddr='02:00:00:00:00:01'\n")
	if strings.Count(r.logs.String(), "would run this uci batch") != 1 {
		t.Fatal("the batch was logged more than once")
	}
	if len(r.host.batches) != 0 || r.host.reloads != 0 {
		t.Fatal("a dry run changed the switch")
	}
	if r.ctl.last()["cfgversion"] != "old" {
		t.Fatalf("dry run reported %v", r.ctl.last()["cfgversion"])
	}
}

func TestApplyThenConfirm(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(push("c3", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t) // received
	r.cycle(t) // applied, on probation; this inform comes too soon after the reload to count
	if len(r.host.batches) != 1 || r.host.commits != 1 || r.host.reloads != 1 || r.a.probation == nil {
		t.Fatalf("batches %d commits %d reloads %d", len(r.host.batches), r.host.commits, r.host.reloads)
	}
	if _, err := os.Stat(filepath.Join(r.dir, journalFile)); err != nil {
		t.Fatal("no rollback copy while on probation")
	}
	if r.ctl.last()["cfgversion"] != "old" {
		t.Fatal("reported before the probation ended")
	}
	r.now = r.now.Add(settle)
	r.cycle(t) // answered after the settle time: confirmed
	r.cycle(t)
	if r.a.probation != nil || r.ctl.last()["cfgversion"] != "c3" {
		t.Fatalf("not confirmed: %v", r.ctl.last()["cfgversion"])
	}
	if _, err := os.Stat(filepath.Join(r.dir, journalFile)); err == nil {
		t.Fatal("the rollback copy stayed")
	}
	sh, _ := openwrt.ParseShow(r.host.committed)
	if sh.Sections["switch"] != nil || sh.Sections["unifi_switch"].Get("macaddr") != testMAC ||
		sh.Sections["lan"].Get("device") != "switch.1" {
		t.Fatal(r.host.committed)
	}
	r.now = r.now.Add(time.Hour)
	r.cycle(t)
	if len(r.host.batches) != 1 {
		t.Fatal("applied again with nothing changed")
	}
	r.logged(t, "config c3 applied: the controller answered after the reload")
}

func TestRollbackWhenTheControllerIsGone(t *testing.T) {
	r := newRig(t, true, true)
	before := r.host.committed
	r.ctl.queue(push("c4", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t)
	r.ctl.setStatus(503)
	r.cycle(t) // applied
	r.now = r.now.Add(89 * time.Second)
	r.cycle(t)
	if r.host.writes != 0 {
		t.Fatal("rolled back early")
	}
	r.now = r.now.Add(2 * time.Second)
	r.cycle(t)
	if r.host.committed != before || r.host.reloads != 2 || r.a.probation != nil {
		t.Fatalf("not rolled back: reloads %d", r.host.reloads)
	}
	r.logged(t, `ROLLBACK of config "c4": no answer from the controller within 90 s of the reload`)
	r.ctl.setStatus(0)
	r.ctl.queue(push("c4", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t)
	r.cycle(t)
	if len(r.host.batches) != 1 || r.ctl.last()["cfgversion"] != "old" {
		t.Fatal("the rolled-back config was tried again or reported")
	}
}

func TestARestartOnProbationStillRollsBack(t *testing.T) {
	r := newRig(t, true, true)
	before := r.host.committed
	r.ctl.queue(push("c5", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t)
	r.ctl.setStatus(503)
	r.cycle(t)
	// The agent restarts (the old one is simply dropped) with the journal on disk.
	st := r.a.session.State()
	a, err := New(r.a.cfg, r.a.layout, r.a.features, r.host, r.a.tel, r.lldp, &st, log.New(r.logs, "", 0))
	if err != nil {
		t.Fatal(err)
	}
	a.now = func() time.Time { return r.now }
	r.a = a
	r.logged(t, `config "c5" was on probation when the agent stopped`)
	r.cycle(t) // the rollback time counts from here
	r.now = r.now.Add(91 * time.Second)
	r.cycle(t)
	if r.host.committed != before {
		t.Fatal("not rolled back after the restart")
	}
}

func TestAConfigThatCutsTheManagementPathIsRefused(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(push("c6", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.vlan.1.port.24.mode=exclude")))
	r.cycle(t)
	r.cycle(t)
	r.cycle(t)
	if len(r.host.batches) != 0 {
		t.Fatal("applied")
	}
	r.logged(t, "CONFIG c6 REFUSED: the config leaves the uplink port lan24 out of VLAN 1, the management VLAN")
	if strings.Count(r.logs.String(), "REFUSED") != 1 {
		t.Fatal("refused more than once")
	}
}

func TestAFailedBatchIsRevertedAndRefused(t *testing.T) {
	r := newRig(t, true, true)
	r.host.failBatch = true
	before := r.host.committed
	r.ctl.queue(push("c7", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t)
	r.cycle(t)
	if r.host.reverts != 1 || r.host.commits != 0 || r.host.reloads != 0 || r.host.committed != before {
		t.Fatalf("reverts %d commits %d reloads %d", r.host.reverts, r.host.commits, r.host.reloads)
	}
	r.logged(t, "CONFIG c7 REFUSED: uci batch failed")
}

func TestDriftIsReappliedAtMostEveryTenMinutes(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(push("c8", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t)
	r.cycle(t)
	r.now = r.now.Add(settle)
	r.cycle(t)
	touch := func() {
		r.host.committed = strings.Replace(r.host.committed, "network.unifi_lan3.enabled='1'", "network.unifi_lan3.enabled='0'", 1)
	}
	touch()
	r.cycle(t) // drift: re-applied
	if len(r.host.batches) != 2 || !strings.Contains(r.host.batches[1], "set network.unifi_lan3.enabled='1'") {
		t.Fatalf("drift not re-applied: %d batches", len(r.host.batches))
	}
	r.now = r.now.Add(settle)
	r.cycle(t) // confirmed
	if !strings.Contains(r.host.committed, "network.unifi_lan3.enabled='1'") || r.a.probation != nil {
		t.Fatal("the re-apply did not restore the config")
	}
	touch()
	r.now = r.now.Add(time.Minute)
	r.cycle(t)
	if len(r.host.batches) != 2 {
		t.Fatal("re-applied twice within ten minutes")
	}
	r.logged(t, "drift: the switch's config differs from the applied config c8 (unifi_lan3)")
	r.now = r.now.Add(driftEvery)
	r.cycle(t)
	if len(r.host.batches) != 3 {
		t.Fatal("not re-applied after ten minutes")
	}
}

func TestAReplayedAnswerIsIgnored(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(push("c9", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t)
	r.ctl.mu.Lock()
	r.ctl.clock -= 5000 // the next answer carries an older time
	r.ctl.mu.Unlock()
	r.ctl.queue(map[string]any{"_type": "setdefault"})
	r.cycle(t)
	if !r.a.session.Adopted() {
		t.Fatal("a played-back setdefault was taken")
	}
	r.logged(t, `answer ignored: "setdefault" answer of 2026-12-21 15:14:30 UTC not newer than the last one, of 2026-12-21 15:14:34 UTC`)
}

// TCShow knows the ports' root qdisc.
func (h *fakeHost) TCShow(args ...string) (string, error) {
	return "qdisc noqueue 0: dev x root refcnt 2 \n" + h.roots[args[3]], nil
}

func (h *fakeHost) TC(args ...string) error {
	h.did(strings.Join(args, " "))
	h.tc = append(h.tc, strings.Join(args, " "))
	switch {
	case args[0] == "qdisc" && args[1] == "replace":
		if h.roots == nil {
			h.roots = map[string]string{}
		}
		h.roots[args[3]] = "qdisc ets 5d1: root refcnt 2 offloaded bands 8 strict 8 \n"
		return nil
	case args[0] == "qdisc" && args[1] == "del" && args[4] == "root":
		delete(h.roots, args[3])
		return nil
	}
	if strings.HasPrefix(strings.Join(args, " "), "qdisc del") {
		return fmt.Errorf("tc: Cannot delete qdisc with handle of zero")
	}
	if h.refuse != "" && args[0] == "filter" && strings.Contains(strings.Join(args, " "), h.refuse) {
		return fmt.Errorf("RTNETLINK answers: Not supported")
	}
	return nil
}

func countPrefix(calls []string, prefix string) int {
	n := 0
	for _, c := range calls {
		if strings.HasPrefix(c, prefix) {
			n++
		}
	}
	return n
}

func TestTCRulesFollowTheConfig(t *testing.T) {
	r := newRig(t, true, true)
	storm := fixture(t, "system_cfg_us24pro2_udm.txt", "switch.dhcp_snoop.status=disabled", "switch.port.13.stormctrl.status=enabled", "switch.port.13.stormctrl.bcast=100")
	r.ctl.queue(push("c1", storm))
	r.cycle(t)
	r.cycle(t) // applied, on probation
	// The first sync clears every port, then puts the rule on.
	if n := countPrefix(r.host.tc, "qdisc del dev "); n != 26 {
		t.Fatalf("%d qdisc deletes: %q", n, r.host.tc)
	}
	want := "filter add dev lan13 ingress pref 49003 flower skip_sw dst_mac ff:ff:ff:ff:ff:ff action police pkts_rate 100 pkts_burst 100 conform-exceed drop"
	if !slices.Contains(r.host.tc, "qdisc add dev lan13 clsact") || !slices.Contains(r.host.tc, want) {
		t.Fatalf("%q", r.host.tc)
	}
	r.now = r.now.Add(settle)
	r.cycle(t) // confirmed
	calls := len(r.host.tc)
	r.now = r.now.Add(time.Hour)
	r.cycle(t)
	if len(r.host.tc) != calls {
		t.Fatalf("tc ran again with nothing changed: %q", r.host.tc[calls:])
	}
	// The next config drops the rule: only that port is touched.
	r.ctl.queue(push("c2", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.dhcp_snoop.status=disabled")))
	r.cycle(t)
	r.cycle(t)
	if got := r.host.tc[calls:]; !slices.Equal(got, []string{"qdisc del dev lan13 clsact"}) {
		t.Fatalf("%q", got)
	}
}

func TestRollbackPutsTheOldTCRulesBack(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(push("c1", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.dhcp_snoop.status=disabled")))
	r.cycle(t)
	r.cycle(t)
	r.now = r.now.Add(settle)
	r.cycle(t) // c1 confirmed, no rules
	r.ctl.queue(push("c2", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.dhcp_snoop.status=disabled", "switch.port.11.opmode=mirror", "switch.port.11.mirror_port=12")))
	r.cycle(t)
	r.ctl.setStatus(503)
	r.cycle(t) // applied with the mirror
	if countPrefix(r.host.tc, "filter add dev lan12") != 2 {
		t.Fatalf("mirror not added: %q", r.host.tc)
	}
	calls := len(r.host.tc)
	r.now = r.now.Add(91 * time.Second)
	r.cycle(t) // rolled back
	if got := r.host.tc[calls:]; !slices.Equal(got, []string{"qdisc del dev lan12 clsact"}) {
		t.Fatalf("after the rollback: %q", got)
	}
}

func TestPortNamesBecomeAliases(t *testing.T) {
	r := newRig(t, true, true)
	r.ctl.queue(push("c1", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.port.1.name=Desk PC")))
	r.cycle(t)
	r.cycle(t)
	if r.host.aliasWrites != 26 || r.host.aliases["lan1"] != "Desk PC" || r.host.aliases["lan2"] != "Port 2" {
		t.Fatalf("writes %d aliases %v", r.host.aliasWrites, r.host.aliases)
	}
	r.now = r.now.Add(settle)
	r.cycle(t)
	r.ctl.queue(push("c2", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.port.1.name=Laptop")))
	r.cycle(t)
	r.cycle(t)
	if r.host.aliasWrites != 27 || r.host.aliases["lan1"] != "Laptop" {
		t.Fatalf("writes %d aliases %v", r.host.aliasWrites, r.host.aliases)
	}
}

func TestResetStats(t *testing.T) {
	r := newRig(t, false, true)
	dev := func(rx int) string {
		return fmt.Sprintf("Inter-|\n face |\n  lan1: %d 10 1 2 0 0 0 3 2000 20 4 5 0 0 0 0\n  lan2: 500 5 0 0 0 0 0 0 600 6 0 0 0 0 0 0\n", rx)
	}
	writeTree(t, r.a.tel.Root, map[string]string{"proc/net/dev": dev(1000)})
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "clear-counters", "port": 1, "server_time_in_utc": "9999999999999"})
	r.cycle(t)
	r.logged(t, "reset stats of port 1")
	writeTree(t, r.a.tel.Root, map[string]string{"proc/net/dev": dev(1500)})
	ports := payload(t, r)["port_table"].([]any)
	p1, p2 := ports[0].(map[string]any), ports[1].(map[string]any)
	if p1["rx_bytes"] != 500.0 || p1["tx_bytes"] != 0.0 || p2["rx_bytes"] != 500.0 {
		t.Fatalf("port 1 rx %v tx %v, port 2 rx %v", p1["rx_bytes"], p1["tx_bytes"], p2["rx_bytes"])
	}
	// The baseline outlives a restart of the agent.
	base, err := loadCounterBase(r.dir, "")
	if err != nil || base["lan1"].RxBytes != 1000 {
		t.Fatalf("saved %v %v", base, err)
	}
	// Counters below the baseline: the switch restarted, the baseline goes.
	writeTree(t, r.a.tel.Root, map[string]string{"proc/net/dev": dev(200)})
	if p1 := payload(t, r)["port_table"].([]any)[0].(map[string]any); p1["rx_bytes"] != 200.0 {
		t.Fatalf("after a reboot rx %v", p1["rx_bytes"])
	}
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "clear-all-counters", "server_time_in_utc": "9999999999998"})
	r.cycle(t)
	r.logged(t, "reset stats of every port")
	if strings.Contains(r.logs.String(), "not supported") {
		t.Error("a reset logged as not supported")
	}
}

type fakeLoops struct {
	watched   []string
	guarded   []string
	down      map[string]int
	recovered []string
}

func (f *fakeLoops) Watch(p, b []string)  { f.watched, f.guarded = p, b }
func (f *fakeLoops) Down() map[string]int { return f.down }
func (f *fakeLoops) Recover(dev string) bool {
	f.recovered = append(f.recovered, dev)
	return f.down[dev] != 0
}

type fakeMED struct{ med map[string]lldp.MED }

func (f *fakeMED) SetMED(m map[string]lldp.MED) { f.med = m }

func TestBlockedClients(t *testing.T) {
	r := newRig(t, true, true)
	cfg := push("c1", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.dhcp_snoop.status=disabled"))
	cfg["blocked_sta"] = "02:00:00:00:00:aa"
	r.ctl.queue(cfg)
	r.cycle(t)
	r.cycle(t)
	r.now = r.now.Add(settle)
	r.cycle(t) // confirmed
	rule := func(dev, mac string) string {
		return "filter add dev " + dev + " ingress pref 48002 flower skip_sw src_mac " + mac + " action drop"
	}
	if !slices.Contains(r.host.tc, rule("lan1", "02:00:00:00:00:aa")) || countPrefix(r.host.tc, "filter add") != 25 ||
		countPrefix(r.host.tc, "filter add dev lan24") != 0 {
		t.Fatalf("%q", r.host.tc)
	}
	calls := len(r.host.tc)
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "block-sta", "mac": "02:00:00:00:00:bb"})
	if wait := r.cycle(t); wait != time.Second {
		t.Fatalf("the block waits %s", wait)
	}
	r.cycle(t)
	if got := r.host.tc[calls:]; !slices.Contains(got, rule("lan1", "02:00:00:00:00:bb")) || countPrefix(got, "filter add") != 50 {
		t.Fatalf("%q", got)
	}
	calls = len(r.host.tc)
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "unblock-sta", "mac": "02:00:00:00:00:aa"},
		map[string]any{"_type": "cmd", "cmd": "unblock-sta", "mac": "02:00:00:00:00:bb"})
	r.cycle(t)
	r.cycle(t)
	r.cycle(t)
	if got := r.host.tc[calls:]; got[len(got)-1] != "qdisc del dev lan26 clsact" {
		t.Fatalf("%q", got)
	}
}

func TestLoopProtectionAndVoice(t *testing.T) {
	r := newRig(t, true, true)
	loops, med := &fakeLoops{down: map[string]int{"lan5": 1, "lan7": 2}}, &fakeMED{}
	r.a.Loops, r.a.MED = loops, med
	r.ctl.queue(push("c1", fixture(t, "system_cfg_us24pro2_udm.txt", "switch.port.5.keepalive=enabled",
		"switch.port.6.lldpmed.opmode=disabled", "switch.port.7.stp.bpdu_guard=enabled",
		"switch.port.24.stp.bpdu_guard=enabled")))
	r.cycle(t)
	r.cycle(t)
	if !slices.Equal(loops.guarded, []string{"lan7", "lan11"}) {
		t.Fatalf("BPDU guard on %v", loops.guarded)
	}
	r.logged(t, "port 24: BPDU guard not possible on an uplink")
	if row := payload(t, r)["port_table"].([]any)[6].(map[string]any); row["error_disabled_reason"] != 2.0 {
		t.Fatalf("port 7 %v", row)
	}
	if !slices.Equal(loops.watched, []string{"lan5"}) {
		t.Fatalf("watched %v", loops.watched)
	}
	if _, on := med.med["lan5"]; !on || len(med.med) == 0 {
		t.Fatalf("LLDP-MED %v", med.med)
	}
	if _, on := med.med["lan6"]; on {
		t.Fatal("LLDP-MED on port 6, where it is off")
	}
	row := payload(t, r)["port_table"].([]any)[4].(map[string]any)
	if row["error_disabled"] != true || row["error_disabled_reason"] != 1.0 || row["enable"] != true {
		t.Fatalf("%v", row)
	}
	if row := payload(t, r)["port_table"].([]any)[5].(map[string]any); row["error_disabled"] != nil {
		t.Fatal("port 6 reported shut")
	}
	r.ctl.queue(map[string]any{"_type": "cmd", "cmd": "port-recovery", "port": 5})
	r.cycle(t)
	if !slices.Equal(loops.recovered, []string{"lan5"}) {
		t.Fatalf("recovered %v", loops.recovered)
	}
}

// A rule the chip refuses is not tried on every inform: that would take the port's other rules off each time.
func TestARefusedRuleIsRetriedSeldom(t *testing.T) {
	r := newRig(t, true, true)
	r.host.refuse = "lan3 ingress"
	r.ctl.queue(push("c1", fixture(t, "system_cfg_us24pro2_udm.txt")))
	r.cycle(t)
	r.cycle(t)
	r.now = r.now.Add(settle)
	r.cycle(t)
	calls := len(r.host.tc)
	r.now = r.now.Add(time.Minute)
	r.cycle(t)
	if len(r.host.tc) != calls {
		t.Fatalf("tried again after a minute: %q", r.host.tc[calls:])
	}
	r.host.refuse = ""
	r.now = r.now.Add(driftEvery)
	r.cycle(t)
	if got := r.host.tc[calls:]; len(got) != 3 || !strings.HasPrefix(got[2], "filter add dev lan3 ") {
		t.Fatalf("%q", got)
	}
}

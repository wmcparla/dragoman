// Package agent is the on-switch agent: it informs the controller as a UniFi switch, reports the switch's ports and
// applies the controller's config to /etc/config/network with a rollback (docs/switch.md).
//
// The inform protocol's state (adoption, keys, cfgversion, commands) is unifi-emu's inform.Session; this package
// does the I/O around it: the HTTP round trip, the switch's readings, and the config apply.
package agent

import (
	"cmp"
	"context"
	"fmt"
	"log"
	"net"
	"strconv"
	"strings"
	"time"

	"oddparts.dev/unifi-emu/inform"

	"github.com/wmcparla/dragoman/switch/internal/config"
	"github.com/wmcparla/dragoman/switch/internal/exchange"
	"github.com/wmcparla/dragoman/switch/internal/identity"
	"github.com/wmcparla/dragoman/switch/internal/lldp"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/poe"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// Waits between informs.
const (
	defaultInterval = 28 * time.Second // what real switches use until the controller says otherwise
	pendingWait     = 10 * time.Second // HTTP 404: not adopted yet
	soonWait        = 2 * time.Second  // after a config push or an adoption, as a real device informs again at once
	probationWait   = 5 * time.Second  // while an applied config waits for the controller's answer
	maxInterval     = 300 * time.Second
	fdbEvery        = 60 * time.Second // MAC table reads: one costs ~2 s of kernel time (telemetry.FDB)
	overheatMargin  = 10               // degrees C below the critical trip point at which the switch reports overheating
	maxBackoff      = 60 * time.Second
	settle          = 10 * time.Second // after the reload, before an answer counts for the probation
	portWait        = 10 * time.Second // for netifd to move ports into or out of a bonding device; it takes well under one
	awayEvery       = 10 * time.Second // port security: the listed addresses are looked for in the bridge
	driftEvery      = 10 * time.Minute // at most one re-apply after drift in this time
)

// Agent is one switch presenting itself to one controller.
type Agent struct {
	Loops  LoopGuard     // loop protection and BPDU guard; nil: none
	Backup BackupGuard   // the backup uplink; nil: none
	MED    MEDSender     // LLDP-MED; nil: none
	PoE    poe.Source    // nil: the switch has no PoE
	Dot1X  Authenticator // 802.1X; nil: none

	cfg      config.Config
	host     Host
	tel      telemetry.Reader
	nb       Neighbours // LLDP; nil: none reported
	session  *inform.Session
	log      *log.Logger
	layout   openwrt.Layout   // the switch's ports
	features openwrt.Features // what the switch does: the rest is neither claimed nor translated
	now      func() time.Time

	portWait time.Duration     // how long ports may take to move on a reload
	interval time.Duration     // the controller's inform interval
	failures int               // informs in a row with no answer, for the back-off
	guard    exchange.Guard    // refuses played-back answers
	logged   map[string]string // the last message of each kind logged once, so repeats stay quiet

	show         openwrt.Show // the switch's network config, read once per inform
	held         string       // a cfgversion that was refused or rolled back: not tried again until another comes
	probation    *probation
	lastDrift    time.Time
	restartedAt  time.Time // a pretended upgrade: uptime counts from here
	cpuBefore    telemetry.CPUTimes
	learned      map[string]time.Time           // MAC table entry -> first seen
	fdb          []telemetry.FDBEntry           // the last MAC table read
	fdbAt        time.Time                      // when it was read
	modules      map[string]telemetry.SFPModule // netdev -> the module in its cage
	modulesAt    time.Time                      // when they were read
	tcApplied    []openwrt.TCRule               // the tc rules on the ports, as the agent last set them
	tcKnown      bool                           // false until the first syncTC: the ports' rules are unknown
	strict       bool                           // the ports serve their queues in order (syncQueues)
	queuesKnown  bool                           // false until the first syncQueues
	tcRefused    map[string]bool                // ports with a rule the chip did not take
	poe          poe.Status                     // this round's PoE readings
	poeCycle     map[string]time.Time           // ports without power for a power cycle, and until when
	poeTries     map[string]int                 // how often in a row a port was asked to switch
	tcAt         time.Time                      // when syncTC last changed something
	secured      map[string]openwrt.Allowed     // the last config's port security; nil before the first
	allowed      map[string]openwrt.Allowed     // the addresses set on each locked port; nil: not known yet
	notAll       map[string]bool                // locked ports with an address that was not taken
	away         map[pinned]bool                // listed addresses heard on another port, where their entry ages out
	awayAt       time.Time                      // when the listed addresses were last looked for
	awayFDBAt    time.Time                      // when the MAC table was last read for them
	dot1x        openwrt.Dot1X                  // the last config's 802.1X
	dot1xOn      bool                           // it is on in that config
	edges        map[string]string              // the ports' edge setting as last sent to ustpd
	edgesAt      time.Time
	aliases      map[string]string // the port names as the agent last set them
	aliasesKnown bool
	routing      bool                          // networks are routed
	guardTable   string                        // the DHCP guard's table as loaded, "" for none
	guardWanted  bool                          // the last rules hand it frames
	guardKnown   bool                          // a table of an earlier run was looked for
	guardAt      time.Time                     // when it was last seen in the kernel
	fenceTried   time.Time                     // when the firewall was last asked to load its rules again
	counterBase  map[string]telemetry.Counters // per port, the counters at its last Reset Stats
}

// Neighbours is the LLDP neighbour table (lldp.Service).
type Neighbours interface {
	Neighbours() []lldp.Heard
}

// LoopGuard is loop protection and BPDU guard (loopguard.Service).
type LoopGuard interface {
	Watch(loop, bpdu []string)
	Down() map[string]int // netdev: error_disabled_reason
	Recover(netdev string) bool
}

// BackupGuard keeps a backup uplink from making a loop (loopguard.Backup).
type BackupGuard interface {
	Watch(enabled bool)
	Down() bool
	Recover() bool
}

// Authenticator is 802.1X (dot1x.Service).
type Authenticator interface {
	Set(d openwrt.Dot1X, release []string)
	Authorized(netdev string) bool
	Users(netdev string) map[string]string // by address
}

// MEDSender takes what each port tells phones (lldp.Service).
type MEDSender interface {
	SetMED(map[string]lldp.MED)
}

// probation is an applied config waiting for proof that the controller can still be reached.
type probation struct {
	cfgversion string            // "" for a re-apply after drift
	network    []byte            // /etc/config/network from before it
	others     map[string]string // the other configs it changed, from before it
	tc         []openwrt.TCRule  // the tc rules from before it
	tcOnly     bool              // the network config did not change
	resumed    bool              // from before the agent was restarted
	halfway    bool              // the network config in place is not one to keep (journal.Halfway)
	settleAt   time.Time
	deadline   time.Time
}

// New makes the agent for a switch with the ports of layout that does features. state is what exchange.LoadState returned (nil for a device never adopted).
func New(cfg config.Config, layout openwrt.Layout, features openwrt.Features, host Host, tel telemetry.Reader,
	nb Neighbours, state *inform.SessionState, logger *log.Logger) (*Agent, error) {
	a := &Agent{cfg: cfg, layout: layout, features: features, host: host, tel: tel, nb: nb, log: logger, now: time.Now,
		portWait: portWait, interval: defaultInterval, logged: map[string]string{}, learned: map[string]time.Time{},
		notAll:   map[string]bool{},
		poeCycle: map[string]time.Time{}, poeTries: map[string]int{}}
	hostname := cfg.Hostname
	if hostname == "" {
		if sys, err := tel.System(); err == nil {
			hostname = sys.Hostname
		}
	}
	ip, _ := a.localAddress(cfg.InformURL)
	desc := descriptor(layout, cfg.MAC, cfg.Model, cfg.ModelDisplay, cfg.Version, hostname, ip, cfg.Uplink)
	a.session = inform.NewSessionWith(desc, cfg.InformURL, a.now(), inform.SessionOptions{
		Payload:         inform.PayloadFunc(a.fill),
		Resume:          state,
		OnChange:        exchange.SaveState(cfg.StateDir),
		DeferCfgVersion: true,
	})
	if u := a.session.InformURL(); u != cfg.InformURL {
		a.log.Printf("informing %s, the URL the controller gave at adoption (%s has %s; delete %s/%s to start over)",
			u, config.Path, cfg.InformURL, cfg.StateDir, exchange.StateFile)
	}
	var err error
	if a.counterBase, err = loadCounterBase(cfg.StateDir, a.bootID()); err != nil {
		a.log.Printf("counter resets not read (%v): totals are reported from the chip's counters", err)
	}
	a.guard = exchange.Guard{Dir: cfg.StateDir, Once: a.logOnce}
	if err = a.guard.Load(); err != nil {
		return nil, err
	}
	j, err := loadJournal(cfg.StateDir)
	if err != nil {
		return nil, err
	}
	if j != nil {
		// Stopped while a config was on probation: it is confirmed by the next answer or rolled back as usual. If that was
		// before the commit, the batch is still staged.
		if err := host.Revert(); err != nil {
			a.log.Printf("uci revert failed: %v", err)
		}
		for _, c := range configNames(j.Others) {
			if err := host.RevertConfig(c); err != nil {
				a.log.Printf("uci revert failed: %v", err)
			}
		}
		if j.Halfway {
			a.log.Printf("config %q was half in place when the agent stopped: rolled back", j.CfgVersion)
		} else {
			a.log.Printf("config %q was on probation when the agent stopped: confirmed by the controller's next answer "+
				"or rolled back in %d s", j.CfgVersion, cfg.Rollback)
		}
		a.probation = &probation{cfgversion: j.CfgVersion, network: []byte(j.Network), others: j.Others, resumed: true, halfway: j.Halfway} // times set by the first cycle
	}
	mode := "dry run: configs are logged, nothing is changed"
	if cfg.Apply {
		mode = fmt.Sprintf("configs are applied, rolled back after %d s without the controller", cfg.Rollback)
	}
	a.log.Printf("device %s (%s) informing %s, adopted=%v; %s", cfg.MAC, cfg.Model, a.session.InformURL(),
		a.session.Adopted(), mode)
	if !a.session.Adopted() && !identity.Known(cfg.Model, cfg.SysID) {
		a.log.Printf("model %q is not a UniFi model code dragoman knows: the controller may not list this switch for adoption. "+
			"Set model to the code (US8P150), not the name (US-8-150W)", cfg.Model)
	}
	if cfg.Apply && !a.session.Adopted() {
		a.log.Printf("not adopted, and apply is 1: an adoption is refused until apply is 0")
	}
	return a, nil
}

// Run informs until ctx ends.
func (a *Agent) Run(ctx context.Context) {
	a.syncDot1X(a.session.State().SystemCfg) // not after the first inform: nobody watches the ports until then
	for {
		wait := a.cycle(ctx)
		t := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			t.Stop()
			a.endPowerCycles(true)
			return
		case <-t.C:
		}
	}
}

// cycle is one round: check the config on probation, apply what is due, inform. It returns the wait before the
// next.
func (a *Agent) cycle(ctx context.Context) time.Duration {
	a.readShow()
	a.endPowerCycles(false)
	a.readPoE()
	if p := a.probation; p != nil && p.deadline.IsZero() {
		p.settleAt, p.deadline = a.now(), a.now().Add(time.Duration(a.cfg.Rollback)*time.Second)
	}
	if p := a.probation; p != nil && p.halfway {
		a.rollback("a link aggregation change was not finished")
	} else if p != nil && a.now().After(p.deadline) {
		a.rollback(fmt.Sprintf("no answer from the controller within %d s of the reload", a.cfg.Rollback))
	}
	if a.probation == nil {
		a.applyDue()
	}
	a.syncSecurity()
	a.syncRouting()
	a.releaseDot1X()
	started := a.now()
	answered, wait := a.inform(ctx)
	if p := a.probation; p != nil {
		if answered && !p.halfway && !started.Before(p.settleAt) {
			a.confirm()
			return soonWait
		}
		return min(wait, probationWait)
	}
	return wait
}

// readShow reads the network config; on failure the last one read stays.
func (a *Agent) readShow() {
	text, err := a.host.ShowNetwork()
	if err == nil {
		var sh openwrt.Show
		if sh, err = openwrt.ParseShow(text); err == nil {
			a.show = sh
			a.logOnce("show", "")
			return
		}
	}
	a.logOnce("show", "network config not read: %v", err)
}

// inform does one round trip. answered says the controller answered (HTTP 200 with a readable answer, or 404 for a
// device it has not adopted); wait is the time to the next inform.
func (a *Agent) inform(ctx context.Context) (bool, time.Duration) {
	now := a.now()
	url := a.session.InformURL()
	if p := config.URLProblem(url); p != "" {
		a.logOnce("url", "the controller's inform URL is not used (%s); informing %s", p, a.cfg.InformURL)
		url = a.cfg.InformURL
	}
	key := a.session.AuthKey()
	hw, _ := net.ParseMAC(a.cfg.MAC)
	sent, err := identity.Wire(a.session.BuildPayload(now))
	if err != nil {
		a.log.Printf("inform not built: %v", err)
		return false, a.backoff()
	}
	pkt := &inform.Packet{Payload: sent}
	copy(pkt.MAC[:], hw)
	enc, err := pkt.EncodeGCM(key)
	if err != nil {
		a.log.Printf("inform not encoded: %v", err)
		return false, a.backoff()
	}
	status, body, err := exchange.Post(ctx, url, enc)
	switch {
	case err != nil:
		if ctx.Err() == nil {
			a.logOnce("inform", "inform to %s failed: %v", url, err)
		}
		return false, a.backoff()
	case status == 404:
		a.failures = 0
		if a.session.Adopted() {
			a.logOnce("inform", "inform: HTTP 404 (the controller does not know this device)")
		} else {
			a.logOnce("inform", "inform: HTTP 404 (pending: adopt it in the controller)")
		}
		return true, pendingWait
	case status != 200:
		a.logOnce("inform", "inform: HTTP %d with %d bytes", status, len(body))
		return false, a.backoff()
	}
	a.failures = 0
	a.logOnce("inform", "inform: HTTP 200")
	if len(body) == 0 {
		return true, a.interval
	}
	plain, err := exchange.DecodeAnswer(body, key)
	if err != nil {
		a.log.Printf("inform: answer refused: %v", err)
		return false, a.backoff()
	}
	if reason := a.guard.Replayed(plain, key); reason != "" {
		a.log.Printf("inform: answer ignored: %s", reason)
		return true, pendingWait
	}
	if kind := exchange.Unproven(plain, key); kind != "" {
		a.logOnce("unproven", "inform: %s answer ignored: this device is not adopted", kind)
		return true, pendingWait
	}
	if text := exchange.BadKey(plain, key); text != "" {
		a.log.Printf("inform: answer ignored: it gives a key that is none (%s)", text)
		return true, pendingWait
	}
	// What is left on the default key gives the device a key: an adoption. Whoever adopts a switch that applies runs it, so
	// it is adopted in a dry run (docs/switch.md, "Adoption").
	if key == inform.DefaultKey && a.cfg.Apply && exchange.IsSetparam(plain) {
		a.logOnce("adoption", "ADOPTION REFUSED: apply is 1, and anyone who can answer in the controller's place could adopt "+
			"this switch. If it was you: set apply to 0, restart the agent, adopt it, then set apply to 1 again")
		return true, pendingWait
	}
	a.resetCounters(plain)
	return true, a.handle(a.session.Apply(now, plain))
}

// backoff is the wait after a failed inform: 10 s, doubling to a minute.
func (a *Agent) backoff() time.Duration {
	a.failures++
	d := pendingWait << min(a.failures-1, 3)
	return min(d, maxBackoff)
}

// handle acts on what the Session did with an answer and returns the wait before the next inform.
func (a *Agent) handle(effects []inform.Effect) time.Duration {
	wait := a.interval
	for _, e := range effects {
		switch e.Kind {
		case inform.EffectInterval:
			a.interval = min(max(e.Interval, time.Second), maxInterval)
			wait = a.interval
		case inform.EffectAdoptingViaSetAdopt, inform.EffectAdoptingViaMgmtCfg:
			a.log.Printf("adopted: the controller gave its key")
			wait = soonWait
		case inform.EffectCfgPending:
			a.log.Printf("config %s received", e.Text)
			wait = time.Second // applied at the start of the next cycle
		case inform.EffectFactoryReset:
			a.log.Printf("the controller forgot this device: back on the default key; the switch's network config is left as it is")
			if a.cfg.Apply {
				a.log.Printf("apply is 1: set it to 0 and restart the agent before adopting this switch again")
			}
			a.held = ""
			a.forgetProtection()
			wait = soonWait
		case inform.EffectRebooted:
			if a.cfg.AllowReboot {
				a.log.Printf("restart requested: rebooting")
				if err := a.host.Reboot(); err != nil {
					a.log.Printf("reboot failed: %v", err)
				}
			} else {
				a.log.Printf("restart requested: not done (allow_reboot is 0)")
			}
		case inform.EffectUpgraded:
			// unifi-emu's pretended upgrade: the version reported becomes the target and uptime starts again.
			a.log.Printf("firmware upgrade to %q requested: nothing is installed; the version reported is now %q", e.Text, e.Text)
			a.restartedAt = a.now()
		case inform.EffectLocate:
			a.log.Printf("locate %s requested: not supported (no LED is driven)", e.Text)
		case inform.EffectBlockedSTA:
			a.log.Printf("blocked clients: %s", cmp.Or(e.Text, "none"))
			wait = time.Second // the rules are set at the start of the next cycle
		case inform.EffectPortRecovery:
			idx, _ := strconv.Atoi(e.Text)
			if dev := a.layout.Netdev(idx); a.Backup != nil && dev != "" && dev == a.cfg.Backup {
				if !a.Backup.Recover() {
					a.log.Printf("re-enable of port %s: not shut", e.Text)
				}
			} else if a.Loops == nil || dev == "" || !a.Loops.Recover(dev) {
				a.log.Printf("re-enable of port %s: not shut by loop protection or BPDU guard", e.Text)
			}
			wait = soonWait
		case inform.EffectPowerCycle:
			idx, _ := strconv.Atoi(e.Text)
			wait = min(wait, a.powerCycle(idx))
		case inform.EffectRPSPortRecovery, inform.EffectRelayCtl,
			inform.EffectSpeedTest, inform.EffectWireGuardKeypair, inform.EffectOutletState:
			a.log.Printf("controller request %d (%s) not supported; ignored", e.Kind, e.Text)
		case inform.EffectUnknownCmd:
			if e.Text != "clear-counters" && e.Text != "clear-all-counters" { // resetCounters has them
				a.log.Printf("command %q not supported; ignored", e.Text)
			}
		case inform.EffectUnknownType:
			a.log.Printf("answer of type %q not understood; ignored", e.Text)
		case inform.EffectDecodeError:
			a.log.Printf("answer not readable: %s", e.Text)
		case inform.EffectStateSaveFailed:
			a.log.Printf("STATE NOT SAVED (%s): a restart now would lose it", e.Text)
		}
	}
	return wait
}

// logOnce logs a message of a kind only when it differs from the last one of that kind; "" clears it.
func (a *Agent) logOnce(kind, format string, args ...any) {
	msg := fmt.Sprintf(format, args...)
	if a.logged[kind] == msg {
		return
	}
	a.logged[kind] = msg
	if msg != "" {
		a.log.Print(msg)
	}
}

// indent is lines of text, each indented, for the log.
func indent(text string) string {
	return "  " + strings.ReplaceAll(strings.TrimSuffix(text, "\n"), "\n", "\n  ")
}

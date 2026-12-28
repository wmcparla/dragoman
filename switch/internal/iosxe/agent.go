package iosxe

import (
	"context"
	"fmt"
	"log"
	"net"
	"net/url"
	"os"
	"slices"
	"strings"
	"time"

	"oddparts.dev/unifi-emu/catalog/capbits"
	"oddparts.dev/unifi-emu/inform"

	"github.com/wmcparla/dragoman/switch/internal/config"
	"github.com/wmcparla/dragoman/switch/internal/exchange"
	"github.com/wmcparla/dragoman/switch/internal/identity"
)

const (
	defaultInterval = 28 * time.Second // what real switches use until the controller says otherwise
	maxInterval     = 300 * time.Second
	pendingWait     = 10 * time.Second // not adopted yet, or nothing usable came back
	soonWait        = 2 * time.Second  // after an adoption or a config, as a real device informs again at once
	maxBackoff      = 60 * time.Second
	slowEvery       = 60 * time.Second // the MAC table, LLDP and "show version"
)

// Agent shows one Catalyst to one controller, and changes it as the setting mode says (apply.go).
type Agent struct {
	set     Settings
	ios     Shell
	conf    Configurer
	w       writer
	log     *log.Logger
	session *inform.Session
	guard   exchange.Guard
	now     func() time.Time

	ports      []string // short names; the UniFi port number is the index + 1
	interval   time.Duration
	failures   int
	logged     map[string]string
	learned    map[string]time.Time // MAC table entry -> first seen
	interfaces []Interface          // the last read
	macs       []MAC
	neighbours []Neighbour
	version    Version
	versionAt  time.Time // when version was read: the uptime counts on from there
	slowAt     time.Time
}

// SwitchPorts is the short names of the switch ports in "show interfaces", in the switch's order.
func SwitchPorts(all []Interface) []string {
	var out []string
	for _, i := range all {
		if s := Short(i.Name); s != "" {
			out = append(out, s)
		}
	}
	return out
}

// New reads the switch once and makes the agent.
func New(ctx context.Context, set Settings, ios Shell, conf Configurer, logger *log.Logger) (*Agent, error) {
	a := &Agent{set: set, ios: ios, conf: conf, log: logger, now: time.Now, interval: defaultInterval, logged: map[string]string{},
		learned: map[string]time.Time{}}
	text, err := ios.Show(ctx, "show interfaces")
	if err != nil {
		return nil, err
	}
	a.interfaces = ParseInterfaces(text)
	found := SwitchPorts(a.interfaces)
	a.ports = set.Ports
	if a.ports == nil {
		a.ports = found
	}
	if len(a.ports) == 0 {
		return nil, fmt.Errorf("no switch port found in \"show interfaces\"")
	}
	for _, p := range slices.Concat(a.ports, []string{set.Uplink}, set.Protect) {
		if p != "" && !slices.Contains(found, p) {
			return nil, fmt.Errorf("the switch has no port %s", p)
		}
	}
	a.readSlow(ctx)
	state, err := exchange.LoadState(set.StateDir)
	if err != nil {
		return nil, err
	}
	again, err := a.loadWriter()
	if err != nil {
		return nil, err
	}
	if again && state != nil {
		state.CfgVersion = "0"
	}
	hostname := set.Hostname
	if hostname == "" {
		hostname = a.version.Hostname
	}
	hw, err := net.ParseMAC(set.MAC)
	if err != nil {
		return nil, err
	}
	desc := inform.Descriptor{MAC: set.MAC, Serial: fmt.Sprintf("%X", []byte(hw)), Model: set.Model, ModelDisplay: set.ModelDisplay,
		Version: set.Version, IP: a.address(set.InformURL), Hostname: hostname, Type: "usw", FWCaps: inform.PlaceholderFWCaps}
	for i, p := range a.ports {
		desc.Ports = append(desc.Ports, inform.Port{IfName: p, Name: fmt.Sprintf("Port %d", i+1), PortIdx: i + 1})
	}
	a.session = inform.NewSessionWith(desc, set.InformURL, a.now(), inform.SessionOptions{
		Payload: inform.PayloadFunc(a.fill), Resume: state, OnChange: exchange.SaveState(set.StateDir), DeferCfgVersion: true})
	a.guard = exchange.Guard{Dir: set.StateDir, Now: func() time.Time { return a.now() }, Synced: exchange.ClockSynced,
		Log: logger.Printf, Once: a.logOnce}
	if err := a.guard.Load(); err != nil {
		return nil, err
	}
	logger.Printf("%s with IOS XE %s, %d ports (%s to %s), as %s (%s) to %s, adopted=%v; mode %s",
		orUnknown(a.version.Model), orUnknown(a.version.Release), len(a.ports), a.ports[0], a.ports[len(a.ports)-1], set.MAC,
		set.Model, a.session.InformURL(), a.session.Adopted(), set.Mode)
	if set.Mode == ModeApply && !a.session.Adopted() {
		logger.Printf("not adopted, and mode is apply: an adoption is refused until it is dry-run")
	}
	return a, nil
}

func orUnknown(s string) string {
	if s == "" {
		return "unknown"
	}
	return s
}

// Run informs until ctx ends.
func (a *Agent) Run(ctx context.Context) {
	for {
		t := time.NewTimer(a.cycle(ctx))
		select {
		case <-ctx.Done():
			t.Stop()
			return
		case <-t.C:
		}
	}
}

// cycle is one round: read, change what is due, inform. It returns the wait before the next.
func (a *Agent) cycle(ctx context.Context) time.Duration {
	a.read(ctx)
	a.work(ctx)
	started := a.now()
	answered, wait := a.inform(ctx)
	if a.w.change == nil {
		return wait
	}
	if answered && !a.w.undoing && !started.Before(a.w.settleAt) {
		a.confirm(ctx)
		return soonWait
	}
	return min(wait, probeWait)
}

// read reads the ports, and now and then the rest. What cannot be read keeps its last reading.
func (a *Agent) read(ctx context.Context) {
	if text, err := a.ios.Show(ctx, "show interfaces"); err != nil {
		a.logOnce("interfaces", "ports not read: %v", err)
	} else if all := ParseInterfaces(text); len(all) == 0 {
		a.logOnce("interfaces", "ports not read: \"show interfaces\" was not understood")
	} else {
		a.logOnce("interfaces", "")
		a.interfaces = all
	}
	if a.now().Sub(a.slowAt) >= slowEvery {
		a.readSlow(ctx)
	}
}

func (a *Agent) readSlow(ctx context.Context) {
	a.slowAt = a.now()
	show := func(command string, use func(string)) {
		text, err := a.ios.Show(ctx, command)
		if err != nil {
			a.logOnce(command, "not read: %v", err)
			return
		}
		a.logOnce(command, "")
		use(text)
	}
	show("show mac address-table", func(t string) { a.macs = ParseMACs(t) })
	show("show lldp neighbors detail", func(t string) { // refused or empty while LLDP is off
		var err error
		if a.neighbours, err = ParseLLDP(t); err != nil {
			a.logOnce("lldp", "LLDP neighbours not shown: %v", err)
		} else {
			a.logOnce("lldp", "")
		}
	})
	show("show version", func(t string) { a.version, a.versionAt = ParseVersion(t), a.now() })
}

// inform does one round trip. answered says that the controller that adopted the switch sent a new setparam; wait is the time to the next.
func (a *Agent) inform(ctx context.Context) (answered bool, wait time.Duration) {
	target := a.session.InformURL()
	if p := config.URLProblem(target); p != "" {
		a.logOnce("url", "the controller's inform URL is not used (%s); informing %s", p, a.set.InformURL)
		target = a.set.InformURL
	}
	key := a.session.AuthKey()
	sent, err := identity.Wire(a.session.BuildPayload(a.now()))
	if err != nil {
		a.log.Printf("inform not built: %v", err)
		return false, a.backoff()
	}
	pkt := &inform.Packet{Payload: sent}
	hw, _ := net.ParseMAC(a.set.MAC) // checked by New
	copy(pkt.MAC[:], hw)
	enc, err := pkt.EncodeGCM(key)
	if err != nil {
		a.log.Printf("inform not encoded: %v", err)
		return false, a.backoff()
	}
	status, body, err := exchange.Post(ctx, target, enc)
	switch {
	case err != nil:
		if ctx.Err() == nil {
			a.logOnce("inform", "inform to %s failed: %v", target, err)
		}
		return false, a.backoff()
	case status == 404:
		a.failures = 0
		if a.session.Adopted() {
			a.logOnce("inform", "inform: HTTP 404 (the controller does not know this device)")
		} else {
			a.logOnce("inform", "inform: HTTP 404 (pending: adopt it in the controller)")
		}
		return false, pendingWait
	case status != 200:
		a.logOnce("inform", "inform: HTTP %d with %d bytes", status, len(body))
		return false, a.backoff()
	}
	a.failures = 0
	a.logOnce("inform", "inform: HTTP 200")
	if len(body) == 0 {
		return false, a.interval
	}
	plain, err := exchange.DecodeAnswer(body, key)
	if err != nil {
		a.log.Printf("inform: answer refused: %v", err)
		return false, a.backoff()
	}
	if reason := a.guard.Replayed(plain, key); reason != "" {
		a.log.Printf("inform: answer ignored: %s", reason)
		return false, pendingWait
	}
	if kind := exchange.Unproven(plain, key); kind != "" {
		a.logOnce("unproven", "inform: %s answer ignored: this device is not adopted", kind)
		return false, pendingWait
	}
	if text := exchange.BadKey(plain, key); text != "" {
		a.log.Printf("inform: answer ignored: it gives a key that is none (%s)", text)
		return false, pendingWait
	}
	// What is left on the default key is an adoption, and anyone who answers in the controller's place can make one. Whoever
	// adopts a switch that applies runs it, so that takes another mode (docs/switch.md, "Adoption").
	if key == inform.DefaultKey && a.set.Mode == ModeApply && exchange.IsSetparam(plain) {
		a.logOnce("adoption", "ADOPTION REFUSED: mode is apply. If it was you: set mode = dry-run, restart the agent, adopt it, then go back to apply")
		return false, pendingWait
	}
	// Only a setparam confirms: it carries a time that the guard has checked, while a noop has none and may be an old one played
	// back. As long as a change waits its version is not reported, so the controller sends it with every answer.
	return key != inform.DefaultKey && exchange.IsSetparam(plain), a.handle(a.session.Apply(a.now(), plain))
}

// backoff is the wait after a failed inform: 10 s, doubling to a minute.
func (a *Agent) backoff() time.Duration {
	a.failures++
	return min(pendingWait<<min(a.failures-1, 3), maxBackoff)
}

// handle acts on what the Session did with an answer.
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
		case inform.EffectFactoryReset:
			a.log.Printf("the controller forgot this device: back on the default key; the switch keeps its settings")
			a.w.note.Matched, a.w.refused, a.w.checked = false, "", ""
			a.saveNote()
			if a.w.change != nil { // a Forget confirms nothing: the next controller's first config must be held
				a.log.Printf("config %s was not confirmed yet: undoing it", a.w.change.Version)
				a.w.undoing = true
			}
			wait = soonWait
		case inform.EffectStateSaveFailed:
			a.log.Printf("STATE NOT SAVED (%s): a restart now would lose it", e.Text)
		case inform.EffectDecodeError:
			a.log.Printf("answer not readable: %s", e.Text)
		case inform.EffectCfgPending:
			wait = time.Second // work has it before the next inform
		case inform.EffectUnknownCmd, inform.EffectLocate, inform.EffectRebooted, inform.EffectUpgraded, inform.EffectPowerCycle,
			inform.EffectPortRecovery, inform.EffectBlockedSTA:
			if e.Kind != inform.EffectBlockedSTA || e.Text != "" { // an empty list comes with every adoption
				a.log.Printf("controller request %d (%s) not done: not supported", e.Kind, e.Text)
			}
			// Any other is not logged: the text of the management settings holds the device's key.
		}
	}
	return wait
}

// address is the configured address, or the container's own toward the controller.
func (a *Agent) address(informURL string) string {
	if a.set.IP != "" {
		return a.set.IP
	}
	u, err := url.Parse(informURL)
	if err != nil {
		return ""
	}
	c, err := net.Dial("udp4", net.JoinHostPort(u.Hostname(), "9")) // sends nothing
	if err != nil {
		return ""
	}
	defer c.Close()
	return c.LocalAddr().(*net.UDPAddr).IP.String()
}

// fill is the Session's payload hook. What is not read is left out rather than made up.
func (a *Agent) fill(m map[string]any, now time.Time, st inform.SessionState) {
	ip := a.address(st.InformURL)
	uptime := a.version.Uptime
	if !a.versionAt.IsZero() {
		uptime += int64(now.Sub(a.versionAt).Seconds())
	}
	boot, _ := os.ReadFile("/proc/sys/kernel/random/boot_id")
	for _, fields := range []map[string]any{identity.Common(a.set.MAC, ip, strings.TrimSpace(string(boot)), now, uptime), identity.Model(a.set.Model)} {
		for k, v := range fields {
			m[k] = v
		}
	}
	m["ip"], m["uptime"] = ip, uptime
	m["hw_caps"], m["fw2_caps"], m["fw3_caps"], m["sys_error_caps"] = 0, 0, 0, 0
	m["has_fan"], m["has_temperature"], m["total_max_power"] = false, false, 0
	if a.set.SysID != 0 {
		m["sysid"] = a.set.SysID
	}
	// In mode show nothing is claimed: a claim makes the controller offer a control that would do nothing here.
	vlans := 0
	if a.set.Mode != ModeShow {
		vlans = capbits.SwitchVLANCapAccess | capbits.SwitchVLANCapTagging
	}
	m["switch_caps"] = map[string]any{"feature_caps": 0, "feature_caps2": 0, "stp_caps": 0, "storm_control_caps": 0, "vlan_caps": vlans,
		"igmp_snoop_caps": 0, "max_mirror_sessions": 0, "max_aggregate_sessions": 0}
	delete(m, "sys_stats") // the Session's stand-in
	rows, speed := a.portTable(now)
	m["port_table"], m["lldp_table"], m["uplink"] = rows, a.lldpTable(), "eth0"
	m["if_table"] = []map[string]any{{"name": "eth0", "mac": a.set.MAC, "ip": ip, "up": true, "full_duplex": true,
		"num_port": len(a.ports), "speed": speed}}
}

// uplink is the port of the setting, or else the port that is up with the most addresses behind it.
func (a *Agent) uplink(byName map[string]Interface) string {
	if a.set.Uplink != "" {
		return a.set.Uplink
	}
	count, best := map[string]int{}, ""
	for _, m := range a.macs {
		if p := Short(m.Port); p != "" { // a VLAN or a channel is no port
			count[p]++
		}
	}
	for _, p := range a.ports {
		if byName[p].Up && count[p] > count[best] {
			best = p
		}
	}
	return best
}

func (a *Agent) portTable(now time.Time) (rows []map[string]any, uplinkSpeed int) {
	byName := map[string]Interface{}
	for _, i := range a.interfaces {
		byName[Short(i.Name)] = i
	}
	delete(byName, "") // what is no switch port
	uplink, tables := a.uplink(byName), a.macTables(now)
	for n, name := range a.ports {
		i := byName[name]
		if name == uplink {
			uplinkSpeed = i.Speed
		}
		mediaName, caps, sfp := portMedia(i)
		table := tables[name]
		if table == nil {
			table = []map[string]any{}
		}
		row := map[string]any{"port_idx": n + 1, "name": name, "media": mediaName, "speed_caps": caps, "is_uplink": name == uplink,
			"enable": i.Enabled, "up": i.Up, "speed": i.Speed, "full_duplex": i.FullDuplex, "autoneg": i.AutoNeg, "jumbo": i.MTU > 1500,
			"rx_bytes": i.RxBytes, "rx_packets": i.RxPackets, "rx_errors": i.RxErrors, "rx_dropped": i.RxDropped, "rx_multicast": i.RxMulticast,
			"tx_bytes": i.TxBytes, "tx_packets": i.TxPackets, "tx_errors": i.TxErrors, "tx_dropped": i.TxDropped,
			"mac_table": table, "mac_table_count": len(table), "port_poe": false, "poe_caps": 0,
			"dot1x_mode": "unknown", "dot1x_status": "disabled", "anomalies": 0}
		if sfp {
			row["sfp_found"] = i.Media != "" && i.Media != "Not Present" && i.Media != "unknown"
		}
		rows = append(rows, row)
	}
	return rows, uplinkSpeed
}

// portMedia is a port's media and speed_caps (docs/protocol.md, "Informs"), and whether it is a cage.
func portMedia(i Interface) (string, int, bool) {
	copper, top := media(i)
	caps := capbits.SpeedCapAutoNeg
	for _, s := range []struct{ speed, bit int }{{1000, capbits.SpeedCapFull1000}, {2500, capbits.SpeedCapFull2P5G},
		{5000, capbits.SpeedCapFull5G}, {10000, capbits.SpeedCapFull10G}, {25000, capbits.SpeedCapFull25G}, {40000, capbits.SpeedCapFull40G}} {
		if top >= s.speed && (copper || s.speed == top || s.speed == 1000 && top <= 10000) {
			caps |= s.bit
		}
	}
	if !copper {
		name := map[int]string{1000: "SFP", 25000: "SFP28", 40000: "QSFP+", 100000: "QSFP28"}[top]
		if name == "" {
			name = "SFP+"
		}
		return name, caps, true
	}
	caps |= capbits.SpeedCapFull100
	if top <= 1000 { // a multigigabit port does no 10 Mbit/s (Cisco's data sheet)
		caps |= capbits.SpeedCapHalf10 | capbits.SpeedCapFull10 | capbits.SpeedCapHalf100
	}
	switch top {
	case 2500:
		return "2P5GE", caps, false
	case 5000:
		return "5GE", caps, false
	case 10000:
		return "10GE", caps, false
	}
	return "GE", caps, false
}

// macTables is the learned addresses by port. IOS gives no age, so an entry's time counts from when it was first seen.
// Those on a channel are left out: which ports it has is not read yet.
func (a *Agent) macTables(now time.Time) map[string][]map[string]any {
	out, seen := map[string][]map[string]any{}, map[string]time.Time{}
	for _, m := range a.macs {
		port := Short(m.Port)
		if port == "" {
			continue
		}
		key := fmt.Sprintf("%s|%d|%s", m.Address, m.VLAN, port)
		first, ok := a.learned[key]
		if !ok {
			first = now
		}
		seen[key] = first
		out[port] = append(out[port], map[string]any{"mac": m.Address, "vlan": m.VLAN, "static": m.Static, "age": 0,
			"uptime": int(now.Sub(first).Seconds())})
	}
	a.learned = seen
	return out
}

func (a *Agent) lldpTable() []map[string]any {
	out := []map[string]any{}
	for _, n := range a.neighbours {
		idx := slices.Index(a.ports, n.Local) + 1
		if idx == 0 {
			continue
		}
		out = append(out, map[string]any{"chassis_id": strings.ToUpper(n.Chassis), "is_wired": true, "local_port_idx": idx,
			"local_port_name": fmt.Sprintf("Port %d", idx), "port_descr": n.PortDescr, "port_id": n.PortID})
	}
	return out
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

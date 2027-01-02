package agent

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io/fs"
	"math/bits"
	"net/netip"
	"net/url"
	"os"
	"os/exec"
	"slices"
	"strconv"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/detect"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// ConfigHost is what routing changes on the switch besides the network config: a share of the firewall and dhcp configs,
// their services, and which devices the kernel forwards from.
type ConfigHost interface {
	ShowConfig(config string) (string, error) // uci show; "" when there is no such file
	CommitConfig(config string) error
	RevertConfig(config string) error
	StagedConfig(config string) (bool, error)
	ReadConfig(config string) ([]byte, error)
	WriteConfig(config string, text []byte) error
	ReloadService(name string) error
	Firewall() (string, error) // the ruleset the kernel holds for firewall4
	SetForwarding(netdev string, on bool) error
}

const configDir = "/etc/config/"

func (OpenWrt) ShowConfig(config string) (string, error) {
	if _, err := os.Stat(configDir + config); errors.Is(err, fs.ErrNotExist) {
		return "", nil
	}
	return run("", "uci", "-q", "show", config)
}

func (OpenWrt) CommitConfig(config string) error {
	_, err := run("", "uci", "commit", config)
	return err
}

func (OpenWrt) RevertConfig(config string) error {
	_, err := run("", "uci", "revert", config)
	return err
}

func (OpenWrt) StagedConfig(config string) (bool, error) {
	out, err := run("", "uci", "-q", "changes", config)
	return strings.TrimSpace(out) != "", err
}

func (OpenWrt) ReadConfig(config string) ([]byte, error) { return os.ReadFile(configDir + config) }

func (OpenWrt) WriteConfig(config string, text []byte) error {
	return OpenWrt{NetworkFile: configDir + config}.WriteNetwork(text)
}

func (OpenWrt) ReloadService(name string) error {
	return startAlone(exec.Command("/etc/init.d/"+name, "reload"), name+" reload")
}

func (OpenWrt) Firewall() (string, error) {
	return run("", "nft", "-t", "list", "table", "inet", "fw4")
}

func (OpenWrt) SetForwarding(netdev string, on bool) error {
	text := "0\n"
	if on {
		text = "1\n"
	}
	return os.WriteFile("/proc/sys/net/ipv4/conf/"+netdev+"/forwarding", []byte(text), 0o644)
}

// otherConfigs is the configs besides network the agent has a share of.
var otherConfigs = []string{openwrt.FirewallConfig, openwrt.DHCPConfig}

// makePlan renders a system_cfg and compares it with the switch's configs. notes is what is not translated.
func (a *Agent) makePlan(systemCfg string) (openwrt.Plan, []string, error) {
	var notes []string
	cfg := a.parse(systemCfg, &notes)
	sections, more, err := openwrt.Render(cfg, a.layout)
	notes = append(notes, more...)
	if err != nil {
		return openwrt.Plan{}, notes, err
	}
	if silent := cfg.Silent(a.layout.NumPorts()); len(silent) > 0 {
		sections = openwrt.KeepPorts(sections, silent, a.layout, a.show)
		notes = append(notes, openwrt.SilentNote(silent))
	}
	if !a.features.Routing && len(a.show.RoutedDevices()) == 0 { // nothing in the other configs, wanted or left behind
		plan, err := openwrt.MakePlan(sections, a.layout, a.cfg.Takeover, a.show)
		return plan, notes, err
	}
	shows := map[string]openwrt.Show{}
	for _, c := range otherConfigs {
		text, err := a.host.ShowConfig(c)
		if err == nil {
			shows[c], err = openwrt.ParseShowOf(c, text)
		}
		if err != nil {
			return openwrt.Plan{}, notes, fmt.Errorf("%s config not read: %v", c, err)
		}
	}
	var l3 openwrt.L3Sections
	if cfg.L3.Enabled {
		env, err := a.routingEnv(shows[openwrt.FirewallConfig])
		if err != nil {
			return openwrt.Plan{}, notes, err
		}
		l3, more = openwrt.RenderL3(cfg, env)
		notes = append(notes, more...)
	}
	plan, err := openwrt.MakePlan(append(sections, l3.Network...), a.layout, a.cfg.Takeover, a.show)
	if err != nil {
		return plan, notes, err
	}
	for i, want := range [][]openwrt.Section{l3.Firewall, l3.DHCP} {
		p, err := openwrt.PlanConfig(otherConfigs[i], want, shows[otherConfigs[i]])
		if err != nil {
			return openwrt.Plan{}, notes, err
		}
		if p.Batch != "" {
			plan.Others = append(plan.Others, p)
		}
	}
	return plan, notes, nil
}

// routingEnv is the management interface's addresses and way to the controller, from the kernel's routes: they can be DHCP's.
// Without an address there is no telling what must be kept clear of, so there is no plan until it has one.
func (a *Agent) routingEnv(firewall openwrt.Show) (openwrt.L3Env, error) {
	env := openwrt.L3Env{Network: a.show, Firewall: firewall}
	if u, err := url.Parse(a.session.InformURL()); err == nil {
		env.Controller, _ = netip.ParseAddr(u.Hostname())
	}
	dev := a.show.ManagementDevice()
	best := -1
	for _, r := range parseRoutes(a.tel.File("proc/net/route")) {
		if r.dev == dev && r.gateway.IsValid() && r.dst.Bits() == 0 {
			env.Default = r.gateway
		}
		switch {
		case r.dev != dev:
		case !r.gateway.IsValid():
			if r.dst.Bits() < 32 {
				env.Management = append(env.Management, r.dst)
			}
		case r.dst.Contains(env.Controller) && r.dst.Bits() < 32 && r.dst.Bits() > best: // /32 is the agent's own
			env.Gateway, best = r.gateway, r.dst.Bits()
		}
	}
	if len(env.Management) == 0 {
		return env, fmt.Errorf("network.%s has no IPv4 address now, and routing must keep clear of it", openwrt.ManagementInterface)
	}
	if own := a.show.Sections[openwrt.Prefix+"l3_controller"]; !env.Gateway.IsValid() && own != nil &&
		own.Get("target") == env.Controller.String()+"/32" {
		env.Gateway, _ = netip.ParseAddr(own.Get("gateway")) // a DHCP lease that is being renewed, say
	}
	switch {
	case !a.tel.Exists("etc/init.d/dnsmasq"):
		env.NoDHCP = "dnsmasq is not installed"
	case !detect.ServiceEnabled(a.tel, "dnsmasq"):
		// Enabling it is not the agent's to do: it would serve whatever else the dhcp config has, by default the management network.
		env.NoDHCP = "the dnsmasq service is not enabled"
	}
	return env, nil
}

type kernelRoute struct {
	dev     string
	dst     netip.Prefix
	gateway netip.Addr // not valid: on-link
}

// parseRoutes reads /proc/net/route. Its addresses are the numbers in memory, printed as the processor reads them.
func parseRoutes(text string) []kernelRoute {
	addr := func(hex string) (netip.Addr, uint32) {
		n, err := strconv.ParseUint(hex, 16, 32)
		if err != nil {
			return netip.Addr{}, 0
		}
		var b [4]byte
		binary.NativeEndian.PutUint32(b[:], uint32(n))
		return netip.AddrFrom4(b), binary.BigEndian.Uint32(b[:])
	}
	var out []kernelRoute
	for _, line := range strings.Split(text, "\n") {
		f := strings.Fields(line)
		if len(f) < 8 {
			continue
		}
		dst, _ := addr(f[1])
		gw, isGw := addr(f[2])
		_, mask := addr(f[7])
		if !dst.IsValid() {
			continue
		}
		r := kernelRoute{dev: f[0], dst: netip.PrefixFrom(dst, bits.LeadingZeros32(^mask))}
		if isGw != 0 {
			r.gateway = gw
		}
		out = append(out, r)
	}
	return out
}

// saveOthers is the other configs a plan changes, as they are.
func (a *Agent) saveOthers(plan openwrt.Plan) (map[string]string, error) {
	var out map[string]string
	for _, p := range plan.Others {
		b, err := a.host.ReadConfig(p.Config)
		if err != nil {
			return nil, err
		}
		if out == nil {
			out = map[string]string{}
		}
		out[p.Config] = string(b)
	}
	return out, nil
}

func (a *Agent) commitAll(plan openwrt.Plan) error {
	if err := a.host.Commit(); err != nil {
		return err
	}
	for _, p := range plan.Others {
		if err := a.host.CommitConfig(p.Config); err != nil {
			return err
		}
	}
	return nil
}

func (a *Agent) restoreOthers(files map[string]string) error {
	var errs []error
	for _, c := range otherConfigs {
		if text, ok := files[c]; ok {
			errs = append(errs, a.host.WriteConfig(c, []byte(text)))
		}
	}
	return errors.Join(errs...)
}

// reloadAll has the services take configs that were written. The firewall goes first: firewall4 lets nothing through for a
// device in none of its zones, so a new network is closed until its zone is there, and one that is going is closed before it
// goes. from is the network config that was replaced, nil if not known. routed is the networks the firewall must know; while it
// does not, the network config is not loaded and the error says so.
func (a *Agent) reloadAll(from []byte, others []string, routed []string) error {
	if slices.Contains(others, openwrt.FirewallConfig) {
		err := a.host.ReloadService("firewall")
		if len(routed) > 0 && !a.fenced(routed) {
			return fmt.Errorf("the firewall did not take the routed networks' zones (%v)", err)
		}
		if err != nil {
			a.log.Printf("firewall: %v", err)
		}
	}
	if len(routed) > 0 {
		a.closeManagement()
	}
	if err := a.activate(from); errors.Is(err, errHalfway) {
		return err
	} else if err != nil {
		a.log.Printf("%v", err)
	}
	if slices.Contains(others, openwrt.DHCPConfig) {
		// Its script ends with status 1 also when all went well, so only a script that did not run is worth a word.
		var status *exec.ExitError
		if err := a.host.ReloadService("dnsmasq"); err != nil && !errors.As(err, &status) {
			a.log.Printf("dnsmasq: %v", err)
		}
	}
	return nil
}

// fenced says whether the kernel's firewall rules name every one of the devices.
func (a *Agent) fenced(devices []string) bool {
	text, err := a.host.Firewall()
	return err == nil && !slices.ContainsFunc(devices, func(d string) bool { return !strings.Contains(text, `"`+d+`"`) })
}

func (a *Agent) closeManagement() {
	if dev := a.show.ManagementDevice(); dev != "" {
		a.setForwarding(dev, false)
	}
}

// setForwarding sets whether the kernel routes what comes in on a device, if the device is there and it differs.
func (a *Agent) setForwarding(dev string, on bool) {
	want := "0"
	if on {
		want = "1"
	}
	if have := a.tel.File("proc/sys/net/ipv4/conf", dev, "forwarding"); have == "" || have == want {
		return
	}
	if err := a.host.SetForwarding(dev, on); err != nil {
		a.logOnce("forwarding "+dev, "%s: forwarding not set: %v", dev, err)
		return
	}
	a.logOnce("forwarding "+dev, "")
}

// syncRouting keeps the routed networks fenced, each cycle and also once the controller has forgotten the switch, whose
// config stays. Nothing is routed from the management network, which has its own gateway: past that, a host there would
// get around the gateway's rules. It has a second use: the realtek driver as OpenWrt has it takes a frame of any VLAN for
// routing in the chip, where no firewall rule is looked at, and does so only while the kernel forwards from every one of the
// switch's devices. So this keeps routing in the kernel there. The patched one (switch/openwrt/patches) takes frames only of
// the VLANs that forward without a source check, which leaves the management network and the isolated ones out. And if the
// firewall's rules are gone, nothing is routed at all.
func (a *Agent) syncRouting() {
	if !a.cfg.Apply {
		return
	}
	devices := a.show.RoutedDevices()
	if len(devices) == 0 {
		if a.routing { // give the management network back what the kernel gives a new device
			a.routing = false
			if dev := a.show.ManagementDevice(); dev != "" {
				a.setForwarding(dev, a.tel.File("proc/sys/net/ipv4/conf/default/forwarding") == "1")
			}
			a.syncHosts(nil)
		}
		return
	}
	a.routing = true
	a.closeManagement()
	ok := a.fenced(devices)
	if !ok {
		a.syncHosts(nil) // before forwarding goes off: the chip looks at no firewall
	}
	for _, dev := range devices {
		a.setForwarding(dev, ok)
	}
	if ok {
		a.syncHosts(devices)
		a.logOnce("fence", "")
		return
	}
	a.logOnce("fence", "NOTHING IS ROUTED: the firewall's rules for the routed networks are not loaded; trying to load them")
	if a.fenceTried.IsZero() || a.now().Sub(a.fenceTried) >= driftEvery {
		a.fenceTried = a.now()
		if err := a.host.ReloadService("firewall"); err != nil {
			a.logOnce("fence reload", "firewall: %v", err)
		}
	}
}

// configNames is the keys of saved files.
func configNames(files map[string]string) []string {
	var out []string
	for _, c := range otherConfigs {
		if _, ok := files[c]; ok {
			out = append(out, c)
		}
	}
	return out
}

package agent

import (
	"encoding/binary"
	"fmt"
	"log"
	"net/netip"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/ucisim"
)

// configsHost is the firewall and dhcp configs of fakeHost, as `uci show` text, and what the services loaded.
type configsHost struct {
	configs, stagedOthers map[string]string
	calls                 []string // reloads and forwarding changes, in order
	loaded                string   // the firewall's rules in the kernel
	deafFirewall          bool     // its reload changes nothing
	failCommit            string
	othersStaged          string
}

// batchOthers runs the lines of the other configs and returns the rest.
func (h *configsHost) batchOthers(batch string) (string, error) {
	var network []string
	lines := map[string][]string{}
	for _, l := range strings.Split(strings.TrimSpace(batch), "\n") {
		_, arg, _ := strings.Cut(l, " ")
		config, _, _ := strings.Cut(arg, ".")
		if config == "network" || l == "" {
			network = append(network, l)
			continue
		}
		lines[config] = append(lines[config], strings.Replace(l, " "+config+".", " network.", 1))
	}
	for config, l := range lines {
		n, err := ucisim.Parse(strings.ReplaceAll(h.configs[config], config+".", "network."))
		if err == nil {
			err = n.Batch(strings.Join(l, "\n"))
		}
		if err != nil {
			return "", err
		}
		if h.stagedOthers == nil {
			h.stagedOthers = map[string]string{}
		}
		h.stagedOthers[config] = strings.ReplaceAll(n.Show(), "network.", config+".")
	}
	return strings.Join(network, "\n"), nil
}

func (h *configsHost) ShowConfig(c string) (string, error) { return h.configs[c], nil }
func (h *configsHost) CommitConfig(c string) error {
	if h.failCommit == c {
		return fmt.Errorf("no space left on device")
	}
	if s, ok := h.stagedOthers[c]; ok {
		h.configs[c] = s
		delete(h.stagedOthers, c)
	}
	return nil
}
func (h *configsHost) RevertConfig(c string) error         { delete(h.stagedOthers, c); return nil }
func (h *configsHost) StagedConfig(c string) (bool, error) { return h.othersStaged == c, nil }
func (h *configsHost) ReadConfig(c string) ([]byte, error) { return []byte(h.configs[c]), nil }
func (h *configsHost) WriteConfig(c string, b []byte) error {
	h.configs[c] = string(b)
	return nil
}
func (h *configsHost) ReloadService(name string) error {
	h.calls = append(h.calls, "reload "+name)
	if name == "firewall" && !h.deafFirewall {
		h.loaded = strings.ReplaceAll(h.configs["firewall"], "'", `"`)
	}
	return nil
}
func (h *configsHost) Firewall() (string, error) { return h.loaded, nil }
func (h *configsHost) SetForwarding(dev string, on bool) error {
	h.calls = append(h.calls, fmt.Sprintf("forwarding %s %v", dev, on))
	return nil
}

const routedCfg = "system_cfg_l3_dhcp_server.txt"

const firewallShow = "firewall.cfg01=defaults\nfirewall.cfg01.forward='REJECT'\nfirewall.cfg02=zone\nfirewall.cfg02.name='lan'\n" +
	"firewall.cfg02.network='lan'\n"

func routingRig(t *testing.T) *rig {
	r := newRig(t, true, true)
	r.a.features.Routing = true
	r.host.configs = map[string]string{"firewall": firewallShow, "dhcp": "dhcp.lan=dhcp\ndhcp.lan.ignore='1'\n"}
	writeTree(t, r.a.tel.Root, map[string]string{
		// 127.0.0.0/8 is where the fake controller is: on-link on the management interface.
		"proc/net/route": "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n" +
			"switch.1\t" + inMemory("127.0.0.0") + "\t00000000\t0001\t0\t0\t0\t" + inMemory("255.0.0.0") + "\t0\t0\t0\n",
		"etc/init.d/dnsmasq":                            "x",
		"etc/rc.d/S19dnsmasq":                           "x",
		"usr/share/firewall4/x":                         "x",
		"proc/sys/net/ipv4/conf/switch.1/forwarding":    "1\n",
		"proc/sys/net/ipv4/conf/default/forwarding":     "1\n",
		"proc/sys/net/ipv4/conf/switch.3913/forwarding": "1\n",
	})
	return r
}

func TestRoutingIsAppliedWithTheFirewallFirst(t *testing.T) {
	r := routingRig(t)
	applied(t, r, "c1")
	r.ctl.queue(push("c2", fixture(t, routedCfg)))
	r.cycle(t)
	r.host.calls = nil
	r.cycle(t)
	if want := []string{"reload firewall", "forwarding switch.1 false", "reload dnsmasq"}; !slices.Equal(r.host.calls[:3], want) {
		t.Fatalf("order %q", r.host.calls)
	}
	for _, want := range []string{"network.unifi_l3_3913.ipaddr='198.18.13.1/24'", "network.unifi_l3_4040.device='switch.4040'"} {
		if !strings.Contains(r.host.committed, want) {
			t.Errorf("no %s", want)
		}
	}
	if !strings.Contains(r.host.configs["firewall"], firewallShow) || !strings.Contains(r.host.configs["dhcp"], "dhcp.lan.ignore='1'") {
		t.Error("somebody's sections changed")
	}
	r.now = r.now.Add(settle)
	r.cycle(t)
	r.logged(t, "config c2 applied")

	// Nothing differs afterwards, and what is changed by hand comes back.
	batches := len(r.host.batches)
	r.cycle(t)
	if len(r.host.batches) != batches {
		t.Fatalf("applied again: %s", r.host.batches[batches])
	}
	r.host.configs["firewall"] = firewallShow
	r.now = r.now.Add(driftEvery + time.Second)
	r.cycle(t)
	if !strings.Contains(r.host.configs["firewall"], "unifi_zone_routed") {
		t.Error("the zones did not come back")
	}
	r.now = r.now.Add(settle)
	r.cycle(t)

	// Off in the controller: all of it goes, and nothing else.
	r.ctl.queue(push("c3", fixture(t, "system_cfg_l3_removed.txt")))
	r.cycle(t)
	r.cycle(t)
	if strings.Contains(r.logs.String(), "NOTHING IS ROUTED") {
		t.Error("taken for a firewall without its rules")
	}
	if strings.Contains(r.host.committed, "unifi_l3") || strings.Contains(r.host.committed, "unifi_route") ||
		r.host.configs["firewall"] != firewallShow || strings.Contains(r.host.configs["dhcp"], "unifi") {
		t.Errorf("left behind:\n%s%s%s", r.host.committed, r.host.configs["firewall"], r.host.configs["dhcp"])
	}
}

// Every config goes back, also when the agent was restarted in between.
func TestRoutingRollsBackWhole(t *testing.T) {
	for _, restart := range []bool{false, true} {
		r := routingRig(t)
		applied(t, r, "c1")
		network, firewall, dhcp := r.host.committed, r.host.configs["firewall"], r.host.configs["dhcp"]
		r.ctl.queue(push("c2", fixture(t, routedCfg)))
		r.cycle(t)
		r.ctl.setStatus(503)
		r.cycle(t)
		if r.host.configs["firewall"] == firewall || r.host.configs["dhcp"] == dhcp {
			t.Fatal("not applied")
		}
		if restart {
			st := r.a.session.State()
			a, err := New(r.a.cfg, r.a.layout, r.a.features, r.host, r.a.tel, r.lldp, &st, log.New(r.logs, "", 0))
			if err != nil {
				t.Fatal(err)
			}
			a.now = func() time.Time { return r.now }
			r.a = a
			r.cycle(t)
		}
		r.host.calls = nil
		r.now = r.now.Add(100 * time.Second)
		r.cycle(t)
		if r.host.committed != network || r.host.configs["firewall"] != firewall || r.host.configs["dhcp"] != dhcp {
			t.Errorf("restart %v: not all of it back", restart)
		}
		if !slices.Contains(r.host.calls, "reload firewall") || !slices.Contains(r.host.calls, "reload dnsmasq") {
			t.Errorf("restart %v: %q", restart, r.host.calls)
		}
	}
}

// Without its zones in the kernel no network is loaded, and a failed commit leaves nothing behind.
func TestRoutingIsRefusedWhole(t *testing.T) {
	for _, how := range []string{"firewall", "commit"} {
		r := routingRig(t)
		applied(t, r, "c1")
		network, firewall := r.host.committed, r.host.configs["firewall"]
		reloads := r.host.reloads
		r.host.deafFirewall = how == "firewall"
		if how == "commit" {
			r.host.failCommit = "dhcp"
		}
		r.ctl.queue(push("c2", fixture(t, routedCfg)))
		r.cycle(t)
		r.cycle(t)
		r.logged(t, "CONFIG c2 REFUSED")
		if r.host.committed != network || r.host.configs["firewall"] != firewall || r.host.reloads != reloads {
			t.Errorf("%s: something is left, or the network was reloaded", how)
		}
	}
}

func TestRoutingStopsWithoutTheFirewall(t *testing.T) {
	r := routingRig(t)
	applied(t, r, "c1")
	applied(t, r, "c2", strings.Split(fixture(t, routedCfg), "\n")...)
	r.host.calls, r.host.loaded = nil, "" // fw4 stop
	r.cycle(t)
	if want := []string{"forwarding switch.1 false", "forwarding switch.3913 false", "reload firewall"}; !slices.Equal(r.host.calls, want) {
		t.Errorf("%q", r.host.calls)
	}
	r.logged(t, "NOTHING IS ROUTED")
}

func TestRoutingWaitsForStagedFirewallChanges(t *testing.T) {
	r := routingRig(t)
	applied(t, r, "c1")
	r.host.othersStaged = "firewall"
	batches := len(r.host.batches)
	r.ctl.queue(push("c2", fixture(t, routedCfg)))
	r.cycle(t)
	r.cycle(t)
	r.logged(t, "WAITING")
	if len(r.host.batches) != batches {
		t.Error("did not wait")
	}
}

// inMemory is an address as /proc/net/route prints it on this machine.
func inMemory(addr string) string {
	b := netip.MustParseAddr(addr).As4()
	return fmt.Sprintf("%08X", binary.NativeEndian.Uint32(b[:]))
}

func TestParseRoutes(t *testing.T) {
	got := parseRoutes("Iface\tDestination\n" +
		"switch.3913\t" + inMemory("198.18.13.0") + "\t00000000\t0001\t0\t0\t0\t" + inMemory("255.255.255.0") + "\t0\t0\t0\n" +
		"switch.4040\t00000000\t" + inMemory("198.18.253.1") + "\t0003\t0\t0\t0\t" + inMemory("128.0.0.0") + "\t0\t0\t0\n")
	want := []kernelRoute{{dev: "switch.3913", dst: netip.MustParsePrefix("198.18.13.0/24")},
		{dev: "switch.4040", dst: netip.MustParsePrefix("0.0.0.0/1"), gateway: netip.MustParseAddr("198.18.253.1")}}
	if !slices.Equal(got, want) {
		t.Errorf("%+v", got)
	}
}

func TestRoutingIsClaimedWithItsLimits(t *testing.T) {
	if c := switchCaps(openwrt.Features{Routing: true}); c["feature_caps"].(int)&1 == 0 || c["max_l3_intf"] != 64 || c["max_static_routes"] != 256 {
		t.Errorf("%v", c)
	}
	if c := switchCaps(openwrt.Features{}); c["feature_caps"].(int)&1 != 0 || c["max_l3_intf"] != nil {
		t.Errorf("%v", c)
	}
}

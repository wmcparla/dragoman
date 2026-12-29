package agent

import (
	"slices"
	"strings"
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

type fakeAuth struct {
	last    openwrt.Dot1X
	release []string
	sets    int
	in      map[string]bool
	users   map[string]map[string]string
}

func (f *fakeAuth) Set(d openwrt.Dot1X, release []string) { f.last, f.release = d, release; f.sets++ }
func (f *fakeAuth) Authorized(dev string) bool            { return f.in[dev] }
func (f *fakeAuth) Users(dev string) map[string]string    { return f.users[dev] }

var dot1xOn = []string{"switch.dot1x.status=enabled", "switch.dot1x.dynvlan=enabled", "switch.radius.auth.1.ip=192.0.2.9",
	"switch.radius.auth.1.port=1812", "switch.radius.auth.1.secret=swordfish-not-real", "switch.radius.auth.2.ip=nowhere",
	"switch.radius.auth.2.secret=swordfish-not-real", "switch.port.5.dot1x.mode=mac_based", "switch.port.5.dot1x.idle_timeout=300",
	"switch.port.6.dot1x.mode=force_unauthorized", "switch.port.7.dot1x.mode=multi_host", "switch.port.8.dot1x.mode=force_authorized",
	"switch.port.24.dot1x.mode=auto"}

func TestDot1X(t *testing.T) {
	r := newRig(t, true, true)
	auth := &fakeAuth{in: map[string]bool{"lan7": true}}
	r.a.Dot1X = auth
	r.host.locks = map[string]bool{"lan5": true} // as the service sets it
	r.ctl.queue(push("c1", fixture(t, secured, dot1xOn...)))
	r.cycle(t)
	r.cycle(t)
	got := slices.Sorted(func(yield func(string) bool) {
		for dev := range auth.last.Ports {
			if !yield(dev) {
				return
			}
		}
	})
	if !slices.Equal(got, []string{"lan5", "lan6", "lan7"}) { // lan24 is the uplink
		t.Fatalf("controlled: %v", got)
	}
	if len(auth.last.Servers) != 1 || auth.last.Servers[0].Secret != "swordfish-not-real" || !auth.last.Assigned {
		t.Errorf("%+v", auth.last)
	}
	if !r.host.locks["lan5"] {
		t.Error("port security took the lock off a port of 802.1X")
	}
	if !strings.Contains(r.host.committed, "network.unifi_lan5.auth='1'") || strings.Contains(r.host.committed, "network.unifi_lan24.auth") ||
		strings.Contains(r.host.committed, "network.unifi_lan8.auth") {
		t.Error("netifd's option")
	}
	for dev, want := range map[string]string{"lan5": "mac_based unauthorized", "lan6": "force_unauth unauthorized", "lan7": "auto authorized",
		"lan8": "force_auth authorized", "lan24": "force_auth authorized"} {
		if mode, status := r.a.dot1xWords(dev); mode+" "+status != want {
			t.Errorf("%s: %s %s", dev, mode, status)
		}
	}
	if !strings.Contains(r.logs.String(), "port 24: 802.1X (auto) not possible on an uplink") {
		t.Error("nothing said about the uplink")
	}
	// Forgotten: the option stays in the network config, and the ports are opened all the same.
	r.a.readShow()
	r.a.forgetProtection()
	if len(auth.last.Ports) != 0 || !slices.Equal(auth.release, []string{"lan5", "lan6", "lan7"}) {
		t.Errorf("after a Forget: %v, released %v", auth.last.Ports, auth.release)
	}
	if strings.Contains(r.logs.String(), "swordfish") {
		t.Error("the secret is in the log")
	}
}

func TestDot1XInADryRunAndWithoutTheFeature(t *testing.T) {
	r := newRig(t, false, true)
	r.ctl.queue(push("c1", fixture(t, secured, dot1xOn...)))
	r.cycle(t)
	r.cycle(t)
	if log := r.logs.String(); !strings.Contains(log, "unifi_lan5.auth='1'") || strings.Contains(log, "swordfish") {
		t.Errorf("%s", log)
	}
	r = newRig(t, true, true)
	r.a.features.Dot1X = false
	r.ctl.queue(push("c1", fixture(t, secured, dot1xOn...)))
	r.cycle(t)
	r.cycle(t)
	if strings.Contains(r.host.committed, ".auth=") || !strings.Contains(r.logs.String(), "802.1X not available on this switch: every port is open") {
		t.Errorf("%s", r.logs.String())
	}
}

func TestTheUserNameOfAClient(t *testing.T) {
	r := newRig(t, true, true)
	const host = "02:00:00:00:02:01"
	auth := &fakeAuth{users: map[string]map[string]string{"lan5": {host: "alice@example.org"}}}
	r.a.Dot1X = auth
	r.a.features.Dot1X = true
	fdb := []telemetry.FDBEntry{{MAC: host, Netdev: "lan5", VLAN: 1}, {MAC: host, Netdev: "lan5", VLAN: 20}, {MAC: host, Netdev: "lan9", VLAN: 1},
		{MAC: "02:00:00:00:02:02", Netdev: "lan5", VLAN: 1}}
	names := func() (out []any) {
		tables := r.a.macTables(fdb, nil, r.now)
		for _, e := range append(tables["lan5"], tables["lan9"]...) {
			v, ok := e["1x_identity"]
			if !ok {
				v = "-"
			}
			out = append(out, v)
		}
		return out
	}
	// On its own port only: whoever has its address elsewhere did not sign in.
	if got := names(); !slices.Equal(got, []any{"alice@example.org", "alice@example.org", "-", "-"}) {
		t.Errorf("%v", got)
	}
	r.a.features.Dot1X = false
	if got := names(); !slices.Equal(got, []any{"-", "-", "-", "-"}) {
		t.Errorf("without 802.1X: %v", got)
	}
}

package config

import (
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/detect"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

func load(t *testing.T, text string) (Config, error) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "dragoman")
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	return Load(path)
}

func TestTheExampleFileNeedsItsPlaceholdersFilled(t *testing.T) {
	b, err := os.ReadFile("../../openwrt/etc/config/dragoman")
	if err != nil {
		t.Fatal(err)
	}
	_, err = load(t, string(b))
	if err == nil {
		t.Fatal("the example's placeholders were accepted")
	}
	filled := strings.NewReplacer("CONTROLLER_IP", "192.0.2.1", "SWITCH_MAC", "02:00:00:00:00:01", "UPLINK_PORT", "lan8").Replace(string(b))
	c, err := load(t, filled)
	if err != nil {
		t.Fatal(err)
	}
	if c.Apply || c.InformURL != "http://192.0.2.1:8080/inform" || c.MAC != "02:00:00:00:00:01" {
		t.Fatalf("%+v", c)
	}
}

func TestDefaults(t *testing.T) {
	c, err := load(t, "config dragoman 'main'\n\toption inform_url 'http://192.0.2.1:8080/inform'\n\toption mac '02:00:00:00:00:0A'\n")
	if err != nil {
		t.Fatal(err)
	}
	want := Config{InformURL: "http://192.0.2.1:8080/inform", MAC: "02:00:00:00:00:0a", Model: "US24PRO",
		ModelDisplay: "USW-Pro-24-PoE", Version: "8.0.8.17876", Rollback: 90, StateDir: "/etc/dragoman",
		LLDPTransmit: true, L3Offload: true, PoE: true}
	if !reflect.DeepEqual(c, want) {
		t.Fatalf("got  %+v\nwant %+v", c, want)
	}
}

func TestEveryProblemOnItsOwnLine(t *testing.T) {
	_, err := load(t, `
config dragoman
	option inform_url 'http://controller:8080/inform'
	option mac '01:00:5e:00:00:01'
	list port 'lan9 fibre'
	option jumbo 'yes'
	option apply 'yes'
	option rollback '5'
	option sysid 'x'
	option state_dir 'state'
`)
	if err == nil {
		t.Fatal("accepted")
	}
	lines := strings.Split(err.Error(), "\n")
	want := []string{"inform_url", "mac", "sysid", "port", "jumbo", "apply", "rollback", "state_dir"}
	if len(lines) != len(want) {
		t.Fatalf("%d lines:\n%s", len(lines), err)
	}
	for i, w := range want {
		if !strings.HasPrefix(lines[i], w) {
			t.Fatalf("line %d %q, want %s", i, lines[i], w)
		}
	}
}

func TestFileErrors(t *testing.T) {
	for _, text := range []string{
		"",
		"config other\n\toption mac '02:00:00:00:00:01'\n",
		"config dragoman\n\toption colour 'blue'\n",
		"config dragoman\n\toption mac '02:00:00:00:00:01'\n\toption mac '02:00:00:00:00:02'\n",
		"config dragoman\n\tlist mac '02:00:00:00:00:01'\n",
		"config dragoman\n\toption mac '02:00:00:00:00:01\n",
	} {
		if _, err := load(t, text); err == nil {
			t.Fatalf("%q accepted", text)
		}
	}
}

func TestOtherSectionsAndCommentsAreIgnored(t *testing.T) {
	c, err := load(t, "# comment\nconfig other 'x'\n\toption colour 'blue'\n\nconfig dragoman 'main'\n"+
		"\toption inform_url \"http://[2001:db8::1]:8080/inform\" # the controller\n\toption mac 02:00:00:00:00:01\n\toption sysid '0xed2a'\n")
	if err != nil {
		t.Fatal(err)
	}
	if c.SysID != 0xed2a || c.InformURL != "http://[2001:db8::1]:8080/inform" {
		t.Fatalf("%+v", c)
	}
}

func TestURLProblem(t *testing.T) {
	for raw, ok := range map[string]bool{
		"http://192.0.2.1:8080/inform":     true,
		"http://192.0.2.1/inform":          true,
		"https://192.0.2.1/inform":         false,
		"http://unifi:8080/inform":         false,
		"ftp://192.0.2.1/inform":           false,
		"http://u:p@192.0.2.1:8080/inform": false,
		"http://192.0.2.1:8080/inform?x=1": false,
		"http://192.0.2.1:0/inform":        false,
		"http://192.0.2.1:8080/in form":    false,
	} {
		if got := URLProblem(raw) == ""; got != ok {
			t.Errorf("%s: ok=%v, want %v (%s)", raw, got, ok, URLProblem(raw))
		}
	}
}

const minimal = "config dragoman\n\toption inform_url 'http://192.0.2.1:8080/inform'\n\toption mac '02:00:00:00:00:01'\n"

func TestPortAndFeatureSettings(t *testing.T) {
	c, err := load(t, minimal+"\toption ports 'lan2 lan1 sfp1'\n\tlist port 'sfp1 sfp 1000'\n\tlist port 'lan1 2500'\n"+
		"\toption mirroring '0'\n\toption jumbo '1'\n\toption isolation 'auto'\n")
	if err != nil {
		t.Fatal(err)
	}
	want := detect.PortSettings{Names: []string{"lan2", "lan1", "sfp1"},
		Ports: []openwrt.PortInfo{{Netdev: "sfp1", Kind: "sfp", Speed: 1000}, {Netdev: "lan1", Speed: 2500}}}
	if !reflect.DeepEqual(c.Ports, want) || !reflect.DeepEqual(c.Features, map[string]bool{"mirroring": false, "jumbo": true}) {
		t.Fatalf("%+v %v", c.Ports, c.Features)
	}
	for _, bad := range []string{"\tlist port 'lan1'\n", "\tlist port 'lan1 sfp 1234'\n", "\tlist port 'lan1 sfp copper'\n",
		"\tlist port 'lan1 sfp'\n\tlist port 'lan1 1000'\n", "\toption ports 'lan1 lan1'\n"} {
		if _, err := load(t, minimal+bad); err == nil {
			t.Errorf("%q accepted", bad)
		}
	}
}

func TestResolveUplink(t *testing.T) {
	ports := func(n int) (l openwrt.Layout) {
		for i := range n {
			l.Ports = append(l.Ports, openwrt.PortInfo{Netdev: fmt.Sprintf("lan%d", i+1)})
		}
		return l
	}
	for _, c := range []struct {
		set   string
		ports int
		want  string // "" for an error
	}{{"", 26, "lan24"}, {"", 28, ""}, {"", 10, ""}, {"lan10", 10, "lan10"}, {"lan24", 10, ""}, {"lan26", 26, "lan26"}} {
		cfg := Config{Uplink: c.set}
		err := cfg.ResolveUplink(ports(c.ports))
		if (err == nil) != (c.want != "") || (err == nil && cfg.Uplink != c.want) {
			t.Errorf("%q on %d ports: %q %v", c.set, c.ports, cfg.Uplink, err)
		}
	}
}

func TestTakeover(t *testing.T) {
	c, err := load(t, minimal+"\tlist takeover 'vlan 020'\n\tlist takeover 'device  lan3'\n")
	if err != nil || !slices.Equal(c.Takeover, []string{"vlan 20", "device lan3"}) {
		t.Fatalf("%v %v", c.Takeover, err)
	}
	for _, bad := range []string{"", "vlan", "vlan 0", "vlan 4095", "vlan x", "@device[2]", "device", "device lan1 lan2", "interface lan"} {
		if _, err := load(t, minimal+"\tlist takeover '"+bad+"'\n"); err == nil {
			t.Errorf("%q accepted", bad)
		}
	}
}

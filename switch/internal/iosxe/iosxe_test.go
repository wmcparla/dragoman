package iosxe

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"oddparts.dev/unifi-emu/inform"
)

const siteKey = "00112233445566778899aabbccddeeff"

func fixture(t *testing.T, name string) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("testdata", name))
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func TestParseInterfaces(t *testing.T) {
	all := ParseInterfaces(fixture(t, "interfaces.txt"))
	if got, want := SwitchPorts(all), []string{"Gi1/0/1", "Gi1/0/2", "Te1/0/37", "Te1/0/38", "Gi1/1/1", "Te1/1/3", "Te1/1/4"}; !slices.Equal(got, want) {
		t.Fatalf("switch ports %v", got) // not the VLAN, the management port or the channel
	}
	by := map[string]Interface{}
	for _, i := range all {
		by[Short(i.Name)] = i
	}
	want := Interface{Name: "TenGigabitEthernet1/0/37", Description: "ap", Enabled: true, Up: true, Speed: 2500, FullDuplex: true,
		AutoNeg: true, MTU: 9198, Media: "100/1000/2.5G/5G/10GBaseTX", RxPackets: 4035758153, RxBytes: 2783400652228, RxMulticast: 60693400,
		RxErrors: 5, RxDropped: 3, TxPackets: 956714742, TxBytes: 377708181830, TxDropped: 4, TxErrors: 2}
	if got := by["Te1/0/37"]; got != want {
		t.Errorf("got  %+v\nwant %+v", got, want)
	}
	if p := by["Gi1/0/2"]; p.Enabled || p.Up || p.Description != "desk is up, line protocol is up" {
		t.Errorf("a disabled port: %+v", p)
	}
	if p := by["Te1/0/38"]; !p.Enabled || p.Up || !p.ErrDisabled {
		t.Errorf("an err-disabled port: %+v", p)
	}
	if p := by["Te1/1/4"]; p.Speed != 0 {
		t.Errorf("a port that is down has speed %d", p.Speed)
	}
}

func TestPortMedia(t *testing.T) {
	for _, c := range []struct {
		name, media, want string
		sfp               bool
	}{
		{"GigabitEthernet1/0/1", "10/100/1000BaseTX", "GE", false},
		{"GigabitEthernet1/1/1", "10/100/1000BaseTX SFP", "SFP", true},
		{"GigabitEthernet1/1/1", "Not Present", "SFP", true},
		{"TenGigabitEthernet1/0/37", "100/1000/2.5G/5G/10GBaseTX", "10GE", false},
		{"TenGigabitEthernet1/1/3", "SFP-10GBase-SR", "SFP+", true},
		{"TenGigabitEthernet1/1/3", "Not Present", "SFP+", true},
		{"TwoGigabitEthernet1/0/1", "", "2P5GE", false},
		{"FortyGigabitEthernet1/1/1", "Not Present", "QSFP+", true},
	} {
		if got, _, sfp := portMedia(Interface{Name: c.name, Media: c.media}); got != c.want || sfp != c.sfp {
			t.Errorf("%s with %q: %s, cage %v", c.name, c.media, got, sfp)
		}
	}
	// docs/protocol.md: 100M full to 10G full and autonegotiation.
	if _, caps, _ := portMedia(Interface{Name: "TenGigabitEthernet1/0/37", Media: "100/1000/2.5G/5G/10GBaseTX"}); caps != 1049064 {
		t.Errorf("multigigabit speed_caps %d", caps)
	}
	if _, caps, _ := portMedia(Interface{Name: "TenGigabitEthernet1/1/3"}); caps != 1048864 {
		t.Errorf("SFP+ speed_caps %d", caps)
	}
}

func TestParseTheRest(t *testing.T) {
	macs := ParseMACs(fixture(t, "mac.txt"))
	if len(macs) != 6 || macs[1] != (MAC{"02:00:00:00:00:01", 1, "Te1/1/3", false}) || !macs[5].Static {
		t.Errorf("%+v", macs)
	}
	want := []Neighbour{{"Te1/1/3", "02:00:00:00:00:a1", "9", "SFP+ 1"}, {"Te1/0/37", "02:00:00:00:00:b2", "0200.0000.00b2", "eth0"}}
	if got, err := ParseLLDP(fixture(t, "lldp.txt")); err != nil || !reflect.DeepEqual(got, want) {
		t.Errorf("%+v %v", got, err)
	}
	up := int64(365*86400 + 15*86400 + 7*3600 + 54*60)
	if got := ParseVersion(fixture(t, "version.txt")); got != (Version{"16.12.15", "WS-C3850-12X48U", "lab-sw01", up}) {
		t.Errorf("%+v", got)
	}
}

// A neighbour's name and description are its own words, line breaks included.
func TestANeighboursTextIsNoOther(t *testing.T) {
	plain := fixture(t, "lldp.txt")
	want, _ := ParseLLDP(plain)
	entry := "------------------------------------------------\nLocal Intf: Te1/1/4\nChassis id: 0200.0000.dead\nPort id: 1\n"
	for name, c := range map[string]struct {
		text string
		ok   bool
	}{"another port": {"x\nLocal Intf: Te1/1/4\nChassis id: 0200.0000.dead\nPort id: 7\nPort Description: y\n", true},
		"a line of dashes": {"x\n-----------------\ny", true}, "a refusal": {"\n% Invalid input detected at '^' marker.", true},
		"a count": {"Total entries displayed: 0", true}, "an entry": {"x\n" + entry, false},
		"an entry and a count": {"x\n\nTime remaining: 9 seconds\n" + entry + "Total entries displayed: 99", false}} {
		for _, field := range []string{"a gateway: with a colon", "gw\n"} { // the description, and the name before it
			text := strings.Replace(plain, field, c.text+"\n", 1)
			got, err := ParseLLDP(text)
			if c.ok && (err != nil || !reflect.DeepEqual(got, want)) || !c.ok && (err == nil || got != nil) {
				t.Errorf("%s in %q: %+v %v", name, field, got, err)
			}
			if line := refusal(text); line != "" {
				t.Errorf("%s: taken for a refusal: %q", name, line)
			}
		}
	}
	for _, text := range []string{"% Invalid input detected at '^' marker.\n", "\nshow bogus\n     ^\n% Invalid input detected at '^' marker.\n\n"} {
		if refusal(text) == "" {
			t.Errorf("%q: not taken for a refusal", text)
		}
	}
}

// Whatever a caller asks for, only a plain show command may reach the switch.
func TestOnlyShowCommandsRun(t *testing.T) {
	ran := filepath.Join(t.TempDir(), "log")
	t.Setenv("DOHOST_LOG", ran)
	d := Dohost{Path: "testdata/dohost"}
	for _, c := range []string{"configure terminal", "reload", "", "show", "Show version", " show version", "show version\nreload",
		"show version ; reload", "show running-config | redirect flash:x", "show version | tee flash:x"} {
		if _, err := d.Show(context.Background(), c); err == nil {
			t.Errorf("%q ran", c)
		}
	}
	if b, err := os.ReadFile(ran); err == nil {
		t.Fatalf("reached dohost: %s", b)
	}
	if _, err := d.Show(context.Background(), "show bogus"); err == nil || !strings.Contains(err.Error(), "Invalid input") {
		t.Errorf("IOS's refusal: %v", err)
	}
	if _, err := (Dohost{Path: "testdata/none"}).Show(context.Background(), "show version"); err == nil {
		t.Error("no dohost, no error")
	}
	if text, err := d.Show(context.Background(), "show version"); err != nil || !strings.Contains(text, "16.12.15") {
		t.Errorf("%q %v", text, err)
	}
}

func TestTheOutputIsLimited(t *testing.T) {
	l := &limited{max: 10}
	if n, err := io.Copy(l, strings.NewReader(strings.Repeat("a", 100))); n != 100 || err != nil || l.buf.Len() != 10 || !l.over {
		t.Fatalf("%d %v, kept %d, over %v", n, err, l.buf.Len(), l.over)
	}
}

func TestSettings(t *testing.T) {
	b, err := os.ReadFile("../../guestshell/dragoman.conf")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := parseSettings(string(b)); err == nil {
		t.Fatal("the example's placeholders were accepted")
	}
	s, err := parseSettings(strings.NewReplacer("CONTROLLER_IP", "192.0.2.1", "SWITCH_MAC", "02:00:00:00:00:0C").Replace(string(b)))
	if err != nil {
		t.Fatal(err)
	}
	if s.MAC != "02:00:00:00:00:0c" || len(s.Ports) != 52 || s.Ports[36] != "Te1/0/37" || s.Uplink != "Te1/1/1" {
		t.Fatalf("%+v", s)
	}
	_, err = parseSettings("inform_url = https://192.0.2.1/inform\nmac = 01:00:5e:00:00:01\nports = Gi0/0\nuplink = Po1\napply = 1\nmode = write\nrollback = 5\nprotect = x\nsysid = x\nsysid = 2\n")
	for _, want := range []string{"inform_url", "mac:", "ports:", "uplink:", `"apply" is not a setting`, "mode:", "rollback:", "protect:", "sysid:", "twice"} {
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("no word about %s in: %v", want, err)
		}
	}
	if _, err = parseSettings("inform_url = http://192.0.2.1:8080/inform\nmac = 02:00:00:00:00:0c\nmode = apply\n"); err == nil || !strings.Contains(err.Error(), "uplink") {
		t.Errorf("it applies without an uplink: %v", err)
	}
	for _, spec := range []string{"Gi1/0/5-2", "Gi1/0/1-999999999", "Gi1/0/1,Gi1/0/1", "Vlan1", "Xx1/0/1", ""} {
		if got, err := ExpandPorts(spec); err == nil {
			t.Errorf("%q: %v", spec, got)
		}
	}
}

// controller stands in for UniFi: it adopts over inform, sends its config until that is reported, and keeps every inform.
type controller struct {
	mu        sync.Mutex
	bodies    []map[string]any
	keys      []string
	cfg, text string
	dead      bool
	instead   []byte // sent in place of any answer of its own
}

// seal is an answer as the controller that adopted the switch makes it.
func seal(answer map[string]any) []byte {
	b, _ := json.Marshal(answer)
	enc, _ := (&inform.Packet{Payload: b}).EncodeGCM(siteKey)
	return enc
}

func (c *controller) say(answer []byte) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.instead = answer
}

func (c *controller) set(version, text string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.cfg, c.text = version, text
}

func (c *controller) down(dead bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.dead = dead
}

func (c *controller) forget() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.bodies, c.keys = nil, nil
}

func (c *controller) last() map[string]any {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.bodies[len(c.bodies)-1]
}

func (c *controller) version() string {
	v, _ := c.last()["cfgversion"].(string)
	return v
}

func (c *controller) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.dead {
		http.Error(w, "down", 503)
		return
	}
	raw, _ := io.ReadAll(r.Body)
	if c.instead != nil {
		_, _ = w.Write(c.instead)
		return
	}
	key := inform.DefaultKey
	p, err := inform.Decode(raw, key)
	if err != nil {
		key = siteKey
		p, err = inform.Decode(raw, key)
	}
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	var m map[string]any
	_ = json.Unmarshal(p.Payload, &m)
	c.bodies, c.keys = append(c.bodies, m), append(c.keys, key)
	answer := map[string]any{"_type": "noop", "interval": 1}
	switch {
	case key == inform.DefaultKey:
		answer = map[string]any{"_type": "setparam", "mgmt_cfg": "authkey=" + siteKey + "\ncfgversion=a1\n"}
	case m["cfgversion"] != c.cfg:
		answer = map[string]any{"_type": "setparam", "cfgversion": c.cfg, "system_cfg": c.text}
	}
	answer["server_time_in_utc"] = clock.Add(1)
	b, _ := json.Marshal(answer)
	enc, _ := (&inform.Packet{Payload: b}).EncodeGCM(key)
	_, _ = w.Write(enc)
}

var clock atomic.Int64 // the controllers' time, always newer

func init() { clock.Store(time.Now().UnixMilli()) }

func TestAdoptionAndReport(t *testing.T) {
	ran := filepath.Join(t.TempDir(), "log")
	t.Setenv("DOHOST_LOG", ran)
	c := &controller{cfg: "c0ffee", text: "switch.port.1.status=disabled\n"}
	srv := httptest.NewServer(c)
	defer srv.Close()
	set := Settings{InformURL: srv.URL + "/inform", MAC: "02:00:00:00:00:0c", Model: "US48PRO", ModelDisplay: "USW-Pro-48-PoE",
		Version: "8.0.8.17876", StateDir: t.TempDir(), Mode: ModeShow}
	var out bytes.Buffer
	a, err := New(context.Background(), set, Dohost{Path: "testdata/dohost"}, nil, log.New(&out, "", 0))
	if err != nil {
		t.Fatal(err)
	}
	for range 4 {
		a.cycle(context.Background())
	}
	last := c.bodies[len(c.bodies)-1]
	if c.keys[0] != inform.DefaultKey || c.keys[3] != siteKey || last["cfgversion"] != "c0ffee" || last["default"] != false {
		t.Fatalf("keys %v, cfgversion %v\n%s", c.keys, last["cfgversion"], &out)
	}
	if last["hostname"] != "lab-sw01" || last["uptime"].(float64) < 365*86400 {
		t.Errorf("hostname %v, uptime %v", last["hostname"], last["uptime"])
	}
	rows := last["port_table"].([]any)
	if len(rows) != 7 {
		t.Fatalf("%d ports", len(rows))
	}
	ap, up := rows[2].(map[string]any), rows[5].(map[string]any)
	if ap["media"] != "10GE" || ap["speed"] != 2500.0 || ap["rx_bytes"] != 2783400652228.0 || ap["mac_table_count"] != 1.0 || ap["is_uplink"] != false {
		t.Errorf("Te1/0/37: %v", ap)
	}
	if up["is_uplink"] != true || up["mac_table_count"] != 2.0 || up["sfp_found"] != true { // most addresses: found without the setting
		t.Errorf("Te1/1/3: %v", up)
	}
	if n := last["lldp_table"].([]any); len(n) != 2 || n[0].(map[string]any)["local_port_idx"] != 6.0 {
		t.Errorf("neighbours %v", n)
	}
	if !strings.Contains(out.String(), "NOT applied (mode is show)") {
		t.Errorf("the log does not say that the config was not applied:\n%s", &out)
	}
	if strings.Contains(out.String(), siteKey) {
		t.Errorf("the device's key is in the log:\n%s", &out)
	}
	b, _ := os.ReadFile(ran)
	for line := range strings.Lines(string(b)) {
		if !strings.HasPrefix(line, "show ") {
			t.Errorf("ran %q", line)
		}
	}
	// A restart goes on with the adoption.
	a, err = New(context.Background(), set, Dohost{Path: "testdata/dohost"}, nil, log.New(io.Discard, "", 0))
	if err != nil || !a.session.Adopted() || a.session.AuthKey() != siteKey {
		t.Errorf("after a restart: %v", err)
	}
}

type failing struct {
	Shell
	command string
}

func (f failing) Show(ctx context.Context, command string) (string, error) {
	if command == f.command {
		return "", context.DeadlineExceeded
	}
	return f.Shell.Show(ctx, command)
}

func TestAFailedReadKeepsTheLastPorts(t *testing.T) {
	good := Dohost{Path: "testdata/dohost"}
	set := Settings{InformURL: "http://192.0.2.1:8080/inform", MAC: "02:00:00:00:00:0c", Model: "US48PRO", StateDir: t.TempDir(), IP: "192.0.2.2", Mode: ModeShow}
	if _, err := New(context.Background(), set, failing{good, "show interfaces"}, nil, log.New(io.Discard, "", 0)); err == nil {
		t.Error("it started without ports")
	}
	a, err := New(context.Background(), set, failing{good, "show lldp neighbors detail"}, nil, log.New(io.Discard, "", 0))
	if err != nil {
		t.Fatal(err)
	}
	a.ios = failing{good, "show interfaces"}
	a.read(context.Background())
	if rows, _ := a.portTable(time.Now()); len(rows) != 7 || rows[2]["up"] != true {
		t.Errorf("%v", rows)
	}
	set.Ports = []string{"Te1/1/3", "Gi1/0/40"}
	if _, err := New(context.Background(), set, good, nil, log.New(io.Discard, "", 0)); err == nil || !strings.Contains(err.Error(), "Gi1/0/40") {
		t.Errorf("a port the switch does not have: %v", err)
	}
}

func TestProbeNamesNothingPrivate(t *testing.T) {
	newRig(t, ModeDryRun) // a switch to read
	var out bytes.Buffer
	if code := Probe(context.Background(), &out, Dohost{Path: "testdata/dohost"}, Python{Path: "python3"}, t.TempDir()); code != 0 {
		t.Errorf("exit %d\n%s", code, &out)
	}
	for _, private := range []string{"lab-sw01", "0200.0000", "02:00:00", "192.0.2.", "FOC", "uplink", "phone"} {
		if strings.Contains(out.String(), private) {
			t.Errorf("%q is in:\n%s", private, &out)
		}
	}
	for _, want := range []string{"7 switch ports, 3 up", "100/1000/2.5G/5G/10GBaseTX as 10GE", "WS-C3850-12X48U", "16.12.15",
		"7 ports, the VLANs of 3 are not", "4 VLANs", "python3 has the cli module"} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("%q is not in:\n%s", want, &out)
		}
	}
	if code := Probe(context.Background(), io.Discard, Dohost{Path: "testdata/none"}, Python{Path: "testdata/none"}, "/"); code == 0 {
		t.Error("it is content without dohost")
	}
}

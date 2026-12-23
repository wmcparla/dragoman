package agent

import (
	"encoding/binary"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func writeTree(t *testing.T, root string, files map[string]string) {
	t.Helper()
	for name, text := range files {
		p := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(text), 0o644); err != nil {
			t.Fatal(err)
		}
	}
}

func payload(t *testing.T, r *rig) map[string]any {
	t.Helper()
	var m map[string]any
	if err := json.Unmarshal(r.a.session.BuildPayload(r.now), &m); err != nil {
		t.Fatal(err)
	}
	return m
}

func TestAdoptedPayload(t *testing.T) {
	r := newRig(t, false, true)
	fdb := make([]byte, 16) // one struct __fdb_entry
	copy(fdb, []byte{2, 0, 0, 0, 2, 1})
	fdb[6] = 1                                     // port_no
	binary.NativeEndian.PutUint32(fdb[8:12], 1500) // 15 s since the last frame
	writeTree(t, r.a.tel.Root, map[string]string{
		"proc/net/dev":                           "Inter-|\n face |\n  lan1: 1000 10 1 2 0 0 0 3 2000 20 4 5 0 0 0 0\n",
		"sys/class/net/lan1/flags":               "0x1003\n",
		"sys/class/net/lan1/carrier":             "1\n",
		"sys/class/net/lan1/speed":               "2500\n",
		"sys/class/net/lan1/duplex":              "full\n",
		"sys/class/net/lan1/brport/state":        "3\n",
		"sys/class/net/lan24/flags":              "0x1003\n",
		"sys/class/net/lan24/carrier":            "1\n",
		"sys/class/net/lan24/speed":              "1000\n",
		"sys/class/net/lan24/duplex":             "full\n",
		"sys/class/net/switch/brif/lan1/port_no": "0x1\n",
		"sys/class/net/switch/brforward":         string(fdb),
	})
	r.a.readShow()
	m := payload(t, r)
	ports := m["port_table"].([]any)
	if len(ports) != 26 {
		t.Fatal(len(ports))
	}
	p1 := ports[0].(map[string]any)
	want := map[string]any{"port_idx": 1.0, "media": "2P5GE", "speed_caps": 1048687.0, "up": true, "enable": true,
		"speed": 2500.0, "full_duplex": true, "autoneg": true, "is_uplink": false, "rx_bytes": 1000.0,
		"rx_packets": 10.0, "rx_errors": 1.0, "rx_dropped": 2.0, "rx_multicast": 3.0, "tx_bytes": 2000.0,
		"tx_packets": 20.0, "tx_errors": 4.0, "tx_dropped": 5.0, "stp_state": "forwarding", "mac_table_count": 1.0}
	for k, v := range want {
		if p1[k] != v {
			t.Errorf("port 1 %s = %v, want %v", k, p1[k], v)
		}
	}
	entry := p1["mac_table"].([]any)[0].(map[string]any)
	if entry["mac"] != "02:00:00:00:02:01" || entry["vlan"] != 30.0 || entry["age"] != 15.0 || entry["uptime"] != 15.0 {
		t.Errorf("mac table %v", entry)
	}
	p25 := ports[24].(map[string]any)
	if p25["media"] != "SFP+" || p25["speed_caps"] != 1048928.0 || p25["up"] != false || p25["stp_state"] != "disabled" {
		t.Errorf("port 25 %v", p25)
	}
	if ports[23].(map[string]any)["is_uplink"] != true {
		t.Error("lan24 is not the uplink")
	}
	if ift := m["if_table"].([]any)[0].(map[string]any); ift["speed"] != 1000.0 || m["uplink"] != "eth0" {
		t.Errorf("if_table %v uplink %v", ift, m["uplink"])
	}
	caps := m["switch_caps"].(map[string]any)
	if caps["feature_caps"] != 64.0 || caps["vlan_caps"] != 6.0 || caps["stp_caps"] != 0.0 || m["fw_caps"] != 2.0 {
		t.Errorf("caps %v fw_caps %v", caps, m["fw_caps"])
	}
	if m["serial"] != "020000000001" || m["uptime"] != 100.0 || m["locating"] != false {
		t.Errorf("serial %v uptime %v locating %v", m["serial"], m["uptime"], m["locating"])
	}
	b, _ := json.Marshal(m)
	for _, never := range []string{"poe", "lldp"} {
		if strings.Contains(string(b), never) {
			t.Errorf("the payload claims %s", never)
		}
	}

	// A minute later the agent has seen the address for a minute; it learned it with the first read.
	r.now = r.now.Add(time.Minute)
	entry = payload(t, r)["port_table"].([]any)[0].(map[string]any)["mac_table"].([]any)[0].(map[string]any)
	if entry["uptime"] != 60.0 {
		t.Errorf("uptime a minute later %v", entry["uptime"])
	}
}

func TestPendingPayloadIsIdentityOnly(t *testing.T) {
	r := newRig(t, false, false)
	m := payload(t, r)
	if m["port_table"] != nil || m["sys_stats"] != nil || m["mac"] != testMAC || m["model"] != "US24PRO" || m["default"] != true {
		t.Fatalf("%v", m)
	}
}

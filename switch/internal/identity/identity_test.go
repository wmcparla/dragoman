package identity

import (
	"encoding/json"
	"testing"
	"time"
)

func TestModel(t *testing.T) {
	m := Model("USPM24P")
	if m["bootrom_version"] != "usw-US_v1.1.3.19-g3998628d" || m["board_rev"] != 10.0 || m["manufacturer_id"] != 52.0 ||
		m["kernel_version"] != "4.4.153" || m["architecture"] != "mips" {
		t.Error(m)
	}
	if m := Model("NOSUCH"); m["bootrom_version"] != "unknown" || m["board_rev"] != nil {
		t.Error(m)
	}
}

// The same ids as agent/identity.py makes: a switch moved from one agent to the other stays the same device.
func TestCommon(t *testing.T) {
	m := Common("02:00:00:00:00:ff", "192.0.2.10", "b", time.Unix(0, 0), 0)
	for k, want := range map[string]any{"anon_id": "a2953aba-ce50-4c14-81ff-deffd595a6c3", "hash_id": "81ffdeffd595a6c3", "service_mac": "02:00:00:00:01:00",
		"connect_request_port": "49564"} {
		if m[k] != want {
			t.Errorf("%s = %v, want %v", k, m[k], want)
		}
	}
}

func TestUptimeText(t *testing.T) {
	for s, want := range map[int64]string{2910295: "33d16h24m55s", 77712: "21h35m12s", 86400: "1d0h0m0s", 5: "5s"} {
		if got := UptimeText(s); got != want {
			t.Errorf("%d: %s, want %s", s, got, want)
		}
	}
}

func TestWire(t *testing.T) {
	b, err := Wire([]byte(`{"default":false,"state":4,"x_authkey":"k","_default_key":false,"ethernet_table":[],"uptime":12345678901}`))
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	json.Unmarshal(b, &m)
	if len(m) != 3 || m["state"] != 2.0 || m["uptime"] != 12345678901.0 {
		t.Error(string(b))
	}
	if b, _ := Wire([]byte(`{"default":true,"state":1}`)); string(b) != `{"default":true,"state":1}` {
		t.Error(string(b))
	}
}

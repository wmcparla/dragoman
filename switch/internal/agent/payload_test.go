package agent

import (
	"encoding/binary"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"syscall"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/identity"
	"github.com/wmcparla/dragoman/switch/internal/lldp"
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
	sent, err := identity.Wire(r.a.session.BuildPayload(r.now))
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(sent, &m); err != nil {
		t.Fatal(err)
	}
	return m
}

func TestAdoptedPayload(t *testing.T) {
	r := newRig(t, false, true)
	// One RTM_NEWNEIGH from the bridge's table: 02:00:00:00:02:01 on lan1 (ifindex 3), no VLAN, last frame 15 s ago.
	neigh := make([]byte, 16+12+12+20)
	binary.NativeEndian.PutUint32(neigh[0:4], uint32(len(neigh)))
	binary.NativeEndian.PutUint16(neigh[4:6], syscall.RTM_NEWNEIGH)
	neigh[16] = syscall.AF_BRIDGE
	binary.NativeEndian.PutUint32(neigh[20:24], 3)
	binary.NativeEndian.PutUint16(neigh[24:26], 0x02) // NUD_REACHABLE
	binary.NativeEndian.PutUint16(neigh[28:30], 10)   // NDA_LLADDR
	binary.NativeEndian.PutUint16(neigh[30:32], 2)
	copy(neigh[32:38], []byte{2, 0, 0, 0, 2, 1})
	binary.NativeEndian.PutUint16(neigh[40:42], 20) // NDA_CACHEINFO
	binary.NativeEndian.PutUint16(neigh[42:44], 3)
	binary.NativeEndian.PutUint32(neigh[52:56], 1500) // ndm_updated, USER_HZ
	r.a.tel.NeighDump = func() ([]byte, error) { return neigh, nil }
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
		"sys/class/net/lan1/ifindex":             "3\n",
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
	if caps["feature_caps"] != 1573886.0 || caps["vlan_caps"] != 6.0 || caps["stp_caps"] != 3.0 || m["fw_caps"] != 2.0 {
		t.Errorf("caps %v fw_caps %v", caps, m["fw_caps"])
	}
	if m["serial"] != "020000000001" || m["uptime"] != 100.0 || m["locating"] != false {
		t.Errorf("serial %v uptime %v locating %v", m["serial"], m["uptime"], m["locating"])
	}
	if p1["port_poe"] != false || p1["poe_caps"] != 0.0 || p1["poe_mode"] != nil || m["total_max_power"] != 0.0 {
		t.Error("the payload claims PoE")
	}
	if lt := m["lldp_table"].([]any); len(lt) != 0 {
		t.Errorf("lldp_table %v with no neighbours", lt)
	}

	// A minute later the agent has seen the address for a minute; it learned it with the first read.
	r.now = r.now.Add(time.Minute)
	entry = payload(t, r)["port_table"].([]any)[0].(map[string]any)["mac_table"].([]any)[0].(map[string]any)
	if entry["uptime"] != 60.0 {
		t.Errorf("uptime a minute later %v", entry["uptime"])
	}
}

func TestPendingPayload(t *testing.T) {
	m := payload(t, newRig(t, false, false))
	if m["state"] != 1.0 || m["default"] != true || m["x_authkey"] != nil || m["_default_key"] != nil ||
		len(m["port_table"].([]any)) != 26 {
		t.Error(m)
	}
}

func TestLLDPTable(t *testing.T) {
	r := newRig(t, false, true)
	r.lldp.heard = []lldp.Heard{
		{Port: "lan24", Neighbour: lldp.Neighbour{ChassisID: "02:00:00:00:00:02", ChassisMAC: true, PortID: "Port 1",
			PortDescr: "Port 1", SystemName: "sw2", TTL: 120}},
		{Port: "lan3", Neighbour: lldp.Neighbour{ChassisID: "c0000201", PortID: "eth0", TTL: 120}}, // not a MAC
	}
	got := payload(t, r)["lldp_table"].([]any)
	want := map[string]any{"chassis_id": "02:00:00:00:00:02", "is_wired": true, "local_port_idx": 24.0,
		"local_port_name": "Port 24", "port_descr": "Port 1", "port_id": "Port 1"}
	if len(got) != 1 || !reflect.DeepEqual(got[0], want) {
		t.Fatalf("lldp_table %v", got)
	}
}

func TestTemperatureAndSFP(t *testing.T) {
	r := newRig(t, false, true)
	writeTree(t, r.a.tel.Root, map[string]string{
		"sys/class/thermal/thermal_zone0/temp":              "97000\n",
		"sys/class/thermal/thermal_zone0/trip_point_0_type": "critical\n",
		"sys/class/thermal/thermal_zone0/trip_point_0_temp": "105000\n",
	})
	page := make([]byte, 256)
	page[0], page[8] = 0x03, 0x04
	copy(page[20:36], "OEM             ")
	copy(page[40:56], "SFP-H10GB-CU3M  ")
	copy(page[56:60], "R   ")
	copy(page[68:84], "SN0001          ")
	r.a.tel.ModuleEEPROM = func(dev string) ([]byte, error) {
		if dev == "lan26" {
			return page, nil
		}
		return nil, syscall.ENODEV
	}
	m := payload(t, r)
	if m["has_temperature"] != true || m["general_temperature"] != 97.0 || m["overheating"] != true || m["sys_error_caps"] != 2.0 {
		t.Errorf("temperature %v %v %v caps %v", m["has_temperature"], m["general_temperature"], m["overheating"], m["sys_error_caps"])
	}
	ports := m["port_table"].([]any)
	if p25 := ports[24].(map[string]any); p25["sfp_found"] != false || p25["sfp_part"] != nil {
		t.Errorf("empty cage %v", p25)
	}
	p26 := ports[25].(map[string]any)
	if p26["sfp_found"] != true || p26["sfp_vendor"] != "OEM" || p26["sfp_part"] != "SFP-H10GB-CU3M" ||
		p26["sfp_serial"] != "SN0001" || p26["sfp_rev"] != "R" || p26["sfp_compliance"] != "DAC" {
		t.Errorf("module %v", p26)
	}
	if _, ok := ports[0].(map[string]any)["sfp_found"]; ok {
		t.Error("a copper port reports sfp_found")
	}
}

// With ustpd the kernel names this switch as the root, which is not known to be so.
func TestSpanningTreeRootOnlyFromTheKernel(t *testing.T) {
	for state, want := range map[string]any{"1": "02:00:00:00:00:0b", "2": nil} {
		r := newRig(t, false, true)
		writeTree(t, r.a.tel.Root, map[string]string{
			"sys/class/net/switch/bridge/priority":  "4096\n",
			"sys/class/net/switch/bridge/stp_state": state + "\n",
			"sys/class/net/switch/bridge/root_id":   "1000.02000000000b\n",
			"sys/class/net/lan1/brport/path_cost":   "4\n",
		})
		os.Remove(filepath.Join(r.a.tel.Root, "sys/class/net/lan1/master"))
		if err := os.Symlink("../switch", filepath.Join(r.a.tel.Root, "sys/class/net/lan1/master")); err != nil {
			t.Fatal(err)
		}
		m := payload(t, r)
		cost := m["port_table"].([]any)[0].(map[string]any)["stp_pathcost"]
		if m["stp_priority"] != 4096.0 || m["root_switch"] != want || (cost != nil) != (want != nil) {
			t.Errorf("stp_state %s: priority %v root %v cost %v", state, m["stp_priority"], m["root_switch"], cost)
		}
	}
}

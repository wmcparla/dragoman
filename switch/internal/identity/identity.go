// Package identity is what the switch reports of itself as the UniFi model it poses as: the values of agent/identity.py,
// where each one's source is told, and the fields every real switch sends whatever its model.
package identity

import (
	"crypto/rand"
	"crypto/sha256"
	_ "embed"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net"
	"strings"
	"time"
)

// models.json is written by tools/identity-json.py from agent/identity.py; never edit it by hand.
//
//go:embed models.json
var modelsJSON []byte

var models = func() map[string]map[string]any {
	var m map[string]map[string]any
	if err := json.Unmarshal(modelsJSON, &m); err != nil {
		panic(err) // a broken build; the tests load it
	}
	return m
}()

// Model is the identity fields of a model code: bootloader, kernel, CPU, board, manufacturer.
func Model(code string) map[string]any {
	if m, ok := models[code]; ok {
		return m
	}
	return models[""]
}

// noLimits is the limits in switch_caps that a real switch without the feature sends as 0.
var noLimits = []string{"etherlight_caps", "max_class_maps", "max_l3_intf", "max_qos_profiles", "max_reserved_routes",
	"max_static_routes"}

func token(n int) string {
	b := make([]byte, n)
	rand.Read(b)
	return hex.EncodeToString(b)
}

var guestToken = strings.ToUpper(token(16)) // new with every start

// Common is the fields every captured UniFi switch sends. The ids are made from the MAC, so they stay the same and no
// two devices share one. bootID is the kernel's.
func Common(mac, ip, bootID string, now time.Time, uptime int64) map[string]any {
	h := sha256.Sum256([]byte("dragoman anon_id " + mac))
	h[6], h[8] = h[6]&0x0f|0x40, h[8]&0x3f|0x80 // a version 4 UUID
	anon := hex.EncodeToString(h[:16])
	port := sha256.Sum256([]byte("dragoman port " + mac))
	return map[string]any{
		"anon_id": fmt.Sprintf("%s-%s-%s-%s-%s", anon[:8], anon[8:12], anon[12:16], anon[16:20], anon[20:]),
		"hash_id": anon[16:], "boot": map[string]any{"id": bootID}, "bootid": 0,
		"guest_token": guestToken, "guest_kicks": 0, "ble_caps": 0, "ever_crash": false, "tm_ready": true,
		"selfrun_beacon": true, "ssh_session_table": []any{}, "dhcp_server_table": []any{}, "last_error_conns": []any{},
		"service_mac": nextMAC(mac), "total_mac_in_used": 6,
		// Where a real switch listens for a nudge to inform at once. Nothing listens here: it informs on time instead.
		"connect_request_ip": ip, "connect_request_port": fmt.Sprint(32768 + int(binary.BigEndian.Uint16(port[:]))%28232),
		"uptime_str": UptimeText(uptime), "timestamp": now.Format("2006-01-02T15:04:05"),
		"time_ms": now.Nanosecond() / 1e6, "discovery_response": false, "internet": true, "has_eth1": false,
		"has_speaker": false, "dualboot": true, "inform_min_interval": 15,
	}
}

func nextMAC(mac string) string {
	hw, err := net.ParseMAC(mac)
	if err != nil {
		return mac
	}
	for i := len(hw) - 1; i >= 0; i-- {
		if hw[i]++; hw[i] != 0 {
			break
		}
	}
	return hw.String()
}

// UptimeText is seconds as 33d16h24m55s, without the leading units that are 0.
func UptimeText(s int64) string {
	var b strings.Builder
	for _, u := range []struct {
		size int64
		name string
	}{{86400, "d"}, {3600, "h"}, {60, "m"}} {
		if n := s / u.size; n > 0 || b.Len() > 0 {
			fmt.Fprintf(&b, "%d%s", n, u.name)
		}
		s %= u.size
	}
	return fmt.Sprintf("%s%ds", b.String(), s)
}

// Wire is the inform as a real switch sends it: without the fields unifi-emu's Session adds that no captured switch has,
// with the state 2
// that all of them report once adopted, and with a 0 for the limits it has nothing of.
func Wire(payload []byte) ([]byte, error) {
	var m map[string]json.RawMessage
	if err := json.Unmarshal(payload, &m); err != nil {
		return nil, err
	}
	delete(m, "x_authkey")
	delete(m, "_default_key")
	delete(m, "ethernet_table")
	if string(m["default"]) == "false" {
		m["state"] = json.RawMessage("2")
	}
	var caps map[string]json.RawMessage
	if json.Unmarshal(m["switch_caps"], &caps) == nil && caps != nil {
		for _, k := range noLimits {
			if _, ok := caps[k]; !ok {
				caps[k] = json.RawMessage("0")
			}
		}
		b, err := json.Marshal(caps)
		if err != nil {
			return nil, err
		}
		m["switch_caps"] = b
	}
	return json.Marshal(m)
}

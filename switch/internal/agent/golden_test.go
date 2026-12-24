package agent

import (
	"encoding/json"
	"flag"
	"os"
	"path/filepath"
	"regexp"
	"syscall"
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/lldp"
)

var update = flag.Bool("update", false, "write the golden files")

// golden compares got with testdata/<name>, or writes the file with -update.
func golden(t *testing.T, name string, got []byte) {
	t.Helper()
	path := filepath.Join("testdata", name)
	if *update {
		if err := os.WriteFile(path, got, 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(want) {
		t.Errorf("%s differs:\n%s", name, got)
	}
}

// The whole inform of the 24 x 2.5G, 2 x SFP+ RTL9302D switch, adopted and pending: -update after a wanted change, and
// read the difference.
func TestTheFirstBoardsInform(t *testing.T) {
	for name, adopted := range map[string]bool{"inform-rtl9302d-adopted.json": true, "inform-rtl9302d-pending.json": false} {
		r := newRig(t, true, adopted)
		r.a.features.Dot1X = false // not there then
		writeTree(t, r.a.tel.Root, map[string]string{
			"proc/sys/kernel/arch":                              "mips\n",
			"proc/sys/kernel/osrelease":                         "6.18.68\n",
			"proc/net/dev":                                      "Inter-|\n face |\n  lan1: 1000 10 1 2 0 0 0 3 2000 20 4 5 0 0 0 0\n",
			"sys/class/net/lan1/flags":                          "0x1003\n",
			"sys/class/net/lan1/carrier":                        "1\n",
			"sys/class/net/lan1/speed":                          "2500\n",
			"sys/class/net/lan1/duplex":                         "full\n",
			"sys/class/net/lan1/brport/state":                   "3\n",
			"sys/class/net/lan24/flags":                         "0x1003\n",
			"sys/class/net/lan24/carrier":                       "1\n",
			"sys/class/net/lan24/speed":                         "2500\n",
			"sys/class/net/lan24/duplex":                        "full\n",
			"sys/class/thermal/thermal_zone0/temp":              "49000\n",
			"sys/class/thermal/thermal_zone0/trip_point_0_type": "critical\n",
			"sys/class/thermal/thermal_zone0/trip_point_0_temp": "105000\n",
		})
		page := make([]byte, 256)
		page[0], page[8] = 0x03, 0x04
		copy(page[20:36], "OEM             ")
		copy(page[40:56], "SFP-H10GB-CU3M  ")
		r.a.tel.ModuleEEPROM = func(dev string) ([]byte, error) {
			if dev == "lan26" {
				return page, nil
			}
			return nil, syscall.ENODEV
		}
		r.lldp.heard = []lldp.Heard{{Port: "lan24", Neighbour: lldp.Neighbour{ChassisID: "02:00:00:00:00:02",
			ChassisMAC: true, PortID: "Port 1", PortDescr: "Port 1", SystemName: "sw2", TTL: 120}}}
		r.a.readShow()
		b, err := json.MarshalIndent(payload(t, r), "", " ")
		if err != nil {
			t.Fatal(err)
		}
		// The fake controller's port changes with every run.
		b = regexp.MustCompile(`127\.0\.0\.1:\d+`).ReplaceAll(b, []byte("127.0.0.1:8080"))
		b = regexp.MustCompile(`"guest_token": "[0-9A-F]{32}"`).ReplaceAll(b, []byte(`"guest_token": "random"`))
		b = regexp.MustCompile(`"timestamp": "[^"]+"`).ReplaceAll(b, []byte(`"timestamp": "local time"`))
		golden(t, name, append(b, '\n'))
	}
}

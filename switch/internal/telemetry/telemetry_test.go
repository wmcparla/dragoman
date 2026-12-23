package telemetry

import (
	"encoding/binary"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// tree writes files under a temporary root.
func tree(t *testing.T, files map[string]string) Reader {
	t.Helper()
	root := t.TempDir()
	for name, text := range files {
		p := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(text), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return Reader{Root: root, Bridge: "switch"}
}

const netDev = `Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
  eth0:   44622     153    0    0    0     0          0         0     9536      100    0    0    0     0       0          0
  lan1: 32883310   23845    1    2    0     0          0       795   331348     2210    3    4    0     0       0          0
lan26:       0       0    0    0    0     0          0         0        0        0    0    0    0     0       0          0
`

func TestPorts(t *testing.T) {
	r := tree(t, map[string]string{
		"proc/net/dev":                     netDev,
		"sys/class/net/lan1/flags":         "0x1003\n",
		"sys/class/net/lan1/carrier":       "1\n",
		"sys/class/net/lan1/speed":         "2500\n",
		"sys/class/net/lan1/duplex":        "full\n",
		"sys/class/net/lan1/brport/state":  "3\n",
		"sys/class/net/lan2/flags":         "0x1003\n",
		"sys/class/net/lan2/carrier":       "0\n",
		"sys/class/net/lan2/speed":         "-1\n",
		"sys/class/net/lan2/duplex":        "unknown\n",
		"sys/class/net/lan2/brport/state":  "0\n",
		"sys/class/net/lan26/flags":        "0x1002\n", // enabled '0': netifd set it down
		"sys/class/net/lan26/brport/state": "0\n",
	})
	ports, err := r.Ports([]string{"lan1", "lan2", "lan26", "lan9"})
	if err != nil {
		t.Fatal(err)
	}
	want := []Port{
		{Netdev: "lan1", Enabled: true, Up: true, Speed: 2500, FullDuplex: true, STPState: "forwarding",
			Counters: Counters{RxBytes: 32883310, RxPackets: 23845, RxErrors: 1, RxDropped: 2, RxMulticast: 795,
				TxBytes: 331348, TxPackets: 2210, TxErrors: 3, TxDropped: 4}},
		{Netdev: "lan2", Enabled: true, STPState: "disabled"},
		{Netdev: "lan26", STPState: "disabled"},
		{Netdev: "lan9"},
	}
	if !reflect.DeepEqual(ports, want) {
		t.Fatalf("got  %+v\nwant %+v", ports, want)
	}
}

func fdbRecord(order binary.ByteOrder, mac []byte, port int, local bool, ageCentis uint32) []byte {
	b := make([]byte, fdbEntrySize)
	copy(b, mac)
	b[6] = byte(port)
	if local {
		b[7] = 1
	}
	order.PutUint32(b[8:12], ageCentis)
	b[12] = byte(port >> 8)
	return b
}

func TestParseFDB(t *testing.T) {
	ports := map[int]string{1: "lan1", 2: "lan2", 0x101: "lan26"}
	for _, order := range []binary.ByteOrder{binary.BigEndian, binary.LittleEndian} {
		var b []byte
		b = append(b, fdbRecord(order, []byte{2, 0, 0, 0, 1, 1}, 1, false, 1234)...)
		b = append(b, fdbRecord(order, []byte{2, 0, 0, 0, 0, 1}, 1, true, 0)...) // the bridge's own
		b = append(b, fdbRecord(order, []byte{2, 0, 0, 0, 1, 2}, 0x101, false, 99)...)
		b = append(b, fdbRecord(order, []byte{2, 0, 0, 0, 1, 3}, 7, false, 0)...) // no such port
		b = append(b, 0, 0, 0)                                                    // a torn record
		got := parseFDB(b, order, ports)
		want := []FDBEntry{{MAC: "02:00:00:00:01:01", Netdev: "lan1", Age: 12}, {MAC: "02:00:00:00:01:02", Netdev: "lan26", Age: 0}}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("%v: got %+v", order, got)
		}
	}
}

func TestFDBNamesPortsByTheirNumber(t *testing.T) {
	rec := fdbRecord(binary.NativeEndian, []byte{2, 0, 0, 0, 1, 1}, 3, false, 500)
	r := tree(t, map[string]string{
		"sys/class/net/switch/brforward":          string(rec),
		"sys/class/net/switch/brif/lan7/port_no":  "0x3\n",
		"sys/class/net/switch/brif/lan24/port_no": "0x18\n",
	})
	got, err := r.FDB()
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, []FDBEntry{{MAC: "02:00:00:00:01:01", Netdev: "lan7", Age: 5}}) {
		t.Fatalf("%+v", got)
	}
}

func TestSystem(t *testing.T) {
	r := tree(t, map[string]string{
		"proc/uptime":               "137.52 210.00\n",
		"proc/loadavg":              "0.35 0.24 0.09 1/80 1234\n",
		"proc/meminfo":              "MemTotal:         506064 kB\nMemFree:          468768 kB\nMemAvailable:     433512 kB\nBuffers:               0 kB\nCached:            10204 kB\n",
		"proc/stat":                 "cpu  1972 0 5372 19847 4 0 7 0 0 0\ncpu0 1972 0 5372 19847 4 0 7 0 0 0\n",
		"proc/sys/kernel/osrelease": "6.18.68\n",
		"proc/sys/kernel/hostname":  "OpenWrt\n",
	})
	s, err := r.System()
	if err != nil {
		t.Fatal(err)
	}
	want := System{Uptime: 137, Load: [3]string{"0.35", "0.24", "0.09"}, MemTotal: 506064 * 1024,
		MemUsed: (506064 - 433512) * 1024, CPU: CPUTimes{Total: 27202, Idle: 19851}, Kernel: "6.18.68", Hostname: "OpenWrt"}
	if s != want {
		t.Fatalf("got  %+v\nwant %+v", s, want)
	}
	if p := CPUPercent(CPUTimes{Total: 1000, Idle: 900}, CPUTimes{Total: 1100, Idle: 950}); p != 50 {
		t.Fatal(p)
	}
	if p := CPUPercent(CPUTimes{Total: 1000, Idle: 900}, CPUTimes{Total: 1000, Idle: 900}); p != 0 {
		t.Fatal(p)
	}
}

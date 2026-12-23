package telemetry

import (
	"encoding/binary"
	"os"
	"path/filepath"
	"reflect"
	"syscall"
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

// neighMsg is one RTM_NEWNEIGH message of family AF_BRIDGE as the kernel sends it, in host byte order. vlan 0 and
// age -1 leave those attributes out.
func neighMsg(ifindex int32, state uint16, flags uint8, mac []byte, vlan uint16, age int) []byte {
	attr := func(typ uint16, v []byte) []byte {
		b := make([]byte, (4+len(v)+3)&^3)
		binary.NativeEndian.PutUint16(b[0:2], uint16(4+len(v)))
		binary.NativeEndian.PutUint16(b[2:4], typ)
		copy(b[4:], v)
		return b
	}
	body := make([]byte, ndmsgLen)
	body[0] = syscall.AF_BRIDGE
	binary.NativeEndian.PutUint32(body[4:8], uint32(ifindex))
	binary.NativeEndian.PutUint16(body[8:10], state)
	body[10] = flags
	body = append(body, attr(ndaLLAddr, mac)...)
	if vlan != 0 {
		v := make([]byte, 2)
		binary.NativeEndian.PutUint16(v, vlan)
		body = append(body, attr(ndaVLAN, v)...)
	}
	if age >= 0 {
		ci := make([]byte, 16)
		binary.NativeEndian.PutUint32(ci[8:12], uint32(age*userHZ))
		body = append(body, attr(ndaCacheInfo, ci)...)
	}
	hdr := make([]byte, syscall.NLMSG_HDRLEN)
	binary.NativeEndian.PutUint32(hdr[0:4], uint32(len(hdr)+len(body)))
	binary.NativeEndian.PutUint16(hdr[4:6], syscall.RTM_NEWNEIGH)
	return append(hdr, body...)
}

func TestFDB(t *testing.T) {
	mac := func(last byte) []byte { return []byte{2, 0, 0, 0, 1, last} }
	var rib []byte
	for _, m := range [][]byte{
		neighMsg(5, 0x02, ntfSelf, mac(1), 30, -1),      // learned by the chip on lan1, VLAN 30
		neighMsg(5, 0x02, 0, mac(1), 30, 12),            // the same address in the bridge's table, with its age
		neighMsg(5, 0x02, ntfSelf, mac(1), 1, -1),       // the same address on another VLAN
		neighMsg(28, 0x02, ntfSelf, mac(2), 0, -1),      // no VLAN, on lan24
		neighMsg(28, nudNoARP, ntfSelf, mac(3), 30, -1), // added by hand
		neighMsg(5, nudPermanent, 0, mac(4), 1, 0),      // the bridge's own address
		neighMsg(99, 0x02, ntfSelf, mac(5), 30, -1),     // not a bridge port
	} {
		rib = append(rib, m...)
	}
	r := tree(t, map[string]string{
		"sys/class/net/switch/brif/lan1/x":  "",
		"sys/class/net/switch/brif/lan24/x": "",
		"sys/class/net/lan1/ifindex":        "5\n",
		"sys/class/net/lan24/ifindex":       "28\n",
	})
	r.NeighDump = func() ([]byte, error) { return rib, nil }
	got, err := r.FDB()
	if err != nil {
		t.Fatal(err)
	}
	want := []FDBEntry{
		{MAC: "02:00:00:00:01:01", Netdev: "lan1", VLAN: 30, Age: 12},
		{MAC: "02:00:00:00:01:01", Netdev: "lan1", VLAN: 1},
		{MAC: "02:00:00:00:01:02", Netdev: "lan24"},
		{MAC: "02:00:00:00:01:03", Netdev: "lan24", VLAN: 30, Static: true},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got  %+v\nwant %+v", got, want)
	}
}

func TestFDBTornMessage(t *testing.T) {
	m := neighMsg(5, 0x02, ntfSelf, []byte{2, 0, 0, 0, 1, 1}, 30, -1)
	binary.NativeEndian.PutUint16(m[syscall.NLMSG_HDRLEN+ndmsgLen:], 200) // an attribute longer than the message
	msgs, err := syscall.ParseNetlinkMessage(m)
	if err != nil {
		t.Fatal(err)
	}
	if got := parseNeigh(msgs, map[int32]string{5: "lan1"}); len(got) != 0 {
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

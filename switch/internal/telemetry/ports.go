// Package telemetry reads the switch's state for the inform from /proc, /sys and one netlink dump for the MAC
// tables: no processes are started (docs/switch.md, "What is reported").
package telemetry

import (
	"bufio"
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// Reader reads from a root, "/" on the switch and a directory of fake files in tests.
type Reader struct {
	Root   string
	Bridge string // the bridge netdev: "switch"
	// NeighDump returns the netlink messages answering an RTM_GETNEIGH dump of family AF_BRIDGE; nil asks the kernel.
	// Tests set it.
	NeighDump func() ([]byte, error)
	// ModuleEEPROM returns the first bytes of the SFP module in a netdev's cage (syscall.ENODEV for an empty cage);
	// nil asks the kernel. Tests set it.
	ModuleEEPROM func(netdev string) ([]byte, error)
	// LinkSettings returns a netdev's supported link modes (ETHTOOL_GLINKSETTINGS) and LinkDump the answer to an
	// RTM_GETLINK dump; nil asks the kernel. Tests set them.
	LinkSettings func(netdev string) ([]uint32, error)
	LinkDump     func() ([]byte, error)
}

func (r Reader) path(p ...string) string { return filepath.Join(append([]string{r.Root}, p...)...) }

// readTrim is a sysfs file's text without the newline; "" when it cannot be read (a down port's speed is EINVAL).
func (r Reader) readTrim(p ...string) string {
	b, err := os.ReadFile(r.path(p...))
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

// Counters is one netdev's line of /proc/net/dev.
type Counters struct {
	RxBytes, RxPackets, RxErrors, RxDropped, RxMulticast uint64
	TxBytes, TxPackets, TxErrors, TxDropped              uint64
}

// Port is what the inform reports of one port.
type Port struct {
	Netdev     string
	Enabled    bool // administratively up (IFF_UP): netifd takes a port down for enabled '0'
	Up         bool // link
	Speed      int  // Mbit/s, 0 when down
	FullDuplex bool
	MTU        int
	LinkDowns  int    // since the netdev was made
	PathCost   int    // spanning tree; 0 when not a bridge port
	STPState   string // disabled, listening, learning, forwarding, blocking; "" when not a bridge port
	Counters
}

// stpStates is the kernel's bridge port states (BR_STATE_*), as brport/state gives them.
var stpStates = []string{"disabled", "listening", "learning", "forwarding", "blocking"}

// Ports reads each netdev: link from /sys/class/net/<dev>, counters from one read of /proc/net/dev. A netdev that
// is not there reads as down with zero counters.
func (r Reader) Ports(netdevs []string) ([]Port, error) {
	counters, err := r.netDev()
	if err != nil {
		return nil, err
	}
	out := make([]Port, 0, len(netdevs))
	for _, dev := range netdevs {
		p := Port{Netdev: dev, Counters: counters[dev]}
		flags, _ := strconv.ParseUint(strings.TrimPrefix(r.readTrim("sys/class/net", dev, "flags"), "0x"), 16, 32)
		p.Enabled = flags&1 != 0
		p.Up = p.Enabled && r.readTrim("sys/class/net", dev, "carrier") == "1"
		if p.Up {
			if n, err := strconv.Atoi(r.readTrim("sys/class/net", dev, "speed")); err == nil && n > 0 {
				p.Speed = n
			}
			p.FullDuplex = r.readTrim("sys/class/net", dev, "duplex") == "full"
		}
		p.STPState = r.STPState(dev)
		p.MTU, _ = strconv.Atoi(r.readTrim("sys/class/net", dev, "mtu"))
		p.LinkDowns, _ = strconv.Atoi(r.readTrim("sys/class/net", dev, "carrier_down_count"))
		p.PathCost, _ = strconv.Atoi(r.readTrim("sys/class/net", dev, "brport/path_cost"))
		out = append(out, p)
	}
	return out, nil
}

// STPState is a bridge port's spanning tree state, "" for a netdev that is none.
func (r Reader) STPState(dev string) string {
	if n, err := strconv.Atoi(r.readTrim("sys/class/net", dev, "brport/state")); err == nil && n >= 0 && n < len(stpStates) {
		return stpStates[n]
	}
	return ""
}

// netDev reads /proc/net/dev: per netdev, receive bytes packets errs drop fifo frame compressed multicast, then
// transmit bytes packets errs drop ...
func (r Reader) netDev() (map[string]Counters, error) {
	b, err := os.ReadFile(r.path("proc/net/dev"))
	if err != nil {
		return nil, err
	}
	out := map[string]Counters{}
	sc := bufio.NewScanner(bytes.NewReader(b))
	for sc.Scan() {
		name, rest, ok := strings.Cut(sc.Text(), ":")
		if !ok {
			continue
		}
		f := strings.Fields(rest)
		if len(f) < 16 {
			continue
		}
		n := make([]uint64, 16)
		for i := range n {
			if n[i], err = strconv.ParseUint(f[i], 10, 64); err != nil {
				return nil, fmt.Errorf("/proc/net/dev: %s: %q is not a counter", strings.TrimSpace(name), f[i])
			}
		}
		out[strings.TrimSpace(name)] = Counters{RxBytes: n[0], RxPackets: n[1], RxErrors: n[2], RxDropped: n[3],
			RxMulticast: n[7], TxBytes: n[8], TxPackets: n[9], TxErrors: n[10], TxDropped: n[11]}
	}
	return out, sc.Err()
}

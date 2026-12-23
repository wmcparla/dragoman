package telemetry

import (
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
)

// FDBEntry is one address the bridge has learned on a port.
type FDBEntry struct {
	MAC    string
	Netdev string
	Age    int // seconds since the last frame from it
}

// fdbEntrySize is sizeof(struct __fdb_entry) (linux/if_bridge.h): mac_addr[6], port_no u8, is_local u8,
// ageing_timer_value u32 (1/100 s), port_hi u8, pad0 u8, unused u16.
const fdbEntrySize = 16

// FDB reads the bridge's forwarding database from /sys/class/net/<bridge>/brforward, the kernel's own records in
// host byte order, and names each entry's port by brif/<port>/port_no. The bridge's own addresses (is_local) are
// left out. The VLAN of an entry is not in this file.
func (r Reader) FDB() ([]FDBEntry, error) {
	ports, err := r.portNumbers()
	if err != nil {
		return nil, err
	}
	f, err := os.Open(r.path("sys/class/net", r.Bridge, "brforward"))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	// The kernel hands out whole records only, from an offset that is a multiple of their size, and a read too
	// small for one record returns nothing: read in a buffer of whole records until it returns nothing.
	var b []byte
	buf := make([]byte, 256*fdbEntrySize)
	for {
		n, err := f.Read(buf)
		b = append(b, buf[:n]...)
		if err == io.EOF || n == 0 {
			break
		}
		if err != nil {
			return nil, err
		}
		if len(b) > 1<<20 {
			return nil, fmt.Errorf("brforward: over 1 MB")
		}
	}
	return parseFDB(b, binary.NativeEndian, ports), nil
}

// parseFDB reads brforward records; an entry on a port number not in ports is left out.
func parseFDB(b []byte, order binary.ByteOrder, ports map[int]string) []FDBEntry {
	var out []FDBEntry
	for ; len(b) >= fdbEntrySize; b = b[fdbEntrySize:] {
		if b[7] != 0 { // is_local
			continue
		}
		dev, ok := ports[int(b[6])|int(b[12])<<8]
		if !ok {
			continue
		}
		out = append(out, FDBEntry{MAC: net.HardwareAddr(b[:6]).String(), Netdev: dev, Age: int(order.Uint32(b[8:12]) / 100)})
	}
	return out
}

// portNumbers is {bridge port number: netdev} from /sys/class/net/<bridge>/brif/*/port_no (hex, "0x3").
func (r Reader) portNumbers() (map[int]string, error) {
	dir := r.path("sys/class/net", r.Bridge, "brif")
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	out := map[int]string{}
	for _, e := range entries {
		raw := r.readTrim("sys/class/net", r.Bridge, "brif", e.Name(), "port_no")
		n, err := strconv.ParseUint(strings.TrimPrefix(raw, "0x"), 16, 16)
		if err != nil {
			return nil, fmt.Errorf("%s/%s/port_no: %q", dir, e.Name(), raw)
		}
		out[int(n)] = e.Name()
	}
	return out, nil
}

package telemetry

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestDefaultRouteAndIPv6(t *testing.T) {
	root := t.TempDir()
	if got := (Reader{Root: root}).DefaultRoute(); got != (Route{}) {
		t.Error(got)
	}
	// As the running CPU would print it: little and big endian differ.
	var gw uint32
	for n := range uint32(4) {
		if nativeBytes(1 << (8 * n))[0] == 1 {
			gw |= 192 << (8 * n)
		}
		if nativeBytes(1 << (8 * n))[2] == 1 {
			gw |= 2 << (8 * n)
		}
		if nativeBytes(1 << (8 * n))[3] == 1 {
			gw |= 1 << (8 * n)
		}
	}
	os.MkdirAll(filepath.Join(root, "proc/net"), 0o755)
	for name, text := range map[string]string{
		"route":    fmt.Sprintf("Iface Dest Gw\nbr0 00000000 %08X 0003 0 0 0 00000000 0 0 0\n", gw),
		"arp":      "IP HW Flags MAC\n192.0.2.1 0x1 0x2 02:00:00:00:00:01 * br0\n",
		"if_inet6": "20010db8000000000000000000000001 02 40 00 80 br0\n00000000000000000000000000000001 01 80 10 80 lo\n",
	} {
		os.WriteFile(filepath.Join(root, "proc/net", name), []byte(text), 0o644)
	}
	r := Reader{Root: root}
	if got := r.DefaultRoute(); got != (Route{"br0", "192.0.2.1", "02:00:00:00:00:01"}) {
		t.Error(got)
	}
	if got := r.IPv6("br0"); !slices.Equal(got, []string{"2001:db8::1/64"}) {
		t.Error(got)
	}
}

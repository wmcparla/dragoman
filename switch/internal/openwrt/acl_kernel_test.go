package openwrt

import (
	"encoding/binary"
	"math/rand"
	"net"
	"net/netip"
	"os"
	"os/exec"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
)

// The rules as tc and a kernel read them, in a network namespace of its own: frames go in on one end of a cable and the
// filters on the other must drop as many as the list blocks. Without skip_sw, as there is no switch chip. Skipped where
// namespaces are not allowed, unless NETNS_TESTS=1.
func TestACLInAKernel(t *testing.T) {
	if os.Getenv("ACL_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^TestACLInAKernel$", "-test.v")
		cmd.Env = append(os.Environ(), "ACL_CHILD=1")
		cmd.SysProcAttr = &syscall.SysProcAttr{Cloneflags: syscall.CLONE_NEWUSER | syscall.CLONE_NEWNET,
			UidMappings: []syscall.SysProcIDMap{{ContainerID: 0, HostID: os.Getuid(), Size: 1}},
			GidMappings: []syscall.SysProcIDMap{{ContainerID: 0, HostID: os.Getgid(), Size: 1}}}
		out, err := cmd.CombinedOutput()
		if (err != nil && len(out) == 0) || strings.Contains(string(out), "no namespace") {
			if os.Getenv("NETNS_TESTS") == "1" {
				t.Fatalf("no network namespace: %v %s", err, out)
			}
			t.Skipf("no network namespace: %v", err)
		}
		if err != nil {
			t.Fatalf("%s", out)
		}
		return
	}
	for _, args := range []string{"link add lan1 type veth peer name far1", "link set lan1 up", "link set far1 up"} {
		if out, err := exec.Command("ip", strings.Fields(args)...).CombinedOutput(); err != nil {
			t.Fatalf("no namespace: ip %s: %v %s", args, err, out)
		}
	}
	tc := func(args ...string) string {
		out, err := exec.Command("tc", args...).CombinedOutput()
		if err != nil {
			t.Fatalf("tc %s: %v %s", strings.Join(args, " "), err, out)
		}
		return string(out)
	}
	ifc, err := net.InterfaceByName("far1")
	if err != nil {
		t.Fatal(err)
	}
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		t.Fatal(err)
	}
	rnd := rand.New(rand.NewSource(2))
	addrs := []string{"10.0.0.7", "10.0.0.6", "10.0.1.1", "192.0.2.9", "198.51.100.7"}
	ports := []int{53, 443, 1000, 1024, 40000}
	one := Layout{Ports: []PortInfo{{Netdev: "lan1", Kind: Copper, Speed: 1000}}}
	for _, list := range [][]string{
		{"deny udp any - any 53"},
		{"permit tcp 10.0.0.1/24 - 198.51.100.7/32 443", "deny ip any - 198.51.100.0/24 -"},
		{"permit udp any 1000 10.0.0.7/32 -", "deny udp any - 10.0.0.0/8 -", "deny tcp 10.0.0.7/32 - any -"},
		{"permit ip 10.0.0.7/32 - any -", "permit tcp any - any 443", "deny ip any - any -"},
	} {
		cfg := aclCfg(t, list...)
		var notes []string
		rules := ACLRules(cfg, one, nil, Path{}, &notes)
		if len(rules) == 0 {
			t.Fatalf("%q: no rules: %q", list, notes)
		}
		tc("qdisc", "add", "dev", "lan1", "clsact")
		for _, r := range rules {
			args := slices.DeleteFunc(slices.Clone(r.Args), func(s string) bool { return s == "skip_sw" })
			tc(append([]string{"filter", "add", "dev", r.Dev, r.Hook}, args...)...)
		}
		want := 0
		for range 400 {
			p := packet{[]string{"tcp", "udp", "icmp"}[rnd.Intn(3)], netip.MustParseAddr(addrs[rnd.Intn(5)]),
				netip.MustParseAddr(addrs[rnd.Intn(5)]), 0, 0}
			if p.proto != "icmp" {
				p.sport, p.dport = ports[rnd.Intn(5)], ports[rnd.Intn(5)]
			}
			if !passes(cfg.ACL, p) {
				want++
			}
			if err := syscall.Sendto(fd, frame(p), 0, &syscall.SockaddrLinklayer{Ifindex: ifc.Index, Halen: 6}); err != nil {
				t.Fatal(err)
			}
		}
		m := regexp.MustCompile(`dropped (\d+)`).FindStringSubmatch(tc("-s", "qdisc", "show", "dev", "lan1", "clsact"))
		if m == nil {
			t.Fatal("no drop counter")
		}
		if got, _ := strconv.Atoi(m[1]); got != want || want < 20 || want > 395 {
			t.Errorf("%q: %d filters dropped %d of 400, want %d", list, len(rules), got, want)
		}
		tc("qdisc", "del", "dev", "lan1", "clsact")
	}
}

// frame is a packet on the wire, with an empty payload.
func frame(p packet) []byte {
	b := make([]byte, 60)
	copy(b, []byte{2, 0, 0, 0, 0, 1, 2, 0, 0, 0, 0, 2, 8, 0})
	ip := b[14:]
	ip[0], ip[3], ip[8] = 0x45, 46, 64
	ip[9] = map[string]byte{"icmp": 1, "tcp": 6, "udp": 17}[p.proto]
	copy(ip[12:], p.src.AsSlice())
	copy(ip[16:], p.dst.AsSlice())
	if p.proto == "icmp" {
		ip[20] = 8
		return b
	}
	binary.BigEndian.PutUint16(ip[20:], uint16(p.sport))
	binary.BigEndian.PutUint16(ip[22:], uint16(p.dport))
	ip[32] = 0x50
	return b
}

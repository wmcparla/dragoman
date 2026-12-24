package openwrt

import (
	"os"
	"os/exec"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"

	"net"
)

// The QoS and storm filters as tc and a kernel read them, in a network namespace of its own. The priority a filter sets is
// read back from the band of a strict qdisc each frame leaves by, with the queues the driver takes. Without skip_sw, as
// there is no switch chip; l2_miss is set by a bridge the frame has passed, so of that only the syntax is tried.
func TestQoSInAKernel(t *testing.T) {
	if os.Getenv("QOS_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^TestQoSInAKernel$", "-test.v")
		cmd.Env = append(os.Environ(), "QOS_CHILD=1")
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
		if strings.Contains(string(out), "no module") {
			t.Skipf("%s", out)
		}
		if err != nil {
			t.Fatalf("%s", out)
		}
		return
	}
	run := func(what string, args ...string) string {
		out, err := exec.Command(args[0], args[1:]...).CombinedOutput()
		if err != nil {
			t.Fatalf("%s: %s: %v %s", what, strings.Join(args, " "), err, out)
		}
		return string(out)
	}
	// No IPv6 addresses: the kernel would send frames of its own for them (to 33:33:...), and the multicast limit counts those.
	for _, args := range []string{"link add far1 type veth peer name lan1", "link add out1 type dummy",
		"link set lan1 addrgenmode none", "link set far1 addrgenmode none", "link set out1 addrgenmode none",
		"link set lan1 up", "link set far1 up", "link set out1 up"} {
		run("no namespace", append([]string{"ip"}, strings.Fields(args)...)...)
	}
	// What a filter gave its priority to goes on to a port with the queues in the driver's order.
	if out, err := exec.Command("tc", append([]string{"qdisc", "replace", "dev", "out1"}, StrictQueues...)...).CombinedOutput(); err != nil {
		t.Fatalf("no module: %v %s", err, out)
	}
	bands := func() []int { // packets by queue
		var out []int
		for band := 8; band >= 1; band-- {
			text := run("tc", "tc", "-s", "class", "show", "dev", "out1", "classid", QoSHandle+strconv.Itoa(band))
			m := regexp.MustCompile(`Sent \d+ bytes (\d+) pkt`).FindStringSubmatch(text)
			if m == nil {
				t.Fatalf("band %d: %q", band, text)
			}
			n, _ := strconv.Atoi(m[1])
			out = append(out, n)
		}
		return out
	}
	ifc, err := net.InterfaceByName("far1")
	if err != nil {
		t.Fatal(err)
	}
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		t.Fatal(err)
	}
	send := func(b []byte) {
		if err := syscall.Sendto(fd, b, 0, &syscall.SockaddrLinklayer{Ifindex: ifc.Index, Halen: 6}); err != nil {
			t.Fatal(err)
		}
	}
	add := func(rules []TCRule) {
		run("tc", "tc", "qdisc", "add", "dev", "lan1", "clsact")
		for _, r := range rules {
			args := slices.DeleteFunc(slices.Clone(r.Args), func(s string) bool { return s == "skip_sw" })
			if r.IsQoS() { // and out of the other port, where its queue shows
				args = append(args, "pipe", "action", "mirred", "egress", "redirect", "dev", "out1")
			}
			full := append([]string{"tc", "filter", "add", "dev", r.Dev, r.Hook}, args...)
			if out, err := exec.Command(full[0], full[1:]...).CombinedOutput(); err != nil {
				if strings.Contains(string(out), `What is "l2_miss"`) { // an iproute2 older than 6.5, as on Ubuntu 24.04
					t.Logf("this tc has no l2_miss: that rule is left out")
					continue
				}
				t.Fatalf("tc: %s: %v %s", strings.Join(full, " "), err, out)
			}
		}
	}

	cfg := profile(t, "match.dscp=46 match.protocol=17 match.dstl4port=5004 mark.queue=6", "match.dscp=46 mark.queue=3",
		"match.protocol=17 match.dstl4port=5353 mark.queue=4", "match.protocol=17 match.dstl4port=5354 mark.queue=4",
		"match.precedence=7 mark.queue=7", "match.cos=5 mark.queue=5", "match.cos=2 match.protocol=6 match.srcl4port=1720 mark.queue=2")
	cfg.Ports = map[int]*Port{1: cfg.Ports[3]}
	one := Layout{Ports: []PortInfo{{Netdev: "lan1", Kind: Copper, Speed: 1000}}}
	var notes []string
	rules := QoSRules(cfg, one, &notes)
	if len(rules) == 0 || len(notes) != 0 {
		t.Fatalf("%d rules, notes %q", len(rules), notes)
	}
	add(rules)
	for _, c := range []struct {
		what  string
		frame []byte
		queue int // -1: no policy
	}{
		{"DSCP 46 to UDP 5004: the first of two that match", ipFrame(4, 17, 46<<2, 9, 5004, -1), 6},
		{"the same over IPv6", ipFrame(6, 17, 46<<2, 9, 5004, -1), 6},
		{"DSCP 46 elsewhere", ipFrame(4, 17, 46<<2, 9, 80, -1), 3},
		{"UDP 5353, any DSCP", ipFrame(4, 17, 0, 9, 5353, -1), 4},
		{"UDP 5354", ipFrame(6, 17, 0, 9, 5354, -1), 4},
		{"UDP 5355", ipFrame(4, 17, 0, 9, 5355, -1), -1},
		{"precedence 7", ipFrame(4, 6, 0xe0, 9, 80, -1), 7},
		{"802.1p 5", ipFrame(4, 6, 0, 9, 80, 5), 5},
		{"802.1p 2 with its TCP port", ipFrame(4, 6, 0, 1720, 80, 2), 2},
		{"802.1p 2 with another", ipFrame(4, 6, 0, 1721, 80, 2), -1},
	} {
		before := bands()
		for range 5 {
			send(c.frame)
		}
		after := bands()
		for q := range after {
			want := 0
			if q == c.queue {
				want = 5
			}
			if got := after[q] - before[q]; got != want {
				t.Errorf("%s: %d frames in queue %d, want %d", c.what, got, q, want)
			}
		}
	}
	run("tc", "tc", "qdisc", "del", "dev", "lan1", "clsact")

	// Storm limits: broadcast frames count against their own limit only, though the multicast filter names them too.
	storm := udm(t, "switch.port.1.stormctrl.status=enabled", "switch.port.1.stormctrl.mcast=10")
	storm.StormMcast, storm.StormUcast = true, true
	rules = TCRules(storm, one, &notes)
	if len(rules) != 2 {
		t.Fatalf("%q", rules)
	}
	add(rules)
	dropped := func() int {
		m := regexp.MustCompile(`dropped (\d+)`).FindStringSubmatch(run("tc", "tc", "-s", "qdisc", "show", "dev", "lan1", "clsact"))
		n, _ := strconv.Atoi(m[1])
		return n
	}
	for _, c := range []struct {
		what string
		dst  []byte
		drop bool
	}{{"broadcast", []byte{255, 255, 255, 255, 255, 255}, false}, {"unicast", []byte{2, 0, 0, 0, 0, 1}, false},
		{"multicast", []byte{1, 0, 0x5e, 1, 2, 3}, true}, {"IPv6 multicast", []byte{0x33, 0x33, 0, 0, 0, 1}, true}} {
		f := ipFrame(4, 17, 0, 9, 9, -1)
		copy(f, c.dst)
		before := dropped()
		for range 200 {
			send(f)
		}
		if n := dropped() - before; c.drop && n < 150 || !c.drop && n != 0 {
			t.Errorf("%s: %d of 200 dropped", c.what, n)
		}
	}
	run("tc", "tc", "qdisc", "del", "dev", "lan1", "clsact")
	storm.Ports[1].Keys["stormctrl.ucast"] = "10"
	add(TCRules(storm, one, &notes)) // l2_miss is taken
}

// ipFrame is a frame with an empty payload; prio is its 802.1p priority in VLAN 7, -1 for no tag.
func ipFrame(version, proto int, tos byte, sport, dport, prio int) []byte {
	b := []byte{2, 0, 0, 0, 0, 1, 2, 0, 0, 0, 0, 2}
	if prio >= 0 {
		b = append(b, 0x81, 0, byte(prio<<5), 7)
	}
	ports := []byte{byte(sport >> 8), byte(sport), byte(dport >> 8), byte(dport)}
	if version == 4 {
		b = append(b, 8, 0, 0x45, tos, 0, 46, 0, 0, 0, 0, 64, byte(proto), 0, 0, 10, 0, 0, 1, 10, 0, 0, 2)
	} else {
		b = append(b, 0x86, 0xdd, 0x60|tos>>4, tos<<4, 0, 0, 0, 26, byte(proto), 64)
		b = append(b, make([]byte, 32)...)
	}
	b = append(b, ports...)
	return append(b, 0, 26, 0, 0, 0, 0, 0, 0, 0x50, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
}

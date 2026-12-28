package dot1x

import (
	"bytes"
	"context"
	"log"
	"net"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/bridge"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// onABridge runs the rest of a test in a network namespace of its own, with a real Linux bridge, "switch", whose ports lan1 and lan2 are
// cables to host1 and host2. It returns nil in the parent, where the test is over. Skipped where namespaces are not allowed, unless
// NETNS_TESTS=1.
func onABridge(t *testing.T) (run func(string) string) {
	if os.Getenv("DOT1X_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^"+t.Name()+"$", "-test.v")
		cmd.Env = append(os.Environ(), "DOT1X_CHILD=1")
		cmd.SysProcAttr = &syscall.SysProcAttr{Cloneflags: syscall.CLONE_NEWUSER | syscall.CLONE_NEWNET | syscall.CLONE_NEWNS,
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
		return nil
	}
	run = func(args string) string {
		f := strings.Fields(args)
		out, err := exec.Command(f[0], f[1:]...).CombinedOutput()
		if err != nil {
			t.Fatalf("no namespace: %s: %v %s", args, err, out)
		}
		return string(out)
	}
	// The links' state is read from /sys, which shows the namespace it was mounted in.
	if err := syscall.Mount("none", "/", "", syscall.MS_REC|syscall.MS_PRIVATE, ""); err != nil {
		t.Fatalf("no namespace: %v", err)
	}
	if err := syscall.Mount("sysfs", "/sys", "sysfs", 0, ""); err != nil {
		t.Fatalf("no namespace: /sys: %v", err)
	}
	run("ip link set lo up")
	run("ip link add switch type bridge vlan_filtering 1")
	run("ip link set switch up")
	for _, n := range []string{"1", "2"} {
		run("ip link add lan" + n + " type veth peer name host" + n)
		run("ip link set lan" + n + " master switch")
		run("ip link set lan" + n + " up")
		run("ip link set host" + n + " up")
	}
	return run
}

func TestOnABridge(t *testing.T) {
	run := onABridge(t)
	if run == nil {
		return
	}
	heard := make(chan mac, 100)
	far, err := listen("host2", received2(), 200, func(f []byte) { heard <- mac(f[6:12]) })
	if err != nil {
		t.Fatal(err)
	}
	near, err := listen("host1", eapolFilter(), 200, func([]byte) {})
	if err != nil {
		t.Fatal(err)
	}
	defer far.close()
	defer near.close()
	data := func(m mac) []byte {
		return append(append(append(bytes.Repeat([]byte{0xff}, 6), m[:]...), 0x12, 0x34), make([]byte, 60)...)
	}
	passes := func(m mac) bool {
		time.Sleep(50 * time.Millisecond)
		for len(heard) > 0 { // of the time before
			<-heard
		}
		for range 5 {
			if err := near.send("host1", data(m)); err != nil {
				t.Fatal(err)
			}
		}
		end := time.After(300 * time.Millisecond)
		for {
			select {
			case got := <-heard:
				if got == m {
					return true
				}
			case <-end:
				return false
			}
		}
	}
	within := func(d time.Duration, f func() bool) bool {
		for end := time.Now().Add(d); time.Now().Before(end); {
			if f() {
				return true
			}
		}
		return false
	}
	if !within(5*time.Second, func() bool { return passes(b) }) {
		t.Fatal("control: nothing passes before the port is controlled")
	}
	var logs bytes.Buffer
	kernel := bridge.Netlink{}
	s := &Service{MAC: ownMAC, Bridge: kernel, Wire: &Sockets{}, Changes: kernel.Changes, Log: log.New(&logs, "", 0)}
	d := openwrt.Dot1X{Servers: []openwrt.Dot1XServer{accepts(t, nil, a)}, VLANs: []int{1},
		Ports: map[string]openwrt.Dot1XPort{"lan1": {Index: 1, Mode: openwrt.Dot1XMACBased, Native: 1}}}
	s.Set(d, nil)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); s.Run(ctx) }()
	time.Sleep(500 * time.Millisecond)
	for _, to := range []mac{paeGroup, {0x01, 0x80, 0xc2, 0, 0, 0x0e}, {0x01, 0x80, 0xc2, 0, 0, 0x02}} {
		f := data(b)
		copy(f, to[:])
		_ = near.send("host1", f) // the bridge learns the sender of these on a locked port that learns
	}
	if passes(b) {
		t.Error("a host the server does not know passes")
	}
	if !within(5*time.Second, func() bool { return passes(a) }) {
		t.Errorf("a host the server knows does not pass: %s", logs.String())
	}
	if passes(b) {
		t.Error("the other passes with it")
	}
	// The same frames with the port learning: what the test above would see if the lock did not stop it.
	cancel()
	<-done
	if passes(a) {
		t.Error("passes after the service stopped")
	}
	run("ip link set lan1 type bridge_slave learning on")
	f := data(b)
	copy(f, paeGroup[:])
	_ = near.send("host1", f)
	if !passes(b) {
		t.Error("control: a locked port that learns does not let the sender of an EAPOL frame in")
	}
}

// Hosts with an address the switch has itself. Its permanent entries are how the bridge knows what is for the switch: one that is
// replaced does not come back.
func TestOwnAddressesOnABridge(t *testing.T) {
	run := onABridge(t)
	if run == nil {
		return
	}
	bridgeMAC, vlanMAC, handMAC, router := mac{2, 0, 0, 0, 1, 1}, mac{2, 0, 0, 0, 1, 2}, mac{2, 0, 0, 0, 1, 3}, mac{0, 0, 0x5e, 0, 1, 7}
	run("ip link set switch address " + bridgeMAC.String())
	run("bridge vlan add dev switch vid 30 self")
	run("bridge vlan add dev lan1 vid 30")
	run("ip link add link switch name switch.30 address " + vlanMAC.String() + " type vlan id 30")
	run("ip link set switch.30 up")
	run("ip link add link switch.30 name vrrp7 address " + router.String() + " type macvlan mode private")
	run("bridge fdb add " + handMAC.String() + " dev lan2 master permanent vlan 1")
	ifc, err := net.InterfaceByName("lan1")
	if err != nil {
		t.Fatal(err)
	}
	portMAC := mac(ifc.HardwareAddr)
	near, err := listen("host1", eapolFilter(), 200, func([]byte) {})
	if err != nil {
		t.Fatal(err)
	}
	defer near.close()
	entries := func(kind string, m mac) (n int) {
		for line := range strings.Lines(run("bridge fdb show br switch")) {
			if strings.HasPrefix(line, m.String()) && strings.Contains(line, "vlan") && strings.Contains(line, kind) {
				n++
			}
		}
		return n
	}
	var logs bytes.Buffer
	kernel := bridge.Netlink{}
	s := &Service{MAC: ownMAC, Bridge: kernel, Wire: &Sockets{}, Changes: kernel.Changes, Log: log.New(&logs, "", 0)}
	s.Set(openwrt.Dot1X{Servers: []openwrt.Dot1XServer{accepts(t, nil, bridgeMAC, vlanMAC, handMAC, portMAC, router, a)}, VLANs: []int{1, 30},
		Ports: map[string]openwrt.Dot1XPort{"lan1": {Index: 1, Mode: openwrt.Dot1XMACBased, Native: 1, Tagged: []int{30}}}}, nil)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); s.Run(ctx) }()
	time.Sleep(500 * time.Millisecond)
	send := func(m mac) {
		f := append(append(append(bytes.Repeat([]byte{0xff}, 6), m[:]...), 0x12, 0x34), make([]byte, 60)...)
		for range 3 {
			if err := near.send("host1", f); err != nil {
				t.Fatal(err)
			}
			time.Sleep(100 * time.Millisecond)
		}
	}
	permanent := map[mac]int{bridgeMAC: 2, handMAC: 1, portMAC: 2}
	check := func(when string) {
		t.Helper()
		for m, n := range permanent {
			if got := entries("permanent", m); got != n || entries("static", m) != 0 {
				t.Errorf("%s: %s has %d permanent entries, not %d:\n%s", when, m, got, n, run("bridge fdb show br switch"))
			}
		}
	}
	check("before")
	for _, m := range []mac{bridgeMAC, vlanMAC, handMAC, portMAC, router, a} {
		send(m)
	}
	time.Sleep(time.Second)
	check("after frames from each")
	if entries("static", vlanMAC) != 0 {
		t.Error("the address of a VLAN device let in")
	}
	for _, m := range []mac{router, a} {
		if entries("static", m) != 2 {
			t.Errorf("control: %s is not in", m)
		}
	}
	// The bridge gets the address of a host that is in: the kernel puts its own entry in the place of the host's.
	run("ip link set switch address " + a.String())
	delete(permanent, bridgeMAC)
	permanent[a] = 2
	time.Sleep(time.Second)
	check("after the bridge's address changed")
	cancel()
	<-done
	check("after the stop")
	if t.Failed() {
		t.Log(logs.String())
	}
}

func received2() []syscall.SockFilter {
	return append(received(), syscall.SockFilter{Code: ret, K: allBytes})
}

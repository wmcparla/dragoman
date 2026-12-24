package dot1x

import (
	"bytes"
	"context"
	"log"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/bridge"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// The service on a real Linux bridge, in a network namespace of its own. Skipped where namespaces are not allowed, unless
// NETNS_TESTS=1.
func TestOnABridge(t *testing.T) {
	if os.Getenv("DOT1X_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^TestOnABridge$", "-test.v")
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
		return
	}
	ip := func(args string) {
		if out, err := exec.Command("ip", strings.Fields(args)...).CombinedOutput(); err != nil {
			t.Fatalf("no namespace: ip %s: %v %s", args, err, out)
		}
	}
	// The links' state is read from /sys, which shows the namespace it was mounted in.
	if err := syscall.Mount("none", "/", "", syscall.MS_REC|syscall.MS_PRIVATE, ""); err != nil {
		t.Fatalf("no namespace: %v", err)
	}
	if err := syscall.Mount("sysfs", "/sys", "sysfs", 0, ""); err != nil {
		t.Fatalf("no namespace: /sys: %v", err)
	}
	ip("link set lo up")
	ip("link add switch type bridge vlan_filtering 1")
	ip("link set switch up")
	for _, n := range []string{"1", "2"} {
		ip("link add lan" + n + " type veth peer name host" + n)
		ip("link set lan" + n + " master switch")
		ip("link set lan" + n + " up")
		ip("link set host" + n + " up")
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
	ip("link set lan1 type bridge_slave learning on")
	f := data(b)
	copy(f, paeGroup[:])
	_ = near.send("host1", f)
	if !passes(b) {
		t.Error("control: a locked port that learns does not let the sender of an EAPOL frame in")
	}
}

func received2() []syscall.SockFilter {
	return append(received(), syscall.SockFilter{Code: ret, K: allBytes})
}

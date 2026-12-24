package loopguard

import (
	"bytes"
	"context"
	"encoding/binary"
	"log"
	"net"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"
	"time"
)

// The guards on a real Linux bridge, in a network namespace of their own: the kernel decides which socket sees a frame, so
// only this shows that they work on a switch's ports. Skipped where namespaces are not allowed, unless NETNS_TESTS=1.
func TestOnABridge(t *testing.T) {
	if os.Getenv("LOOPGUARD_CHILD") == "" {
		for _, stp := range []string{"0", "1"} {
			t.Run("stp "+stp, func(t *testing.T) {
				t.Parallel()
				cmd := exec.Command(os.Args[0], "-test.run=^TestOnABridge$", "-test.v")
				cmd.Env = append(os.Environ(), "LOOPGUARD_CHILD="+stp)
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
			})
		}
		return
	}
	ip := func(args string) {
		if out, err := exec.Command("ip", strings.Fields(args)...).CombinedOutput(); err != nil {
			t.Fatalf("no namespace: ip %s: %v %s", args, err, out)
		}
	}
	ip("link add switch type bridge vlan_filtering 1 stp_state " + os.Getenv("LOOPGUARD_CHILD"))
	ip("link set switch up")
	for _, n := range []string{"1", "2", "3", "4"} {
		ip("link add lan" + n + " type veth peer name far" + n)
		ip("link set lan" + n + " master switch")
		ip("link set lan" + n + " up")
		ip("link set far" + n + " up")
	}
	var logs bytes.Buffer
	s := &Service{MAC: net.HardwareAddr{2, 0, 0, 0, 0, 1}, Links: Kernel{}, Log: log.New(&logs, "", 0)}
	ctx, cancel := context.WithCancel(t.Context())
	done := make(chan error, 1)
	go func() { done <- s.Run(ctx) }()
	defer func() {
		cancel()
		if err := <-done; err != nil {
			t.Error(err)
		}
	}()
	time.Sleep(100 * time.Millisecond)
	s.Watch([]string{"lan1", "lan3"}, []string{"lan2"}) // after Run, as the first config comes

	bpdu := append([]byte{1, 0x80, 0xc2, 0, 0, 0, 2, 0, 0, 0, 0, 9, 0, 38, 0x42, 0x42, 3}, make([]byte, 43)...)
	bpduSource := far(t, "far2")
	unguarded := far(t, "far4")
	go reflect(ctx, far(t, "far1")) // lan1 has a loop; lan3 has none
	deadline := time.Now().Add(Interval + 3*time.Second)
	for time.Now().Before(deadline) && len(s.Down()) < 2 {
		_, _ = syscall.Write(unguarded, bpdu)
		_, _ = syscall.Write(bpduSource, bpdu)
		time.Sleep(50 * time.Millisecond)
	}
	if d := s.Down(); len(d) != 2 || d["lan1"] != Loop || d["lan2"] != BPDU {
		t.Fatalf("shut: %v\n%s", d, logs.String())
	}
	for dev, want := range map[string]bool{"lan1": false, "lan2": false, "lan3": true, "lan4": true} {
		if admin, _, index := (Kernel{}).Up(dev); admin != want || index == 0 {
			t.Errorf("%s: up=%v index=%d", dev, admin, index)
		}
	}
}

// far is a raw socket on the other end of a port's cable.
func far(t *testing.T, dev string) int {
	ifc, err := net.InterfaceByName(dev)
	if err != nil {
		t.Fatal(err)
	}
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, 0)
	if err == nil {
		err = syscall.Bind(fd, &syscall.SockaddrLinklayer{Protocol: htons(ethPAll), Ifindex: ifc.Index})
	}
	if err == nil {
		err = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Usec: 200000})
	}
	if err != nil {
		t.Fatal(err)
	}
	return fd
}

// reflect sends every probe that arrives straight back, as a looped cable does.
func reflect(ctx context.Context, fd int) {
	buf := make([]byte, 1600)
	for ctx.Err() == nil {
		n, from, err := syscall.Recvfrom(fd, buf, 0)
		if err != nil || n < 14 {
			continue
		}
		if ll := from.(*syscall.SockaddrLinklayer); ll.Pkttype != syscall.PACKET_OUTGOING && binary.BigEndian.Uint16(buf[12:]) == EtherType {
			_, _ = syscall.Write(fd, buf[:n])
		}
	}
}

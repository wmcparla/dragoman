package bridge

import (
	"net"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"
	"time"
)

// A locked port on a real Linux bridge, in a network namespace of its own. Skipped where namespaces are not allowed, unless
// NETNS_TESTS=1.
func TestALockedPortDoesNotLearn(t *testing.T) {
	if os.Getenv("BRIDGE_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^TestALockedPortDoesNotLearn$", "-test.v")
		cmd.Env = append(os.Environ(), "BRIDGE_CHILD=1")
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
	run := func(args string) string {
		f := strings.Fields(args)
		out, err := exec.Command(f[0], f[1:]...).CombinedOutput()
		if err != nil {
			t.Fatalf("no namespace: %s: %v %s", args, err, out)
		}
		return string(out)
	}
	for _, c := range []string{"ip link add switch type bridge vlan_filtering 1", "ip link set switch up",
		"ip link add lan1 type veth peer name host", "ip link set lan1 master switch", "ip link set lan1 up", "ip link set host up"} {
		run(c)
	}
	host, err := net.InterfaceByName("host")
	if err != nil {
		t.Fatal(err)
	}
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW, 0)
	if err != nil {
		t.Fatal(err)
	}
	const sender = "02:00:00:00:00:99"
	// LLDP: the frame goes to a reserved address, which the bridge does not check against the lock.
	learned := func() bool {
		from, _ := net.ParseMAC(sender)
		f := append(append([]byte{0x01, 0x80, 0xc2, 0, 0, 0x0e}, from...), 0x88, 0xcc)
		if err := syscall.Sendto(fd, append(f, make([]byte, 60)...), 0, &syscall.SockaddrLinklayer{Ifindex: host.Index}); err != nil {
			t.Fatal(err)
		}
		time.Sleep(50 * time.Millisecond)
		return strings.Contains(run("bridge fdb show br switch"), sender)
	}
	k := Netlink{}
	if err := k.SetLocked("lan1", true); err != nil {
		t.Fatal(err)
	}
	if learned() {
		t.Error("a frame to a reserved address opens a locked port to its sender")
	}
	if locked, err := k.Locked(); err != nil || !locked["lan1"] {
		t.Errorf("%v %v", locked, err)
	}
	run("bridge link set dev lan1 learning on")
	if !learned() {
		t.Error("control: it is not learned with learning on either")
	}
	if err := k.SetLocked("lan1", true); err != nil || strings.Contains(run("bridge fdb show br switch"), sender) {
		t.Errorf("locking keeps what was learned: %v", err)
	}
	if err := k.SetLocked("lan1", false); err != nil || !learned() {
		t.Errorf("an unlocked port does not learn: %v", err)
	}
}

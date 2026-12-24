package bridge

import (
	"net/netip"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"
)

// The host routes as a real kernel takes them, in a network namespace of its own.
func TestHostRoutesInAKernel(t *testing.T) {
	if os.Getenv("ROUTE_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^TestHostRoutesInAKernel$", "-test.v")
		cmd.Env = append(os.Environ(), "ROUTE_CHILD=1")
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
	ip := func(args string) string {
		out, err := exec.Command("ip", strings.Fields(args)...).CombinedOutput()
		if err != nil {
			t.Fatalf("no namespace: ip %s: %v %s", args, err, out)
		}
		return string(out)
	}
	for _, args := range []string{"link add dum1 type dummy", "addr add 198.18.1.1/24 dev dum1", "link set dum1 up",
		"link add dum2 type dummy", "addr add 198.18.2.1/24 dev dum2", "link set dum2 up",
		"route add 198.18.1.9/32 via 198.18.1.8 dev dum1"} { // somebody else's
		ip(args)
	}
	k := Netlink{}
	host := func(dev, addr string) HostRoute { return HostRoute{dev, netip.MustParseAddr(addr)} }
	a, b := host("dum1", "198.18.1.5"), host("dum2", "198.18.2.5")
	for _, r := range []HostRoute{a, a, b} { // twice is no error
		if err := k.SetHostRoute(r, true); err != nil {
			t.Fatal(err)
		}
	}
	got, err := k.HostRoutes()
	if _, ok := got[a]; err != nil || len(got) != 2 || !ok || got[b] {
		t.Fatalf("%v %v", got, err)
	}
	if text := ip("route show 198.18.1.5"); !strings.Contains(text, "via 198.18.1.5 dev dum1") {
		t.Errorf("the kernel has %q", text)
	}
	for range 2 {
		if err := k.SetHostRoute(a, false); err != nil {
			t.Fatal(err)
		}
	}
	if err := k.SetHostRoute(host("gone0", "198.18.3.5"), false); err != nil {
		t.Errorf("a device that is gone: %v", err)
	}
	if got, _ := k.HostRoutes(); len(got) != 1 {
		t.Errorf("left %v", got)
	}
	if text := ip("route show 198.18.1.9"); !strings.Contains(text, "via 198.18.1.8") {
		t.Error("somebody else's route is gone")
	}
}

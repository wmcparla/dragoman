package agent

import (
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/bridge"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// kernelHost is a fakeHost whose port security is the kernel's.
type kernelHost struct {
	*fakeHost
	k bridge.Netlink
}

func (h kernelHost) SetLocked(dev string, on bool) error          { return h.k.SetLocked(dev, on) }
func (h kernelHost) Locked() (map[string]bool, error)             { return h.k.Locked() }
func (h kernelHost) AddStatic(dev, mac string, vlan int) error    { return h.k.AddStatic(dev, mac, vlan) }
func (h kernelHost) DelStatic(dev, mac string, vlan int) error    { return h.k.DelStatic(dev, mac, vlan) }
func (h kernelHost) Where(dev, mac string, v int) (string, error) { return h.k.Where(dev, mac, v) }
func (h kernelHost) Unpin(dev, mac string, vlan int) error        { return h.k.Unpin(dev, mac, vlan) }

// A listed host goes from its port to an open one and back, on a real bridge in a network namespace: lan5 and lan6 are cables to host5 and host6.
func TestAListedHostComesBackOnABridge(t *testing.T) {
	if os.Getenv("SECURITY_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^"+t.Name()+"$", "-test.v")
		cmd.Env = append(os.Environ(), "SECURITY_CHILD=1")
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
	run("ip link add switch type bridge vlan_filtering 1 ageing_time 30000")
	run("ip link set switch up")
	for _, n := range []string{"5", "6"} {
		run("ip link add lan" + n + " type veth peer name host" + n)
		run("ip link set lan" + n + " master switch")
		run("ip link set lan" + n + " up")
		run("ip link set host" + n + " up")
	}
	time.Sleep(200 * time.Millisecond)

	r := newRig(t, true, true)
	r.a.host = kernelHost{fakeHost: r.host}
	r.a.tel.NeighDump = nil
	for _, dev := range []string{"lan5", "lan6"} { // /sys shows the namespace outside
		ifc, err := net.InterfaceByName(dev)
		if err != nil {
			t.Fatal(err)
		}
		for name, text := range map[string]string{"switch/brif/" + dev + "/port_no": "0x1", dev + "/ifindex": strconv.Itoa(ifc.Index)} {
			p := filepath.Join(r.a.tel.Root, "sys/class/net", name)
			if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(p, []byte(text+"\n"), 0o644); err != nil {
				t.Fatal(err)
			}
		}
	}
	const mac = "02:00:00:00:00:aa"
	r.a.secured = map[string]openwrt.Allowed{"lan5": {MACs: []string{mac}, VLANs: []int{1}}}

	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer syscall.Close(fd)
	// The host speaks on a cable; works is whether the bridge then has it there, which for lan5 means that it let the frame in.
	speak := func(cable string) {
		t.Helper()
		ifc, err := net.InterfaceByName(cable)
		if err != nil {
			t.Fatal(err)
		}
		hw, _ := net.ParseMAC(mac)
		frame := append(append([]byte{0xff, 0xff, 0xff, 0xff, 0xff, 0xff}, hw...), 0x88, 0xb5)
		if err := syscall.Sendto(fd, append(frame, make([]byte, 50)...), 0, &syscall.SockaddrLinklayer{Ifindex: ifc.Index}); err != nil {
			t.Fatal(err)
		}
		time.Sleep(100 * time.Millisecond)
	}
	// What comes out of the other port is what the bridge let in on lan5. Only the test's own frames count: the kernel sends some too.
	out, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_NONBLOCK, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer syscall.Close(out)
	host6, err := net.InterfaceByName("host6")
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.Bind(out, &syscall.SockaddrLinklayer{Protocol: 0xb588, Ifindex: host6.Index}); err != nil { // 0x88b5 in network order
		t.Fatal(err)
	}
	frames := func() (n int) {
		for buf := make([]byte, 2048); ; {
			_, from, err := syscall.Recvfrom(out, buf, 0)
			if err == syscall.EAGAIN {
				return n
			}
			if err != nil && err != syscall.ENETDOWN { // its link was taken down
				t.Fatal(err)
			}
			if ll, ok := from.(*syscall.SockaddrLinklayer); ok && ll.Pkttype != syscall.PACKET_OUTGOING {
				n++
			}
		}
	}
	letIn := func() bool {
		t.Helper()
		frames()
		speak("host5")
		return frames() > 0
	}
	entry := func() string {
		for _, l := range strings.Split(run("bridge fdb show br switch"), "\n") {
			if strings.HasPrefix(l, mac) && strings.Contains(l, "vlan 1 ") {
				return l
			}
		}
		return ""
	}
	later := func(d time.Duration) { r.now = r.now.Add(d); r.a.syncSecurity() }

	later(0)
	if !letIn() {
		t.Fatalf("not let in to begin with: %q", entry())
	}
	speak("host6")
	if e := entry(); !strings.Contains(e, "dev lan6") || !strings.Contains(e, "static") {
		t.Fatalf("control: the bridge does not move the entry: %q", e)
	}
	if letIn() {
		t.Fatal("control: not locked out after the visit")
	}

	// While the host is on the open port, its entry stays there, and is one that ages.
	later(awayEvery)
	if e := entry(); !strings.Contains(e, "dev lan6") || strings.Contains(e, "static") {
		t.Fatalf("on the open port: %q", e)
	}
	later(awayEvery)
	later(2 * fdbEvery)
	if e := entry(); !strings.Contains(e, "dev lan6") {
		t.Fatalf("taken from the port it is on: %q", e)
	}

	// Unplugged there, it comes back at once.
	run("ip link set host6 down")
	time.Sleep(200 * time.Millisecond)
	if e := entry(); e != "" {
		t.Fatalf("control: the entry outlived the link: %q", e)
	}
	later(2 * fdbEvery)
	if e := entry(); !strings.Contains(e, "dev lan5") || !strings.Contains(e, "static") {
		t.Fatalf("not back on its port: %q", e)
	}
	run("ip link set host6 up")
	time.Sleep(200 * time.Millisecond)
	if !letIn() {
		t.Fatalf("back, and not let in: %q", entry())
	}

	// Behind a small switch the link stays up: it comes back when the entry has aged out.
	run("ip link set switch type bridge ageing_time 100")
	speak("host6")
	later(awayEvery)
	time.Sleep(3 * time.Second)
	later(2 * fdbEvery)
	if !letIn() {
		t.Fatalf("aged out, and not let in: %q\n%s", entry(), r.logs)
	}
	t.Logf("%s", r.logs)
}

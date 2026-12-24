package openwrt

import (
	"fmt"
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

func dhcpGuarded(t *testing.T, snoop string, extra ...string) Cfg {
	cfg := udm(t, append([]string{"switch.dhcp_snoop.status=" + snoop,
		"switch.dhcp_guard.1.server=192.0.2.1", "switch.dhcp_guard.1.vlan=30", "switch.dhcp_guard.1.status=enabled",
		"switch.dhcp_guard.2.server=192.0.2.2", "switch.dhcp_guard.2.vlan=30", "switch.dhcp_guard.2.status=enabled",
		"switch.dhcp_guard.3.server=192.0.2.9", "switch.dhcp_guard.3.vlan=20", "switch.dhcp_guard.3.status=disabled"}, extra...)...)
	cfg.DHCPGuarding = true
	return cfg
}

func TestDHCPGuarding(t *testing.T) {
	var notes []string
	cfg := dhcpGuarded(t, "enabled")
	table := DHCPGuardRules(cfg, first, []string{"lan24"}, &notes)
	if !strings.Contains(table, "saddr { 192.0.2.1, 192.0.2.2 } accept") || strings.Contains(table, "192.0.2.9") ||
		strings.Contains(table, `"lan24"`) || len(notes) != 0 {
		t.Errorf("notes %q\n%s", notes, table)
	}
	trap, drop := 0, 0
	for _, r := range GuardRules(cfg, first, []string{"lan24"}, nil, &notes) {
		if s := strings.Join(r.Args, " "); strings.Contains(s, "src_port 67 action trap") {
			trap++
			if !strings.Contains(table, `device "`+r.Dev+`"`) {
				t.Errorf("%s hands over frames nobody looks at", r.Dev)
			}
		} else if strings.Contains(s, "src_port 67 action drop") {
			drop++
		}
	}
	if trap != strings.Count(table, "chain ") || trap+drop != first.NumPorts()-1 {
		t.Errorf("%d trap, %d drop, %d chains", trap, drop, strings.Count(table, "chain "))
	}
	// A guard whose server cannot be read allows none; it does not vanish.
	bad := udm(t, "switch.dhcp_guard.1.server=x", "switch.dhcp_guard.1.vlan=30", "switch.dhcp_guard.1.status=enabled")
	bad.DHCPGuarding = true
	if table = DHCPGuardRules(bad, first, nil, &notes); !strings.Contains(table, "udp sport 67 counter drop") || strings.Contains(table, "saddr") || len(notes) != 1 {
		t.Errorf("notes %q\n%s", notes, table)
	}
	if off := DHCPGuardRules(udm(t), first, nil, &notes); off != "" {
		t.Error("a table without a guard")
	}
}

// The table as a kernel reads it, with frames through a port that has VLAN 30 native and 40 tagged, or the other way round.
func TestDHCPGuardInAKernel(t *testing.T) {
	if os.Getenv("GUARD_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^TestDHCPGuardInAKernel$", "-test.v")
		cmd.Env = append(os.Environ(), "GUARD_CHILD=1")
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
	if _, err := exec.LookPath("nft"); err != nil {
		t.Skip("no nft here")
	}
	ifc, err := net.InterfaceByName("far1")
	if err != nil {
		t.Fatal(err)
	}
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		t.Fatal(err)
	}
	one := Layout{Ports: []PortInfo{{Netdev: "lan1", Kind: Copper, Speed: 1000}}}
	const good, rogue = "192.0.2.1", "192.0.2.66"
	for _, c := range []struct {
		native int
		snoop  string
		pass   string // of: untagged good, untagged rogue, tagged good, tagged rogue
	}{
		{30, "disabled", "1011"}, {40, "disabled", "1110"},
		{30, "enabled", "1000"}, {40, "enabled", "0010"},
	} {
		tagged := 70 - c.native
		cfg := ParseCfg(strings.Join([]string{"switch.stp.status=enabled", "switch.dhcp_snoop.status=" + c.snoop,
			"switch.vlan.1.id=30", "switch.vlan.1.mode=tagged", "switch.vlan.1.status=enabled",
			"switch.vlan.2.id=40", "switch.vlan.2.mode=tagged", "switch.vlan.2.status=enabled",
			fmt.Sprintf("switch.port.1.pvid=%d", c.native),
			"switch.dhcp_guard.1.server=" + good, "switch.dhcp_guard.1.vlan=30", "switch.dhcp_guard.1.status=enabled"}, "\n"))
		cfg.DHCPGuarding = true
		table := DHCPGuardRules(cfg, one, nil, new([]string))
		got := ""
		for _, f := range []struct {
			vlan int
			ip   string
		}{{0, good}, {0, rogue}, {tagged, good}, {tagged, rogue}} {
			script := "table netdev " + GuardTable + "\ndelete table netdev " + GuardTable + "\n" + table
			cmd := exec.Command("nft", "-f", "-")
			cmd.Stdin = strings.NewReader(script)
			if out, err := cmd.CombinedOutput(); err != nil {
				t.Fatalf("%v %s\n%s", err, out, table)
			}
			b := frame(packet{"udp", netip.MustParseAddr(f.ip), netip.MustParseAddr("192.0.2.200"), 67, 68})
			if f.vlan != 0 {
				b = slices.Concat(b[:12], []byte{0x81, 0, byte(f.vlan >> 8), byte(f.vlan)}, b[12:])
			}
			for range 5 {
				if err := syscall.Sendto(fd, b, 0, &syscall.SockaddrLinklayer{Ifindex: ifc.Index, Halen: 6}); err != nil {
					t.Fatal(err)
				}
			}
			out, _ := exec.Command("nft", "list", "table", "netdev", GuardTable).CombinedOutput()
			dropped := 0
			for _, m := range regexp.MustCompile(`packets (\d+)`).FindAllStringSubmatch(string(out), -1) {
				n, _ := strconv.Atoi(m[1])
				dropped += n
			}
			switch dropped {
			case 0:
				got += "1"
			case 5:
				got += "0"
			default:
				t.Fatalf("%d of 5 dropped\n%s", dropped, out)
			}
		}
		if got != c.pass {
			t.Errorf("native %d, snooping %s: %s, want %s\n%s", c.native, c.snoop, got, c.pass, table)
		}
	}
}

func TestFastLeaveAndRouterPorts(t *testing.T) {
	lines := []string{"switch.vlan.1.igmp_fastleave=true", "switch.vlan.1.igmp_mroute_port.1=9"}
	cfg := full(t, lines...)
	if batch, _ := render(t, cfg); strings.Contains(batch, "multicast_fast_leave") {
		t.Error("set without the feature")
	}
	cfg.IGMPAdvanced = true
	batch, notes := render(t, cfg)
	hasAll(t, section(batch, "lan9"), "set network.unifi_lan9.multicast_fast_leave='1'", "set network.unifi_lan9.multicast_router='2'")
	hasAll(t, section(batch, "lan10"), "set network.unifi_lan10.multicast_router='1'")
	if slices.ContainsFunc(notes, func(n string) bool { return strings.Contains(n, "fast leave") }) {
		t.Errorf("notes %q", notes)
	}
}

func TestFastLeaveOnSomeNetworksOnly(t *testing.T) {
	cfg := ParseCfg(strings.Join([]string{"switch.multicast.flood_known_protocols=true",
		"switch.vlan.1.id=30", "switch.vlan.1.mode=tagged", "switch.vlan.1.igmp_snooping=true", "switch.vlan.1.igmp_fastleave=true",
		"switch.vlan.2.id=40", "switch.vlan.2.mode=tagged", "switch.vlan.2.igmp_snooping=true", "switch.vlan.2.igmp_fastleave=false",
		"switch.port.1.pvid=30", "switch.vlan.2.port.1.mode=exclude"}, "\n"))
	cfg.IGMPAdvanced = true
	batch, notes := render(t, cfg)
	hasAll(t, section(batch, "lan1"), "set network.unifi_lan1.multicast_fast_leave='1'") // it carries the one network only
	hasAll(t, section(batch, "lan2"), "set network.unifi_lan2.multicast_fast_leave='0'")
	if !slices.Contains(notes, "port 2: IGMP fast leave is on for some of its networks only, and the bridge has it per port; not set") {
		t.Errorf("notes %q", notes)
	}
}

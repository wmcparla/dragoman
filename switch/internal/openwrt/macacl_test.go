package openwrt

import (
	"encoding/binary"
	"fmt"
	"math/rand"
	"net"
	"os"
	"os/exec"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
)

// macCfg is a config with networks 1, 20 and 30 and rules "action vlan src/mask dst/mask".
func macCfg(t *testing.T, rules ...string) Cfg {
	t.Helper()
	lines := []string{"switch.vlan.1.id=1", "switch.vlan.2.id=20", "switch.vlan.3.id=30"}
	for v, modes := range []string{"untagged exclude untagged exclude", "tagged untagged exclude tagged", "tagged exclude exclude tagged"} {
		for p, mode := range strings.Fields(modes) { // port 1 trunk with 1 native, 2 access in 20, 3 access in 1, 4 tagged only
			lines = append(lines, fmt.Sprintf("switch.vlan.%d.port.%d.mode=%s", v+1, p+1, mode))
		}
	}
	for i, r := range rules {
		f := strings.Fields(r)
		k := fmt.Sprintf("switch.acl.mac.%d.", i+1)
		lines = append(lines, k+"name=r"+strconv.Itoa(i+1), k+"action="+f[0], k+"vlan="+f[1])
		for j, side := range []string{"src", "dst"} {
			mac, mask, _ := strings.Cut(f[2+j], "/")
			lines = append(lines, k+side+".mac="+mac, k+side+".mask="+mask)
		}
	}
	return ParseCfg(strings.Join(lines, "\n"))
}

var four = made(4, 1000, 0, 0, 0)

func num(t *testing.T, s string) uint64 {
	hw, err := net.ParseMAC(s)
	if err != nil {
		t.Fatal(err)
	}
	return binary.BigEndian.Uint64(append([]byte{0, 0}, hw...))
}

// macPasses is what the list means, read from the keys: the first rule that matches decides, and none is a pass.
func macPasses(t *testing.T, rules []ACLRule, vlan int, src, dst uint64) bool {
	for _, r := range rules {
		ok := r.Keys["vlan"] == strconv.Itoa(vlan)
		for side, mac := range map[string]uint64{"src": src, "dst": dst} {
			if r.Keys[side+".mac"] != "any" {
				ok = ok && (mac^num(t, r.Keys[side+".mac"]))&num(t, r.Keys[side+".mask"]) == 0
			}
		}
		if ok {
			return r.Keys["action"] == "permit"
		}
	}
	return true
}

const anyMAC = "any/00:00:00:00:00:00"

func randomList(rnd *rand.Rand) []string {
	masks := []string{"ff:ff:ff:ff:ff:ff", "ff:ff:ff:ff:ff:fc", "ff:ff:ff:ff:ff:f0", "00:00:00:00:00:03", "ff:ff:ff:00:00:00"}
	side := func() string {
		if rnd.Intn(4) == 0 {
			return anyMAC
		}
		return fmt.Sprintf("02:00:5e:00:00:%02x/%s", rnd.Intn(24), masks[rnd.Intn(len(masks))])
	}
	var list []string
	for range 1 + rnd.Intn(6) {
		list = append(list, fmt.Sprintf("%s %d %s %s", []string{"permit", "deny"}[rnd.Intn(2)], []int{1, 20}[rnd.Intn(2)], side(), side()))
	}
	return list
}

func TestMACACLMeansTheSameAsTheList(t *testing.T) {
	rnd := rand.New(rand.NewSource(1))
	blocked := 0
	for range 300 {
		list := randomList(rnd)
		cfg := macCfg(t, list...)
		boxes, err := blockedMACs(cfg.MACACL)
		if err != nil {
			t.Fatal(err)
		}
		for range 60 {
			vlan, src, dst := []int{1, 20, 30}[rnd.Intn(3)], 0x02005e000000+uint64(rnd.Intn(24)), 0x02005e000000+uint64(rnd.Intn(24))
			got := !slices.ContainsFunc(boxes, func(b macBox) bool {
				return b.contains(macBox{vlan, macMatch{src, allMAC}, macMatch{dst, allMAC}})
			})
			if want := macPasses(t, cfg.MACACL, vlan, src, dst); got != want {
				t.Fatalf("%q: vlan %d %x to %x passes %v, want %v", list, vlan, src, dst, got, want)
			} else if !want {
				blocked++
			}
		}
	}
	if blocked < 1000 {
		t.Errorf("only %d frames blocked", blocked)
	}
}

func TestMACACLRules(t *testing.T) {
	var notes []string
	rules := MACACLRules(macCfg(t, "deny 1 02:00:5e:00:00:01/ff:ff:ff:ff:ff:ff "+anyMAC), four, &notes)
	const mac = " src_mac 02:00:5e:00:00:01 action drop"
	eq(t, on(rules, "lan1"), []string{"ingress pref 48006 flower skip_sw num_of_vlans 0" + mac,
		"ingress protocol 802.1Q pref 48007 flower skip_sw vlan_id 0" + mac, "ingress protocol 802.1Q pref 48007 flower skip_sw vlan_id 1" + mac})
	eq(t, on(rules, "lan2"), []string(nil))
	eq(t, on(rules, "lan3"), []string{"ingress pref 48006 flower skip_sw" + mac})
	eq(t, on(rules, "lan4"), []string(nil))

	rules = MACACLRules(macCfg(t, "deny 20 02:00:5e:00:00:00/ff:ff:ff:00:00:00 02:00:5e:00:00:07/ff:ff:ff:ff:ff:ff"), four, &notes)
	const both = " src_mac 02:00:5e:00:00:00/ff:ff:ff:00:00:00 dst_mac 02:00:5e:00:00:07 action drop"
	eq(t, on(rules, "lan1"), []string{"ingress protocol 802.1Q pref 48007 flower skip_sw vlan_id 20" + both})
	eq(t, on(rules, "lan2"), []string{"ingress pref 48006 flower skip_sw" + both})
	eq(t, len(notes), 0)
	for _, r := range rules {
		if !OwnPref(r.Pref()) {
			t.Errorf("%+v is not the agent's own", r)
		}
	}
}

func TestMACACLNotPossible(t *testing.T) {
	const good = "deny 20 02:00:5e:00:00:01/ff:ff:ff:ff:ff:ff " + anyMAC
	for _, bad := range []string{"deny 5000 " + anyMAC + " " + anyMAC, "deny x " + anyMAC + " " + anyMAC, "maybe 1 " + anyMAC + " " + anyMAC,
		"deny 1 02:00/ff:ff:ff:ff:ff:ff " + anyMAC, "deny 1 02:00:5e:00:00:01/ff " + anyMAC} {
		var notes []string
		if got := MACACLRules(macCfg(t, good, bad), four, &notes); got != nil || len(notes) != 1 || !strings.HasPrefix(notes[0], "NO MAC ACL RULE IS APPLIED") {
			t.Errorf("%s: %v, notes %q", bad, got, notes)
		}
	}
	cfg := macCfg(t, good)
	cfg.dot1x = dot1xCfg{Status: "enabled", DynVLAN: "enabled"}
	cfg.Ports[2].Keys["dot1x.mode"] = Dot1XAuto
	var notes []string
	if got := MACACLRules(cfg, four, &notes); got != nil || len(notes) != 1 {
		t.Errorf("a port whose VLAN 802.1X sets: %v, notes %q", got, notes)
	}
}

func TestMACACLBesideStormControlAndMirror(t *testing.T) {
	cfg := macCfg(t, "deny 1 02:00:5e:00:00:01/ff:ff:ff:ff:ff:ff "+anyMAC, "deny 1 "+anyMAC+" ff:ff:ff:ff:ff:ff/ff:ff:ff:ff:ff:ff",
		"deny 1 "+anyMAC+" 01:00:5e:00:00:05/ff:ff:ff:ff:ff:ff")
	cfg.Ports[3].Keys["stormctrl.status"], cfg.Ports[3].Keys["stormctrl.bcast"] = "enabled", "100"
	var notes []string
	eq(t, on(MACACLRules(cfg, four, &notes), "lan3"), []string{
		"ingress pref 48006 flower skip_sw src_mac 02:00:5e:00:00:01 dst_mac " + notGroup + " action drop",
		"ingress pref 48006 flower skip_sw dst_mac 01:00:5e:00:00:05 action drop"})
	eq(t, len(notes), 1)
	cfg.Ports[3].Keys = map[string]string{"opmode": "mirror", "mirror_port": "1"}
	eq(t, on(MACACLRules(cfg, four, &notes), "lan3"), []string(nil))
}

func TestMACACLOnAnAggregation(t *testing.T) {
	cfg := macCfg(t, "deny 20 02:00:5e:00:00:01/ff:ff:ff:ff:ff:ff "+anyMAC)
	cfg.LAG = true
	for _, idx := range []int{2, 3} { // port 3's own network is 1, the master's is 20
		cfg.Ports[idx].Keys["opmode"], cfg.Ports[idx].Keys["lag"] = "aggregate", "1"
	}
	var notes []string
	rules := MACACLRules(cfg, four, &notes)
	eq(t, on(rules, "lan3"), on(rules, "lan2"))
	eq(t, len(on(rules, "lan3")), 1)
}

func TestMACACLRoomInTheChip(t *testing.T) {
	cfg := macCfg(t, "permit 1 02:00:5e:00:00:01/ff:ff:ff:ff:ff:ff "+anyMAC, "deny 1 "+anyMAC+" "+anyMAC) // 48 on lan3, 144 on lan1
	var notes []string
	mac := MACACLRules(cfg, four, &notes)
	eq(t, len(mac), 192)
	fill := func(n int) []TCRule {
		return slices.Repeat([]TCRule{{Dev: "lan4", Hook: "ingress", Args: []string{"protocol", "ip", "pref", strconv.Itoa(prefACL), "flower"}}}, n)
	}
	eq(t, len(FitChip(slices.Concat(mac, fill(320)), &notes)), 512)
	eq(t, len(notes), 0)
	eq(t, len(FitChip(slices.Concat(mac, fill(321)), &notes)), 321)
	if len(notes) != 1 || !strings.HasPrefix(notes[0], "NO MAC ACL RULE IS APPLIED") {
		t.Errorf("%q", notes)
	}
}

func TestMACACLFromAController(t *testing.T) {
	b, err := os.ReadFile("../../../tests/fixtures/system_cfg_l3_relay_acl_qos.txt")
	if err != nil {
		t.Fatal(err)
	}
	cfg := ParseCfg(string(b))
	boxes, err := blockedMACs(cfg.MACACL)
	if err != nil || len(cfg.MACACL) != 3 || len(cfg.ACL) != 11 {
		t.Fatalf("%d MAC and %d IPv4 rules, %v", len(cfg.MACACL), len(cfg.ACL), err)
	}
	eq(t, boxes, []macBox{{30, macMatch{0x020000001300, 0xffffffffff00}, macMatch{}}})
	var notes []string
	if cfg.Limit(Features{ACL: true}, &notes); !slices.Contains(notes, "NO MAC ACL RULE IS APPLIED: not available on this switch") {
		t.Errorf("%q", notes)
	}
}

// The filters in a kernel's own flower, as TestACLInAKernel: tagged, untagged and priority-tagged frames, on a trunk and on an
// access port. That the frames of VLANs a port does not have never get in is the bridge's part, so they are not sent.
func TestMACACLInAKernel(t *testing.T) {
	if os.Getenv("ACL_CHILD") == "" {
		cmd := exec.Command(os.Args[0], "-test.run=^TestMACACLInAKernel$", "-test.v")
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
	run := func(name string, args ...string) string {
		out, err := exec.Command(name, args...).CombinedOutput()
		if err != nil {
			t.Fatalf("no namespace, or refused: %s %s: %v %s", name, strings.Join(args, " "), err, out)
		}
		return string(out)
	}
	fd, err := syscall.Socket(syscall.AF_PACKET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		t.Fatal(err)
	}
	rnd := rand.New(rand.NewSource(3))
	far := map[string]int{}
	for _, dev := range []string{"lan1", "lan2", "lan3"} {
		run("ip", "link", "add", dev, "type", "veth", "peer", "name", "far"+dev)
		run("ip", "link", "set", dev, "up")
		run("ip", "link", "set", "far"+dev, "up")
		ifc, err := net.InterfaceByName("far" + dev)
		if err != nil {
			t.Fatal(err)
		}
		far[dev] = ifc.Index
	}
	total := 0
	for range 6 {
		list := randomList(rnd)
		cfg := macCfg(t, append(list, "deny 1 02:00:5e:00:00:07/ff:ff:ff:ff:ff:ff "+anyMAC, "deny 20 02:00:5e:00:00:08/ff:ff:ff:ff:ff:ff "+anyMAC)...)
		var notes []string
		rules := MACACLRules(cfg, four, &notes)
		for dev, tags := range map[string][]int{"lan1": {-1, 0, 1, 20, 30}, "lan2": {-1, 0, 20}, "lan3": {-1, 0, 1}} { // -1: no tag
			run("tc", "qdisc", "add", "dev", dev, "clsact")
			for _, r := range rules {
				if r.Dev == dev {
					args := slices.DeleteFunc(slices.Clone(r.Args), func(s string) bool { return s == "skip_sw" })
					run("tc", append([]string{"filter", "add", "dev", dev, r.Hook}, args...)...)
				}
			}
			want := 0
			for range 150 {
				tag, src, dst := tags[rnd.Intn(len(tags))], uint64(rnd.Intn(24)), uint64(rnd.Intn(24))
				vlan := tag
				if tag <= 0 {
					vlan = map[string]int{"lan1": 1, "lan2": 20, "lan3": 1}[dev]
				}
				if !macPasses(t, cfg.MACACL, vlan, 0x02005e000000+src, 0x02005e000000+dst) {
					want++
				}
				b := []byte{2, 0, 0x5e, 0, 0, byte(dst), 2, 0, 0x5e, 0, 0, byte(src)}
				if tag >= 0 {
					b = append(b, 0x81, 0, byte(tag>>8), byte(tag))
				}
				b = append(append(b, 0x88, 0xb5), make([]byte, 46)...)
				if err := syscall.Sendto(fd, b, 0, &syscall.SockaddrLinklayer{Ifindex: far[dev], Halen: 6}); err != nil {
					t.Fatal(err)
				}
			}
			m := regexp.MustCompile(`dropped (\d+)`).FindStringSubmatch(run("tc", "-s", "qdisc", "show", "dev", dev, "clsact"))
			if m == nil {
				t.Fatal("no drop counter")
			}
			if got, _ := strconv.Atoi(m[1]); got != want {
				t.Errorf("%q on %s: dropped %d of 150, want %d", list, dev, got, want)
			}
			total += want
			run("tc", "qdisc", "del", "dev", dev, "clsact")
		}
	}
	if total < 200 {
		t.Errorf("only %d frames to drop in all", total)
	}
}

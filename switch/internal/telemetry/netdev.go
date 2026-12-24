package telemetry

import (
	"encoding/binary"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"syscall"
	"unsafe"
)

// ethtoolCall runs one SIOCETHTOOL command on a netdev; cmd is the command's struct, filled in by the kernel.
func ethtoolCall(netdev string, cmd []byte) error {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	var ifr struct { // struct ifreq: the name, then a pointer to the command
		name [16]byte
		data unsafe.Pointer
		_    [24]byte
	}
	copy(ifr.name[:15], netdev)
	ifr.data = unsafe.Pointer(&cmd[0])
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), siocEthtool, uintptr(unsafe.Pointer(&ifr)))
	runtime.KeepAlive(cmd)
	if errno != 0 {
		return errno
	}
	return nil
}

const (
	ethtoolGLinkSettings = 0x4c
	linkSettingsLen      = 48 // struct ethtool_link_settings without the masks
)

// LinkModes is what a port supports, from ETHTOOL_GLINKSETTINGS.
type LinkModes struct {
	Copper int  // the fastest twisted-pair mode, Mbit/s; 0: none
	Fibre  int  // the fastest other mode, Mbit/s; 0: none
	TP     bool // the port says it is twisted pair (Copper alone does not: a cage's MAC lists 1000baseT too)
	FIBRE  bool // the port says it is fibre; with TP a combo port
}

// Link mode bits (linux/ethtool.h, ETHTOOL_LINK_MODE_*) and their speeds.
var (
	copperModes = map[int]int{0: 10, 1: 10, 2: 100, 3: 100, 4: 1000, 5: 1000, 12: 10000, 47: 2500, 48: 5000}
	fibreModes  = map[int]int{15: 2500, 17: 1000, 18: 10000, 19: 10000, 41: 1000, 42: 10000, 43: 10000, 44: 10000,
		45: 10000, 46: 10000}
)

const (
	modeTP    = 7
	modeFIBRE = 10
)

// ParseLinkModes reads the supported mask: 32-bit words, lowest bits first.
func ParseLinkModes(supported []uint32) LinkModes {
	has := func(bit int) bool { return bit/32 < len(supported) && supported[bit/32]&(1<<(bit%32)) != 0 }
	m := LinkModes{TP: has(modeTP), FIBRE: has(modeFIBRE)}
	for bit, speed := range copperModes {
		if has(bit) {
			m.Copper = max(m.Copper, speed)
		}
	}
	for bit, speed := range fibreModes {
		if has(bit) {
			m.Fibre = max(m.Fibre, speed)
		}
	}
	return m
}

// SupportedModes is a netdev's supported link modes. The call only reads.
func (r Reader) SupportedModes(netdev string) (LinkModes, error) {
	read := r.LinkSettings
	if read == nil {
		read = linkSettings
	}
	words, err := read(netdev)
	if err != nil {
		return LinkModes{}, err
	}
	return ParseLinkModes(words), nil
}

// linkSettings asks twice: the first call, with no room for the masks, answers how many words they take, negated.
func linkSettings(netdev string) ([]uint32, error) {
	cmd := make([]byte, linkSettingsLen)
	binary.NativeEndian.PutUint32(cmd, ethtoolGLinkSettings)
	if err := ethtoolCall(netdev, cmd); err != nil {
		return nil, err
	}
	n := -int(int8(cmd[15])) // link_mode_masks_nwords
	if n < 1 || n > 127 {
		return nil, fmt.Errorf("ethtool: %d words of link modes", n)
	}
	cmd = make([]byte, linkSettingsLen+3*4*n) // supported, advertising, the partner's
	binary.NativeEndian.PutUint32(cmd, ethtoolGLinkSettings)
	cmd[15] = byte(n)
	if err := ethtoolCall(netdev, cmd); err != nil {
		return nil, err
	}
	out := make([]uint32, n)
	for i := range out {
		out[i] = binary.NativeEndian.Uint32(cmd[linkSettingsLen+4*i:])
	}
	return out, nil
}

const (
	iflaIfname  = 3
	iflaMaxMTU  = 51
	ifinfomsgLn = 16
)

// MaxMTUs is {netdev: the largest MTU its driver takes}, from an RTM_GETLINK dump. A netdev with no limit is left out.
func (r Reader) MaxMTUs() (map[string]int, error) {
	dump := r.LinkDump
	if dump == nil {
		dump = func() ([]byte, error) { return syscall.NetlinkRIB(syscall.RTM_GETLINK, syscall.AF_UNSPEC) }
	}
	rib, err := dump()
	if err != nil {
		return nil, fmt.Errorf("RTM_GETLINK: %w", err)
	}
	msgs, err := syscall.ParseNetlinkMessage(rib)
	if err != nil {
		return nil, fmt.Errorf("RTM_GETLINK: %w", err)
	}
	out := map[string]int{}
	for _, m := range msgs {
		if m.Header.Type != syscall.RTM_NEWLINK || len(m.Data) < ifinfomsgLn {
			continue
		}
		name, mtu := "", 0
		for a := m.Data[ifinfomsgLn:]; len(a) >= 4; {
			l := int(binary.NativeEndian.Uint16(a[0:2]))
			if l < 4 || l > len(a) {
				break
			}
			switch v := a[4:l]; binary.NativeEndian.Uint16(a[2:4]) {
			case iflaIfname:
				name = strings.TrimRight(string(v), "\x00")
			case iflaMaxMTU:
				if len(v) >= 4 {
					mtu = int(binary.NativeEndian.Uint32(v))
				}
			}
			a = a[min((l+3)&^3, len(a)):]
		}
		if name != "" && mtu > 0 {
			out[name] = mtu
		}
	}
	return out, nil
}

// Machine is the kernel's name for the processor, as `uname -m` prints it.
func (r Reader) Machine() string {
	if m := r.readTrim("proc/sys/kernel/arch"); m != "" { // Linux 6.1 and later
		return m
	}
	switch runtime.GOARCH {
	case "mips", "mipsle":
		return "mips"
	case "arm":
		return "armv7l"
	case "arm64":
		return "aarch64"
	case "amd64":
		return "x86_64"
	}
	return runtime.GOARCH
}

// Netdevs is the name of every network device.
func (r Reader) Netdevs() ([]string, error) {
	entries, err := os.ReadDir(r.path("sys/class/net"))
	if err != nil {
		return nil, err
	}
	out := make([]string, 0, len(entries))
	for _, e := range entries {
		out = append(out, e.Name())
	}
	sort.Strings(out)
	return out, nil
}

// File is a file's text under the root without its trailing newline, "" when it cannot be read.
func (r Reader) File(p ...string) string { return r.readTrim(p...) }

// Master is the bridge or bonding device a netdev is in, "" for none.
func (r Reader) Master(netdev string) string {
	to, err := os.Readlink(r.path("sys/class/net", netdev, "master"))
	if err != nil {
		return ""
	}
	return filepath.Base(to)
}

// Strings is a device-tree property that is a list of strings, nil when it is not there.
func (r Reader) Strings(p ...string) []string {
	text := strings.Trim(r.readTrim(p...), "\x00")
	if text == "" {
		return nil
	}
	return strings.Split(text, "\x00")
}

// Exists says whether a path is there.
func (r Reader) Exists(p ...string) bool {
	_, err := os.Stat(r.path(p...))
	return err == nil
}

package telemetry

import (
	"encoding/binary"
	"fmt"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

// SFPModule is what a module's ID page says about it (SFF-8472, page A0h). Diagnostics (page A2h) are not read.
type SFPModule struct {
	Vendor   string
	Part     string
	Revision string
	Serial   string
	// Compliance is the first standard the module claims ("10GBASE-SR"), or "DAC" for a direct-attach cable as a
	// UniFi switch reports one; "" if none known.
	Compliance string
}

// ParseSFP reads an SFF-8472 ID page. It needs the first 96 bytes; a page that is not an SFP's (identifier 0x03)
// is an error.
func ParseSFP(b []byte) (SFPModule, error) {
	var m SFPModule
	if len(b) < 96 {
		return m, fmt.Errorf("module EEPROM: %d bytes", len(b))
	}
	if b[0] != 0x03 {
		return m, fmt.Errorf("module identifier %#x is not an SFP", b[0])
	}
	field := func(from, to int) string {
		s := strings.Map(func(r rune) rune {
			if r < 0x20 || r > 0x7e {
				return -1
			}
			return r
		}, string(b[from:to]))
		return strings.TrimSpace(s)
	}
	m.Vendor, m.Part, m.Revision, m.Serial = field(20, 36), field(40, 56), field(56, 60), field(68, 84)
	switch {
	case b[3]&0x10 != 0:
		m.Compliance = "10GBASE-SR"
	case b[3]&0x20 != 0:
		m.Compliance = "10GBASE-LR"
	case b[3]&0x40 != 0:
		m.Compliance = "10GBASE-LRM"
	case b[3]&0x80 != 0:
		m.Compliance = "10GBASE-ER"
	case b[8]&0x0c != 0:
		m.Compliance = "DAC" // SFP+ passive or active copper (direct attach), as a UniFi switch names it
	case b[6]&0x01 != 0:
		m.Compliance = "1000BASE-SX"
	case b[6]&0x02 != 0:
		m.Compliance = "1000BASE-LX"
	case b[6]&0x04 != 0:
		m.Compliance = "1000BASE-CX"
	case b[6]&0x08 != 0:
		m.Compliance = "1000BASE-T"
	}
	return m, nil
}

// Module reads the ID page of the module in netdev's cage. A cage without a module is (false, nil).
func (r Reader) Module(netdev string) (SFPModule, bool, error) {
	read := r.ModuleEEPROM
	if read == nil {
		read = moduleEEPROM
	}
	b, err := read(netdev)
	if err == syscall.ENODEV || err == syscall.EIO {
		return SFPModule{}, false, nil // "SFP module not in cage"
	}
	if err != nil {
		return SFPModule{}, false, err
	}
	m, err := ParseSFP(b)
	return m, err == nil, err
}

const (
	siocEthtool          = 0x8946
	ethtoolGModuleInfo   = 0x42
	ethtoolGModuleEEPROM = 0x43
	idPageLen            = 256
)

// moduleEEPROM is the module's first 256 bytes through the SIOCETHTOOL ioctl (ETHTOOL_GMODULEINFO, then
// ETHTOOL_GMODULEEEPROM), what `ethtool -m` reads.
func moduleEEPROM(netdev string) ([]byte, error) {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	defer syscall.Close(fd)
	call := func(cmd []byte) error {
		var ifr [40]byte // struct ifreq: the name, then a pointer to the command
		copy(ifr[:15], netdev)
		*(*uintptr)(unsafe.Pointer(&ifr[16])) = uintptr(unsafe.Pointer(&cmd[0]))
		_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), siocEthtool, uintptr(unsafe.Pointer(&ifr[0])))
		runtime.KeepAlive(cmd)
		if errno != 0 {
			return errno
		}
		return nil
	}
	info := make([]byte, 44) // struct ethtool_modinfo: cmd, type, eeprom_len, reserved[8]
	binary.NativeEndian.PutUint32(info[0:], ethtoolGModuleInfo)
	if err := call(info); err != nil {
		return nil, err
	}
	n := min(int(binary.NativeEndian.Uint32(info[8:])), idPageLen)
	if n < 96 {
		return nil, fmt.Errorf("module EEPROM: %d bytes", n)
	}
	ee := make([]byte, 16+n) // struct ethtool_eeprom: cmd, magic, offset, len, data
	binary.NativeEndian.PutUint32(ee[0:], ethtoolGModuleEEPROM)
	binary.NativeEndian.PutUint32(ee[12:], uint32(n))
	if err := call(ee); err != nil {
		return nil, err
	}
	return ee[16:], nil
}

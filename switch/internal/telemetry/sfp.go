package telemetry

import (
	"encoding/binary"
	"fmt"
	"math"
	"strings"
	"syscall"
)

// SFPModule is what a module's ID page says about it (SFF-8472, page A0h).
type SFPModule struct {
	Vendor   string
	Part     string
	Revision string
	Serial   string
	// Compliance is the first standard the module claims ("10GBASE-SR"), or "DAC" for a direct-attach cable as a
	// UniFi switch reports one; "" if none known.
	Compliance string
	Diag       *SFPDiag // nil for a module without diagnostics, as every direct-attach cable
}

// SFPDiag is a module's own measurements (SFF-8472, page A2h).
type SFPDiag struct {
	Celsius float64
	BiasMA  float64
	TxDBm   float64
	RxDBm   float64 // noLight when nothing is received
}

// noLight is the least the format can say: 0.1 uW is one step, and none has no logarithm.
const noLight = -40.0

// ParseSFPDiag reads the measurements from the 512 bytes of a module's two pages, or nil if it has none that can be
// used: byte 92 of the ID page says whether there are any (bit 6) and whether they are calibrated (bit 5) or need the
// constants at 56-95 of the diagnostics page (bit 4). A module that wants its page switched in by hand (bit 2) is left alone.
func ParseSFPDiag(b []byte) *SFPDiag {
	if len(b) < 256+106 || b[92]&0x40 == 0 || b[92]&0x04 != 0 {
		return nil
	}
	d := b[256:]
	raw := func(at int) float64 { return float64(binary.BigEndian.Uint16(d[at:])) }
	temp, bias, tx, rx := float64(int16(binary.BigEndian.Uint16(d[96:]))), raw(100), raw(102), raw(104)
	if b[92]&0x20 == 0 {
		if b[92]&0x10 == 0 {
			return nil
		}
		slope := func(at int) float64 { return raw(at) / 256 }
		offset := func(at int) float64 { return float64(int16(binary.BigEndian.Uint16(d[at:]))) }
		bias, tx, temp = bias*slope(76)+offset(78), tx*slope(80)+offset(82), temp*slope(84)+offset(86)
		power, sum := 1.0, 0.0
		for i := range 5 { // Rx_PWR(0) is the last of the five
			sum += power * float64(math.Float32frombits(binary.BigEndian.Uint32(d[72-4*i:])))
			power *= rx
		}
		rx = sum
	}
	out := SFPDiag{Celsius: temp / 256, BiasMA: bias * 0.002, TxDBm: dbm(tx), RxDBm: dbm(rx)}
	for _, v := range []float64{out.Celsius, out.BiasMA, out.TxDBm, out.RxDBm} {
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return nil
		}
	}
	return &out
}

// dbm is a power in steps of 0.1 uW as dBm.
func dbm(steps float64) float64 {
	if steps < 1 {
		return noLight
	}
	return 10 * math.Log10(steps/10000)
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
	m.Diag = ParseSFPDiag(b)
	return m, err == nil, err
}

const (
	siocEthtool          = 0x8946
	ethtoolGModuleInfo   = 0x42
	ethtoolGModuleEEPROM = 0x43
	pagesLen             = 512 // the ID page, then the diagnostics page if there is one
)

// moduleEEPROM is the module's first 512 bytes, 256 for one without diagnostics, through the SIOCETHTOOL ioctl (ETHTOOL_GMODULEINFO, then
// ETHTOOL_GMODULEEEPROM), what `ethtool -m` reads.
func moduleEEPROM(netdev string) ([]byte, error) {
	info := make([]byte, 44) // struct ethtool_modinfo: cmd, type, eeprom_len, reserved[8]
	binary.NativeEndian.PutUint32(info[0:], ethtoolGModuleInfo)
	if err := ethtoolCall(netdev, info); err != nil {
		return nil, err
	}
	n := min(int(binary.NativeEndian.Uint32(info[8:])), pagesLen)
	if n < 96 {
		return nil, fmt.Errorf("module EEPROM: %d bytes", n)
	}
	ee := make([]byte, 16+n) // struct ethtool_eeprom: cmd, magic, offset, len, data
	binary.NativeEndian.PutUint32(ee[0:], ethtoolGModuleEEPROM)
	binary.NativeEndian.PutUint32(ee[12:], uint32(n))
	if err := ethtoolCall(netdev, ee); err != nil {
		return nil, err
	}
	return ee[16:], nil
}

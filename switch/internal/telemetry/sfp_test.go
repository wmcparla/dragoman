package telemetry

import (
	"encoding/binary"
	"math"
	"testing"
)

// diagModule is a module's two pages with diagnostics: 40.5 C, 6 mA, 0.5 mW out, 0.25 mW in.
func diagModule(flags byte) []byte {
	b := make([]byte, 512)
	b[0], b[92] = 0x03, flags
	d := b[256:]
	binary.BigEndian.PutUint16(d[96:], 40<<8|0x80)
	binary.BigEndian.PutUint16(d[100:], 3000)
	binary.BigEndian.PutUint16(d[102:], 5000)
	binary.BigEndian.PutUint16(d[104:], 2500)
	return b
}

func near(a, b float64) bool { return math.Abs(a-b) < 0.01 }

func TestSFPDiag(t *testing.T) {
	d := ParseSFPDiag(diagModule(0x60))
	if d == nil || !near(d.Celsius, 40.5) || !near(d.BiasMA, 6) || !near(d.TxDBm, -3.01) || !near(d.RxDBm, -6.02) {
		t.Fatalf("%+v", d)
	}
	b := diagModule(0x60)
	binary.BigEndian.PutUint16(b[256+96:], 0xF600) // -10 C
	binary.BigEndian.PutUint16(b[256+104:], 0)
	if d := ParseSFPDiag(b); d == nil || !near(d.Celsius, -10) || d.RxDBm != noLight {
		t.Errorf("cold and dark: %+v", d)
	}
	// External calibration: slopes 1.5 for the bias and 2 for the transmitter, offset 1 C, and a receiver of 100 + 0.5x.
	b = diagModule(0x50)
	c := b[256:]
	binary.BigEndian.PutUint16(c[76:], 0x0180)
	binary.BigEndian.PutUint16(c[80:], 0x0200)
	binary.BigEndian.PutUint16(c[84:], 0x0100)
	binary.BigEndian.PutUint16(c[86:], 0x0100)
	binary.BigEndian.PutUint32(c[72:], math.Float32bits(100))
	binary.BigEndian.PutUint32(c[68:], math.Float32bits(0.5))
	if d := ParseSFPDiag(b); d == nil || !near(d.Celsius, 41.5) || !near(d.BiasMA, 9) || !near(d.TxDBm, 0) || !near(d.RxDBm, 10*math.Log10(0.135)) {
		t.Errorf("external calibration: %+v", d)
	}
}

func TestNoSFPDiag(t *testing.T) {
	nan := diagModule(0x50)
	binary.BigEndian.PutUint32(nan[256+72:], math.Float32bits(float32(math.NaN())))
	for name, b := range map[string][]byte{"none": diagModule(0), "page to be switched in": diagModule(0x64),
		"no calibration named": diagModule(0x40), "ID page only": diagModule(0x60)[:256], "not a number": nan, "nothing": nil} {
		if d := ParseSFPDiag(b); d != nil {
			t.Errorf("%s: %+v", name, d)
		}
	}
}

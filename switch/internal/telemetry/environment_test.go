package telemetry

import (
	"errors"
	"syscall"
	"testing"
)

func TestTemperature(t *testing.T) {
	r := tree(t, map[string]string{
		"sys/class/thermal/thermal_zone0/temp":              "49500\n",
		"sys/class/thermal/thermal_zone0/trip_point_0_type": "passive\n",
		"sys/class/thermal/thermal_zone0/trip_point_0_temp": "85000\n",
		"sys/class/thermal/thermal_zone0/trip_point_1_type": "critical\n",
		"sys/class/thermal/thermal_zone0/trip_point_1_temp": "105000\n",
	})
	got, err := r.Temperature()
	if err != nil || got != (Thermal{Celsius: 49, Critical: 105}) {
		t.Fatalf("%+v %v", got, err)
	}
	if _, err := tree(t, nil).Temperature(); err == nil {
		t.Error("no sensor read as a temperature")
	}
}

// idPage is an SFF-8472 ID page with the given vendor, part, revision and serial, and compliance bytes 3, 6, 8.
func idPage(vendor, part, rev, serial string, b3, b6, b8 byte) []byte {
	b := make([]byte, 256)
	b[0], b[3], b[6], b[8] = 0x03, b3, b6, b8
	pad := func(at, n int, s string) {
		for i := range n {
			b[at+i] = ' '
		}
		copy(b[at:at+n], s)
	}
	pad(20, 16, vendor)
	pad(40, 16, part)
	pad(56, 4, rev)
	pad(68, 16, serial)
	return b
}

func TestParseSFP(t *testing.T) {
	for _, c := range []struct {
		page []byte
		want SFPModule
	}{
		{idPage("OEM", "SFP-H10GB-CU3M", "R", "SN0001", 0, 0, 0x04),
			SFPModule{Vendor: "OEM", Part: "SFP-H10GB-CU3M", Revision: "R", Serial: "SN0001", Compliance: "10GBASE-CX1"}},
		{idPage("Vendor", "SR-10G", "A", "SN0002", 0x10, 0, 0), SFPModule{Vendor: "Vendor", Part: "SR-10G", Revision: "A", Serial: "SN0002", Compliance: "10GBASE-SR"}},
		{idPage("Vendor", "T-1G", "1", "SN0003", 0, 0x08, 0), SFPModule{Vendor: "Vendor", Part: "T-1G", Revision: "1", Serial: "SN0003", Compliance: "1000BASE-T"}},
		{idPage("Vendor", "Odd", "", "SN0004", 0, 0, 0), SFPModule{Vendor: "Vendor", Part: "Odd", Serial: "SN0004"}},
	} {
		got, err := ParseSFP(c.page)
		if err != nil || got != c.want {
			t.Errorf("got %+v %v, want %+v", got, err, c.want)
		}
	}
	notSFP := idPage("X", "Y", "", "", 0, 0, 0)
	notSFP[0] = 0x11 // QSFP28
	if _, err := ParseSFP(notSFP); err == nil {
		t.Error("a QSFP page parsed as an SFP")
	}
	if _, err := ParseSFP(make([]byte, 40)); err == nil {
		t.Error("a short page parsed")
	}
}

func TestModule(t *testing.T) {
	r := Reader{ModuleEEPROM: func(dev string) ([]byte, error) {
		switch dev {
		case "lan25":
			return nil, syscall.ENODEV
		case "lan26":
			return idPage("OEM", "DAC", "R", "SN1", 0, 0, 0x04), nil
		}
		return nil, errors.New("i2c timeout")
	}}
	if _, found, err := r.Module("lan25"); found || err != nil {
		t.Errorf("empty cage: found %v, %v", found, err)
	}
	if m, found, err := r.Module("lan26"); !found || err != nil || m.Part != "DAC" {
		t.Errorf("lan26: %+v %v %v", m, found, err)
	}
	if _, found, err := r.Module("lan1"); found || err == nil {
		t.Errorf("a read error: found %v, err %v", found, err)
	}
}

package telemetry

import (
	"fmt"
	"os"
	"strconv"
	"strings"
)

// Thermal is the switch's temperature from the kernel's first thermal zone, in whole degrees C, and that zone's
// critical trip point (0 when it has none): the temperature at which the kernel shuts the system down.
type Thermal struct {
	Celsius  int
	Critical int
}

// Temperature reads /sys/class/thermal/thermal_zone0 (millidegrees). On the RTL9302D that is the SoC's own sensor
// ("cpu-thermal"), the only one the switch has.
func (r Reader) Temperature() (Thermal, error) {
	var t Thermal
	zone := "sys/class/thermal/thermal_zone0"
	raw := r.readTrim(zone, "temp")
	milli, err := strconv.Atoi(raw)
	if err != nil {
		return t, fmt.Errorf("%s/temp: %q", zone, raw)
	}
	t.Celsius = milli / 1000
	entries, err := os.ReadDir(r.path(zone))
	if err != nil {
		return t, nil
	}
	for _, e := range entries {
		name, ok := strings.CutSuffix(e.Name(), "_type")
		if !ok || !strings.HasPrefix(name, "trip_point_") || r.readTrim(zone, e.Name()) != "critical" {
			continue
		}
		if c, err := strconv.Atoi(r.readTrim(zone, name+"_temp")); err == nil && (t.Critical == 0 || c/1000 < t.Critical) {
			t.Critical = c / 1000
		}
	}
	return t, nil
}

package openwrt

import (
	"fmt"
	"strconv"
)

// stpProtos is the switch.stp.version values netifd takes as stp_proto.
var stpProtos = map[string]bool{"stp": true, "rstp": true}

// STPPriority is UniFi's bridge priority if RSTP can take it (multiples of 4096 up to 61440), with a note
// otherwise.
func STPPriority(cfg Cfg, notes *[]string) (int, bool) {
	raw := cfg.STP["priority"]
	if raw == "" {
		return 0, false
	}
	n, err := strconv.Atoi(raw)
	if err != nil {
		n = -1
	}
	if n%4096 != 0 || n < 0 || n > 61440 {
		*notes = append(*notes, fmt.Sprintf("stp priority %s not possible on a bridge; left as is", raw))
		return 0, false
	}
	return n, true
}

// stpOptions sets the bridge's spanning tree (docs/openwrt.md, "Spanning tree"): stp '1' or '0' as the controller
// says (absent is off), stp_proto 'rstp' or 'stp', and the priority. Per-port lines are not translated.
func stpOptions(s *Section, cfg Cfg, notes *[]string) {
	if cfg.STP["status"] != "enabled" {
		s.set("stp", 0)
		return
	}
	version, ok := cfg.STP["version"]
	if ok && !stpProtos[version] {
		*notes = append(*notes, fmt.Sprintf("stp version %s not translated; left as the bridge's default", version))
		ok = false
	}
	s.set("stp", 1)
	if ok {
		s.set("stp_proto", version)
	}
	if prio, ok := STPPriority(cfg, notes); ok {
		s.set("priority", prio)
	}
}

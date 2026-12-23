package openwrt

import (
	"fmt"
	"strconv"
)

const (
	// JumboMTU is what the controller sends as switch.mtu, always: UniFi's jumbo frame size.
	JumboMTU   = 9216
	defaultMTU = 1500
)

// portMTU is the MTU of every port (docs/switch.md, "MTU"), from UniFi's site setting Jumbo Frames:
// switch.jumboframes=enabled is switch.mtu (9216), anything else 1500, so turning it off puts the ports back. 0 when
// the controller sends no jumboframes key (it does not see the claim): nothing is written. Only the ports change:
// the switch's own address keeps its MTU. maxMTU is the largest the driver takes on every port (Layout.MaxMTU; 0: not known).
func portMTU(cfg Cfg, maxMTU int, notes *[]string) int {
	switch cfg.Jumbo {
	case "":
		return 0
	case "enabled":
	default:
		return defaultMTU
	}
	n, err := strconv.Atoi(cfg.MTU)
	switch {
	case cfg.MTU == "":
		return JumboMTU
	case err != nil || n < defaultMTU:
		*notes = append(*notes, fmt.Sprintf("mtu %s not possible; %d used", cfg.MTU, JumboMTU))
		return JumboMTU
	case maxMTU > 0 && n > maxMTU:
		*notes = append(*notes, fmt.Sprintf("mtu %d above the switch's %d; %d used", n, maxMTU, maxMTU))
		return maxMTU
	}
	return n
}

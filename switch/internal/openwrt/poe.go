package openwrt

import "fmt"

// PoEWanted is {netdev: power on} from switch.port.N.poe: auto is on, shutdown off. A port without the key (the controller
// sends it only for a port reported with PoE) is left out, as is one asked for passive 24 V or passthrough, with a note.
func PoEWanted(cfg Cfg, l Layout, notes *[]string) map[string]bool {
	out := map[string]bool{}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		switch mode := cfg.port(idx).Keys["poe"]; mode {
		case "":
		case "auto", "shutdown":
			out[l.Netdev(idx)] = mode == "auto"
		default:
			*notes = append(*notes, fmt.Sprintf("port %d: PoE mode %s not possible; left as it is", idx, mode))
		}
	}
	return out
}

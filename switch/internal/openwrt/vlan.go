package openwrt

import (
	"fmt"
	"slices"
	"strconv"
)

// BridgeDevice is the name of the one bridge that holds every mapped port.
const BridgeDevice = "switch"

func vidInRange(vid int) bool { return vid >= 1 && vid <= 4094 }

// atoi is strconv.Atoi with an error that names only the value.
func atoi(s string) (int, error) {
	n, err := strconv.Atoi(s)
	if err != nil {
		return 0, fmt.Errorf("not a number: %q", s)
	}
	return n, nil
}

// PortVLANs is (native VLAN id, whether there is one, sorted tagged VLAN ids) for UniFi port idx.
//
// UniFi's port settings reach the device already resolved: each network's mode is the default for every port
// (untagged for VLAN 1, tagged for the others, which is "Allow All"), switch.vlan.N.port.P.mode overrides it for
// one port (untagged, tagged, exclude), and switch.port.P.pvid names the native VLAN. "Block All" arrives as exclude
// on every network, so such a port is in no VLAN.
func PortVLANs(cfg Cfg, idx int) (native int, hasNative bool, tagged []int, err error) {
	p := cfg.port(idx)
	for _, v := range cfg.VLANs {
		mode, ok := p.VLANModes[v.Index]
		if !ok {
			mode = v.Mode
		}
		switch mode {
		case "untagged":
			if native, err = atoi(v.ID); err != nil {
				return 0, false, nil, err
			}
			hasNative = true
		case "tagged":
			id, err := atoi(v.ID)
			if err != nil {
				return 0, false, nil, err
			}
			tagged = append(tagged, id)
		}
	}
	if pvid := p.Keys["pvid"]; pvid != "" {
		if native, err = atoi(pvid); err != nil {
			return 0, false, nil, err
		}
		hasNative = true
	}
	slices.Sort(tagged)
	tagged = slices.Compact(tagged)
	if hasNative {
		tagged = slices.DeleteFunc(tagged, func(v int) bool { return v == native })
	}
	return native, hasNative, tagged, nil
}

// membership is {vlan id: {netdev: "u*" or "t"}} for every VLAN the bridge carries. A VLAN no port is in stays,
// with no ports. A VLAN id outside 1-4094 is left out with a note; a native VLAN the controller has no network for
// (a pvid on a disabled network) is carried anyway, as the port needs it.
func membership(cfg Cfg, l Layout, lags map[int]LAG, notes *[]string) (map[int]map[string]string, error) {
	out := map[int]map[string]string{}
	for _, v := range cfg.VLANs {
		vid, err := atoi(v.ID)
		if err != nil {
			return nil, err
		}
		if vidInRange(vid) {
			if out[vid] == nil {
				out[vid] = map[string]string{}
			}
		} else {
			*notes = append(*notes, fmt.Sprintf("VLAN %d: OpenWrt takes 1-4094; left out", vid))
		}
	}
	for _, idx := range cfg.portIndexes() {
		if l.Netdev(idx) == "" {
			p := cfg.Ports[idx]
			if len(p.VLANModes) > 0 || p.Keys["pvid"] != "" {
				*notes = append(*notes, fmt.Sprintf("port %d: not in the port map; VLANs not translated", idx))
			}
		}
	}
	for idx := 1; idx <= l.NumPorts(); idx++ {
		dev := bridgePort(idx, l, lags)
		if dev == "" {
			continue // the aggregation's master has its networks
		}
		if cfg.port(idx).Keys["opmode"] == "mirror" {
			continue // a mirror destination only sends the copies (TCRules)
		}
		native, hasNative, tagged, err := PortVLANs(cfg, idx)
		if err != nil {
			return nil, err
		}
		if hasNative {
			if vidInRange(native) {
				if out[native] == nil {
					out[native] = map[string]string{}
				}
				out[native][dev] = "u*"
			} else {
				*notes = append(*notes, fmt.Sprintf("port %d: native VLAN %d outside 1-4094; port left without one", idx, native))
			}
		}
		for _, vid := range tagged {
			if out[vid] != nil {
				out[vid][dev] = "t"
			}
		}
	}
	return out, nil
}

// vlanSections is the bridge-vlan sections, one per VLAN, lowest id first, each with its ports in UniFi port order.
func vlanSections(cfg Cfg, l Layout, lags map[int]LAG, notes *[]string) ([]Section, error) {
	flags, err := membership(cfg, l, lags, notes)
	if err != nil {
		return nil, err
	}
	vids := make([]int, 0, len(flags))
	for vid := range flags {
		vids = append(vids, vid)
	}
	slices.Sort(vids)
	var out []Section
	for _, vid := range vids {
		var members []string
		for idx := 1; idx <= l.NumPorts(); idx++ {
			dev := bridgePort(idx, l, lags)
			if f, ok := flags[vid][dev]; ok {
				members = append(members, dev+":"+f)
			}
		}
		s := newSection(fmt.Sprintf("vlan%d", vid), "bridge-vlan").set("device", BridgeDevice).set("vlan", vid)
		out = append(out, *s.list("ports", members))
	}
	return out, nil
}

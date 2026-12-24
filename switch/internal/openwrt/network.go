package openwrt

// Render is the whole desired state of the agent's part of /etc/config/network for a parsed system_cfg on a
// switch with the ports of l, and the notes: what the controller asked for and was not given. Order: port devices, bonding devices, the bridge, then its VLANs, so a
// section is never written before what it names. It is the full state, not a difference (Plan makes that).
//
// An error is a value the translators cannot read as a number (a VLAN id, a pvid); the config is refused whole.
func Render(cfg Cfg, l Layout) ([]Section, []string, error) {
	notes := []string{}
	lags := LAGs(cfg, l, &notes)
	members := lagOf(lags)
	out := portSections(cfg, l, members, &notes)
	out = append(out, lagSections(cfg, l, lags, portMTU(cfg, l.MaxMTU, new([]string)), &notes)...)
	var ports []string
	for idx := 1; idx <= l.NumPorts(); idx++ {
		if dev := bridgePort(idx, l, members); dev != "" {
			ports = append(ports, dev)
		}
	}
	bridge := newSection(BridgeDevice, "device").set("name", BridgeDevice).set("type", "bridge").
		set("vlan_filtering", 1).list("ports", ports)
	stpOptions(bridge, cfg, &notes)
	mc := multicastConfig(cfg, &notes)
	mc.bridgeOptions(bridge)
	out = append(out, *bridge)
	vlans, err := vlanSections(cfg, l, members, &notes)
	if err != nil {
		return nil, nil, err
	}
	for i := range vlans {
		mc.vlanOptions(&vlans[i])
	}
	return append(out, vlans...), notes, nil
}

// RenderBatch is Render as `uci batch` text, the form agent/openwrt_network.py returns.
func RenderBatch(cfg Cfg, l Layout) (string, []string, error) {
	sections, notes, err := Render(cfg, l)
	if err != nil {
		return "", nil, err
	}
	batch, err := Batch(sections)
	return batch, notes, err
}

package openwrt

// Render is the whole desired state of the agent's part of /etc/config/network for a parsed system_cfg, and the
// notes: what the controller asked for and was not given. Order: port devices, the bridge, then its VLANs, so a
// section is never written before what it names. It is the full state, not a difference (Plan makes that).
//
// An error is a value the translators cannot read as a number (a VLAN id, a pvid); the config is refused whole.
func Render(cfg Cfg) ([]Section, []string, error) {
	notes := []string{}
	out := portSections(cfg, &notes)
	bridge := newSection(BridgeDevice, "device").set("name", BridgeDevice).set("type", "bridge").
		set("vlan_filtering", 1).list("ports", Netdevs())
	stpOptions(bridge, cfg, &notes)
	mc := multicastConfig(cfg, &notes)
	mc.bridgeOptions(bridge)
	out = append(out, *bridge)
	vlans, err := vlanSections(cfg, &notes)
	if err != nil {
		return nil, nil, err
	}
	for i := range vlans {
		mc.vlanOptions(&vlans[i])
	}
	return append(out, vlans...), notes, nil
}

// RenderBatch is Render as `uci batch` text, the form agent/openwrt_network.py returns.
func RenderBatch(cfg Cfg) (string, []string, error) {
	sections, notes, err := Render(cfg)
	if err != nil {
		return "", nil, err
	}
	batch, err := Batch(sections)
	return batch, notes, err
}

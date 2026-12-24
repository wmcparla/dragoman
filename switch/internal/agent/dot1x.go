package agent

import "github.com/wmcparla/dragoman/switch/internal/openwrt"

// syncDot1X gives 802.1X its share of a system_cfg.
func (a *Agent) syncDot1X(systemCfg string) {
	if !a.features.Dot1X {
		return
	}
	var notes []string
	cfg := a.parse(systemCfg, nil)
	a.dot1x, a.dot1xOn = openwrt.Dot1XConfig(cfg, a.layout, &notes), cfg.Dot1XOn()
	if a.Dot1X == nil {
		return
	}
	for _, n := range notes {
		a.logOnce("dot1x "+n, "not translated: %s", n)
	}
	a.releaseDot1X()
}

// releaseDot1X hands the service the config, and the ports whose section still tells netifd to wait for an authentication
// that nobody will do: after a Forget, or until the config that drops the option is applied.
func (a *Agent) releaseDot1X() {
	if a.Dot1X == nil || a.dot1x.Ports == nil {
		return
	}
	var release []string
	for _, dev := range a.layout.Netdevs() {
		if _, ok := a.dot1x.Ports[dev]; !ok && a.show.DeviceOption(dev, "auth") == "1" {
			release = append(release, dev)
		}
	}
	a.Dot1X.Set(a.dot1x, release)
}

// dot1xWords is a port's dot1x_mode and dot1x_status in the words of UniFi's switches (docs/cisco.md, "802.1X").
func (a *Agent) dot1xWords(netdev string) (mode, status string) {
	if !a.dot1xOn {
		return "unknown", "disabled"
	}
	p, ok := a.dot1x.Ports[netdev]
	if !ok {
		return "force_auth", "authorized"
	}
	status = "unauthorized"
	if a.Dot1X != nil && a.Dot1X.Authorized(netdev) {
		status = "authorized"
	}
	switch p.Mode {
	case openwrt.Dot1XForceUnauthorized:
		return "force_unauth", "unauthorized"
	case openwrt.Dot1XMACBased:
		return "mac_based", status
	}
	return "auto", status
}

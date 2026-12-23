package agent

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// counterFile keeps, per port, the counters at the controller's last Reset Stats, so a restart of the agent does not
// bring the old totals back. The chip's counters cannot be cleared from Linux, so a reset is this baseline.
const counterFile = "counters.json"

func loadCounterBase(dir string) (map[string]telemetry.Counters, error) {
	b, err := os.ReadFile(filepath.Join(dir, counterFile))
	if errors.Is(err, fs.ErrNotExist) {
		return map[string]telemetry.Counters{}, nil
	}
	if err != nil {
		return map[string]telemetry.Counters{}, err
	}
	out := map[string]telemetry.Counters{}
	if err := json.Unmarshal(b, &out); err != nil {
		return map[string]telemetry.Counters{}, err
	}
	return out, nil
}

func (a *Agent) saveCounterBase() {
	b, _ := json.Marshal(a.counterBase)
	tmp := filepath.Join(a.cfg.StateDir, counterFile+".tmp")
	err := os.WriteFile(tmp, b, 0o600)
	if err == nil {
		err = os.Rename(tmp, filepath.Join(a.cfg.StateDir, counterFile))
	}
	if err != nil {
		a.log.Printf("counter reset not saved: %v; a restart of the agent brings the old totals back", err)
	}
}

// sinceReset is a port's counters less its baseline. A counter below its baseline means the chip's counters
// started again (a reboot): the baseline is dropped.
func (a *Agent) sinceReset(p telemetry.Port) telemetry.Counters {
	base, ok := a.counterBase[p.Netdev]
	if !ok {
		return p.Counters
	}
	c := p.Counters
	pairs := []struct{ cur, base *uint64 }{
		{&c.RxBytes, &base.RxBytes}, {&c.RxPackets, &base.RxPackets}, {&c.RxErrors, &base.RxErrors},
		{&c.RxDropped, &base.RxDropped}, {&c.RxMulticast, &base.RxMulticast}, {&c.TxBytes, &base.TxBytes},
		{&c.TxPackets, &base.TxPackets}, {&c.TxErrors, &base.TxErrors}, {&c.TxDropped, &base.TxDropped},
	}
	for _, x := range pairs {
		if *x.cur < *x.base {
			delete(a.counterBase, p.Netdev)
			a.saveCounterBase()
			return p.Counters
		}
	}
	for _, x := range pairs {
		*x.cur -= *x.base
	}
	return c
}

// resetCounters acts on the controller's Reset Stats (docs/protocol.md, "One-off messages"): {"cmd":
// "clear-counters", "port": N} for one port, {"cmd": "clear-all-counters"} for the switch. The Session reports
// both as unknown commands without the port, so the answer is read here.
func (a *Agent) resetCounters(plain []byte) {
	var r struct {
		Type    string `json:"_type"`
		Cmd     string `json:"cmd"`
		Port    int    `json:"port"`
		PortIdx int    `json:"port_idx"`
	}
	if json.Unmarshal(plain, &r) != nil || r.Type != "cmd" || (r.Cmd != "clear-counters" && r.Cmd != "clear-all-counters") {
		return
	}
	devs := openwrt.Netdevs()
	if r.Cmd == "clear-counters" {
		idx := r.Port
		if idx == 0 {
			idx = r.PortIdx
		}
		dev := openwrt.Netdev(idx)
		if dev == "" {
			a.log.Printf("reset stats of port %d: no such port", idx)
			return
		}
		devs = []string{dev}
	}
	ports, err := a.tel.Ports(devs)
	if err != nil {
		a.log.Printf("reset stats: counters not read: %v", err)
		return
	}
	for _, p := range ports {
		a.counterBase[p.Netdev] = p.Counters
	}
	a.saveCounterBase()
	if r.Cmd == "clear-counters" {
		a.log.Printf("reset stats of port %d", openwrt.PortIndex(devs[0]))
	} else {
		a.log.Printf("reset stats of every port")
	}
}

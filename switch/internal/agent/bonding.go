package agent

import (
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// errHalfway says that ports were taken out of the bridge and the config that puts them into their aggregation could not be
// written: what is in place has to go.
var errHalfway = errors.New("the network config could not be written half way through a link aggregation change")

// activate makes the switch take the network config just written; from is the one it replaces, nil if not known.
//
// A reload does it, and touches only the ports that change. But netifd (bonding.c, seen in 2026.12.23) sets up a bonding
// device before it takes the device's new members out of the bridge. The kernel refuses a port that is in a bridge, netifd does
// not look at the answer, and the bond stays without it. So ports that go into a bond leave the bridge first, with a
// reload of their own (moveIn). In between they are in neither and forward nothing. If the ports do not end up where they
// belong, and for an uplink that goes into a bond, the network is restarted, which takes every port down.
func (a *Agent) activate(from []byte) error {
	had := a.show
	a.readShow()
	hadBonds, bonds := had.Bonds(), a.show.Bonds()
	if maps.Equal(hadBonds, bonds) {
		return a.host.ReloadNetwork()
	}
	was, want := had.Masters(), a.show.Masters()
	var moved, joining []string
	for _, dev := range a.layout.Netdevs() {
		if a.show.DeviceOption(dev, "enabled") == "0" {
			continue // netifd leaves a disabled port out of everything
		}
		master, bond := a.tel.Master(dev), bonds[dev]
		if was[dev] != want[dev] || (bond != "" && master != bond) {
			moved = append(moved, dev)
		}
		// Also a port that is in nothing now because it was disabled: netifd would put it back in the bridge first.
		if bond != "" && master != bond && (master != "" || (was[dev] != "" && was[dev] != bond)) {
			joining = append(joining, dev)
		}
	}
	for _, dev := range joining {
		if slices.Contains(a.cfg.Uplinks(), dev) {
			// Between the steps the switch would be without its uplink, and a power cut there would leave it so.
			return a.restartNetwork("the uplink goes into an aggregation")
		}
	}
	if from == nil && len(joining) > 0 {
		return a.restartNetwork("the network config from before was not read")
	}
	a.log.Printf("link aggregation changes: reloading the network, ports %s", strings.Join(moved, " "))
	check := slices.Clone(moved)
	for _, dev := range moved {
		if bond := bonds[dev]; bond != "" && !slices.Contains(check, bond) {
			check = append(check, bond)
		}
		for _, d := range []string{dev, hadBonds[dev], bonds[dev]} { // ustpd forgets a port that leaves the bridge
			delete(a.edges, d)
		}
	}
	err := a.moveIn(from, had, joining)
	if errors.Is(err, errHalfway) {
		return err
	}
	if err == nil {
		err = a.reloadUntil(want, check)
	}
	if err != nil {
		err = a.restartNetwork(err.Error())
	}
	if len(joining) > 0 {
		if err := a.setHalfway(false); err != nil {
			a.log.Printf("%v: a restart of the agent now would undo the change", err)
		}
	}
	return err
}

// moveIn takes ports out of the bridge, or out of another bond, and puts the config back that was there when it was called:
// the next reload finds them free. The journal says so first, as an agent that stops in between must not keep what it finds.
func (a *Agent) moveIn(from []byte, had openwrt.Show, ports []string) error {
	if len(ports) == 0 {
		return nil
	}
	batch, err := had.TakeOut(ports)
	if err != nil {
		return err
	}
	target, err := a.host.ReadNetwork()
	if err != nil {
		return err
	}
	if err := a.setHalfway(true); err != nil {
		return err
	}
	err = a.host.WriteNetwork(from)
	if err == nil {
		err = a.host.Batch(batch)
	}
	if err == nil {
		err = a.host.Commit()
	}
	if err == nil {
		err = a.reloadUntil(nil, ports)
	} else if rerr := a.host.Revert(); rerr != nil {
		a.log.Printf("uci revert failed: %v", rerr)
	}
	if werr := a.host.WriteNetwork(target); werr != nil {
		return fmt.Errorf("%w: %v", errHalfway, werr)
	}
	return err
}

// reloadUntil reloads the network and waits until the kernel has each of the ports where want says, "" for nowhere.
func (a *Agent) reloadUntil(want map[string]string, ports []string) error {
	if err := a.host.ReloadNetwork(); err != nil {
		return err
	}
	for end := time.Now().Add(a.portWait); ; time.Sleep(50 * time.Millisecond) {
		i := slices.IndexFunc(ports, func(dev string) bool { return a.tel.Master(dev) != want[dev] })
		if i < 0 {
			return nil
		}
		if time.Now().After(end) {
			return fmt.Errorf("%s is in %q and not in %q after a reload", ports[i], a.tel.Master(ports[i]), want[ports[i]])
		}
	}
}

func (a *Agent) restartNetwork(why string) error {
	a.log.Printf("link aggregation changes: %s: restarting the network", why)
	a.edges = nil // ustpd starts again and has forgotten them
	return a.host.RestartNetwork()
}

// setHalfway marks the journal of the change being made.
func (a *Agent) setHalfway(on bool) error {
	j, err := loadJournal(a.cfg.StateDir)
	if err == nil && j == nil {
		err = errors.New("no copy of the network config to roll back to")
	}
	if err != nil {
		return err
	}
	j.Halfway = on
	return saveJournal(a.cfg.StateDir, *j)
}

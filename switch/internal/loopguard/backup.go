package loopguard

import (
	"context"
	"log"
	"os"
	"strings"
	"sync"
	"time"
)

const (
	bothFor   = 3 // looks in a row, one a second, at both uplinks forwarding before the backup is shut
	mainGone  = 2 // looks in a row without the main uplink before a shut backup is opened
	lookEvery = time.Second
)

// Backup watches a second way to the controller (docs/switch.md, "Backup uplink"). Spanning tree keeps that port blocked
// while the main uplink works, as long as everything between the two passes its frames on. If something stops doing
// that, both ports forward and the network is a loop: then the backup is shut, and opened again when the main uplink is
// gone or the controller's Re-enable asks for it.
type Backup struct {
	Main, Port string
	Links      Links
	Forwarding func(netdev string) bool // the port has a link and spanning tree lets it forward
	Log        *log.Logger

	mu         sync.Mutex
	on, down   bool
	both, gone int
}

// Watch says whether the controller has the port enabled. One found down is opened: a restart of the agent leaves a port
// it had shut as it is.
func (b *Backup) Watch(enabled bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if enabled && !b.on && !b.down {
		if admin, _, index := b.Links.Up(b.Port); index != 0 && !admin {
			b.open("the agent starts")
		}
	}
	b.on = enabled
	if !enabled {
		b.down, b.both, b.gone = false, 0, 0 // netifd has it down
	}
}

// Down says whether the port is shut for a loop.
func (b *Backup) Down() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.down
}

// Recover opens the port on the controller's Re-enable; false when it is not shut.
func (b *Backup) Recover() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	if !b.down {
		return false
	}
	b.open("re-enabled by the controller")
	return true
}

// open brings the port up. The caller holds the lock.
func (b *Backup) open(why string) {
	if err := b.Links.SetAdmin(b.Port, true); err != nil {
		b.Log.Printf("backup uplink: %s not opened: %v", b.Port, err)
		return
	}
	b.down, b.both, b.gone = false, 0, 0
	b.Log.Printf("backup uplink: %s opened: %s", b.Port, why)
}

func (b *Backup) look() {
	b.mu.Lock()
	defer b.mu.Unlock()
	if !b.on {
		return
	}
	main := b.Forwarding(b.Main)
	if b.down {
		if main {
			b.gone = 0
		} else if b.gone++; b.gone >= mainGone {
			b.open("the main uplink " + b.Main + " is gone")
			return
		}
		if b.Forwarding(b.Port) { // a network reload opened it: the count below shuts it again
			b.down = false
		}
		return
	}
	if !main || !b.Forwarding(b.Port) {
		b.both = 0
		return
	}
	if b.both++; b.both < bothFor {
		return
	}
	if err := b.Links.SetAdmin(b.Port, false); err != nil {
		b.Log.Printf("LOOP: both uplinks forward and %s could not be shut: %v", b.Port, err)
		return
	}
	b.down, b.both, b.gone = true, 0, 0
	b.Log.Printf("LOOP: %s and the backup uplink %s both forward, so spanning tree's frames do not get through between them; "+
		"%s shut until %s is gone or Re-enable", b.Main, b.Port, b.Port, b.Main)
}

// Run looks until ctx ends. A shut port stays shut: opening it would be the loop again.
func (b *Backup) Run(ctx context.Context) {
	t := time.NewTicker(lookEvery)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			b.look()
		}
	}
}

// PortForwards reads whether a bridge port has a link and forwards.
func PortForwards(netdev string) bool {
	read := func(name string) string {
		text, _ := os.ReadFile("/sys/class/net/" + netdev + "/" + name)
		return strings.TrimSpace(string(text))
	}
	return read("carrier") == "1" && read("brport/state") == "3"
}

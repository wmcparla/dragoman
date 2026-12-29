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

	// A shut backup is tried again, as a restart of the gateway between the two uplinks stops the frames only for a while.
	firstTry = 300  // looks from shutting it to the first try; each further one waits twice as long
	maxTries = 4    // tries without success before it stays shut
	proven   = 60   // looks a try must last without both forwarding: longer than spanning tree takes to open a port
	calm     = 3600 // looks without a loop after which the tries start over
)

// Backup watches a second way to the controller (docs/switch.md, "Backup uplink"). Spanning tree keeps that port blocked
// while the main uplink works, as long as everything between the two passes its frames on. If something stops doing
// that, both ports forward and the network is a loop: then the backup is shut, and opened again when the main uplink is
// gone or the controller's Re-enable asks for it. It is also tried again a few times by itself: a try that finds both
// forwarding is over at the first look.
type Backup struct {
	Main, Port string
	Links      Links
	Forwarding func(netdev string) bool // the port has a link and spanning tree lets it forward
	Log        *log.Logger

	mu         sync.Mutex
	on, down   bool
	both, gone int
	trying     bool // down, and open to see whether spanning tree blocks it
	tries      int  // since the last calm time
	wait       int  // looks: until the next try, or how long this one has lasted
	quiet      int  // looks without a loop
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
		b.reset() // netifd has it down
		b.tries = 0
	}
}

// Down says whether the port is shut for a loop. It still is during a try: the controller hears of the end, not of each try.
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
	b.tries = 0
	b.open("re-enabled by the controller")
	return true
}

func (b *Backup) reset() {
	b.down, b.trying, b.both, b.gone, b.wait, b.quiet = false, false, 0, 0, 0, 0
}

// open brings the port up. The caller holds the lock.
func (b *Backup) open(why string) {
	if err := b.Links.SetAdmin(b.Port, true); err != nil {
		b.Log.Printf("backup uplink: %s not opened: %v", b.Port, err)
		return
	}
	b.reset()
	b.Log.Printf("backup uplink: %s opened: %s", b.Port, why)
}

// try is one look at a shut port while the main uplink works. The caller holds the lock.
func (b *Backup) try() {
	if !b.trying {
		if b.tries >= maxTries {
			return
		}
		if b.wait++; b.wait < firstTry<<b.tries {
			return
		}
		b.tries++
		b.wait = 0
		if err := b.Links.SetAdmin(b.Port, true); err != nil {
			b.Log.Printf("backup uplink: %s not tried: %v", b.Port, err)
			return
		}
		b.trying = true
		b.Log.Printf("backup uplink: %s opened to see whether spanning tree blocks it, try %d of %d", b.Port, b.tries, maxTries)
		return
	}
	if !b.Forwarding(b.Port) {
		if b.wait++; b.wait >= proven {
			b.reset()
			b.Log.Printf("backup uplink: %s stays open: no loop in %d s", b.Port, proven)
		}
		return
	}
	if err := b.Links.SetAdmin(b.Port, false); err != nil {
		b.Log.Printf("LOOP: both uplinks forward and %s could not be shut: %v", b.Port, err)
		return
	}
	b.trying, b.wait = false, 0
	next := "it stays shut until " + b.Main + " is gone or Re-enable"
	if b.tries < maxTries {
		next = "the next try is in " + (firstTry << b.tries * lookEvery).String()
	}
	b.Log.Printf("backup uplink: %s shut again: still a loop; %s", b.Port, next)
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
		} else {
			if b.gone++; b.gone >= mainGone {
				b.open("the main uplink " + b.Main + " is gone")
			}
			return
		}
		if !b.trying && b.Forwarding(b.Port) { // a network reload opened it: the count below shuts it again
			b.reset()
			return
		}
		b.try()
		return
	}
	if !main || !b.Forwarding(b.Port) {
		b.both = 0
		if b.quiet++; b.quiet == calm {
			b.tries = 0
		}
		return
	}
	if b.both++; b.both < bothFor {
		return
	}
	if err := b.Links.SetAdmin(b.Port, false); err != nil {
		b.Log.Printf("LOOP: both uplinks forward and %s could not be shut: %v", b.Port, err)
		return
	}
	b.reset()
	b.down = true
	next := ""
	if b.tries < maxTries {
		next = ", or a try in " + (firstTry << b.tries * lookEvery).String() + " finds it blocked"
	}
	b.Log.Printf("LOOP: %s and the backup uplink %s both forward, so spanning tree's frames do not get through between them; "+
		"%s shut until %s is gone or Re-enable%s", b.Main, b.Port, b.Port, b.Main, next)
}

// Run looks until ctx ends. A shut port stays as it is.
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

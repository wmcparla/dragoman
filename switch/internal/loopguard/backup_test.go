package loopguard

import (
	"io"
	"log"
	"testing"
)

func TestBackupUplink(t *testing.T) {
	l := &fakeLinks{admin: map[string]bool{"lan25": true, "lan22": true}}
	blocked, mainUp := true, true
	b := &Backup{Main: "lan25", Port: "lan22", Links: l, Log: log.New(io.Discard, "", 0), Forwarding: func(dev string) bool {
		if dev == "lan25" {
			return mainUp
		}
		return l.admin[dev] && !blocked
	}}
	look := func(n int) {
		for range n {
			b.look()
		}
	}
	b.Watch(true)
	look(10) // spanning tree has it blocked
	mainUp, blocked = false, false
	look(10) // it carries the traffic
	mainUp = true
	look(bothFor - 1) // the main one is back, spanning tree is about to block the backup
	blocked = true
	look(5)
	if b.Down() || !l.admin["lan22"] {
		t.Fatal("shut without a loop")
	}
	blocked = false // its frames no longer get through
	look(bothFor)
	if !b.Down() || l.admin["lan22"] {
		t.Fatal("the loop stays")
	}
	look(firstTry - 1)
	if l.admin["lan22"] {
		t.Fatal("opened into the loop")
	}
	l.admin["lan22"] = true // a network reload
	look(1 + bothFor)
	if l.admin["lan22"] {
		t.Fatal("not shut again after a reload")
	}
	mainUp = false
	look(mainGone)
	if b.Down() || !l.admin["lan22"] {
		t.Fatal("not opened when the main uplink is gone")
	}
	mainUp = true
	look(bothFor)
	if !b.Recover() || !l.admin["lan22"] || b.Recover() {
		t.Fatal("Re-enable")
	}
	l.admin["lan22"] = false // left shut by an agent that stopped
	b.Watch(false)
	if l.admin["lan22"] {
		t.Fatal("opened a port the controller has disabled")
	}
	b.Watch(true)
	if !l.admin["lan22"] {
		t.Fatal("not opened at the start")
	}
}

func TestBackupUplinkTriesAgain(t *testing.T) {
	l := &fakeLinks{admin: map[string]bool{"lan25": true, "lan22": true}}
	passes, mainUp := false, true // spanning tree's frames get through, and it blocks the backup
	b := &Backup{Main: "lan25", Port: "lan22", Links: l, Log: log.New(io.Discard, "", 0), Forwarding: func(dev string) bool {
		if dev == "lan25" {
			return mainUp
		}
		return l.admin[dev] && !(passes && mainUp)
	}}
	open := 0 // looks that found the port open
	look := func(n int) {
		for range n {
			b.look()
			if l.admin["lan22"] {
				open++
			}
		}
	}
	shut := func() {
		t.Helper()
		look(bothFor)
		if !b.Down() || l.admin["lan22"] {
			t.Fatal("the loop stays")
		}
		open = 0
	}
	b.Watch(true)
	shut()

	look(firstTry)
	if !l.admin["lan22"] || !b.Down() {
		t.Fatal("not tried, or reported as fine before the try is over")
	}
	look(1)
	if l.admin["lan22"] || !b.Down() {
		t.Fatal("a try into the loop lasts longer than one look")
	}
	look(2*firstTry - 1)
	if l.admin["lan22"] {
		t.Fatal("the second try does not wait longer")
	}
	look(100 * firstTry)
	if open != maxTries || l.admin["lan22"] || !b.Down() {
		t.Fatalf("%d tries, want %d and then shut", open, maxTries)
	}

	if !b.Recover() { // by hand; the frames still do not get through
		t.Fatal("Re-enable")
	}
	shut()
	passes = true // the gateway is back
	look(firstTry + proven - 1)
	if !l.admin["lan22"] || !b.Down() {
		t.Fatal("the try ended early")
	}
	look(1)
	if !l.admin["lan22"] || b.Down() {
		t.Fatal("not back after a good try")
	}

	passes = false // soon after: the tries go on where they were
	shut()
	look(2*firstTry - 1)
	if l.admin["lan22"] {
		t.Fatal("a loop that comes back starts the tries over")
	}
	passes = true
	look(1 + proven + calm)
	passes = false
	shut()
	look(firstTry)
	if !l.admin["lan22"] {
		t.Fatal("the tries do not start over after a calm time")
	}

	mainUp = false // during a try
	look(mainGone)
	if b.Down() || !l.admin["lan22"] {
		t.Fatal("not in use when the main uplink goes during a try")
	}
}

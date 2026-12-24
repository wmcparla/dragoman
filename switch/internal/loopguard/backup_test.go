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
	look(1000)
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

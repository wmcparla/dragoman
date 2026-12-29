package dot1x

import (
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// Every link stays up in these: each port has a small switch on it, which the host is plugged into and out of.

func TestAHostWithAPasswordMovesOnABridge(t *testing.T) {
	l := newLab(t)
	if l == nil {
		return
	}
	for _, mode := range []string{openwrt.Dot1XMultiHost, openwrt.Dot1XMACBased} {
		l.start(l.config(mode, 5*time.Minute))
		for _, end := range []string{"host1", "host2", "host1"} { // there and back
			for range 3 { // most hosts say something before they authenticate, and their address alone is refused
				l.send(end, broadcast(a))
			}
			time.Sleep(50 * time.Millisecond)
			l.login(end, a, "good")
			if d := after(3*time.Second, func() bool { return l.works(end, a) }); d < 0 {
				t.Errorf("%s: no connection at %s", mode, end)
			} else {
				t.Logf("%s: connected at %s after %v", mode, end, d)
			}
		}
		if l.works("host2", a) {
			t.Errorf("%s: control: the port it left still lets its address in", mode)
		}
		l.stop()
	}
}

func TestAHostComesBackFromAnOpenPortOnABridge(t *testing.T) {
	l := newLab(t)
	if l == nil {
		return
	}
	l.start(l.config(openwrt.Dot1XMACBased, 5*time.Minute, b))
	defer l.stop()
	l.login("host1", a, "good")
	l.send("host1", broadcast(b))
	for _, m := range []mac{a, b} {
		if after(3*time.Second, func() bool { return l.works("host1", m) }) < 0 {
			t.Fatalf("%s: no connection to begin with", m)
		}
		if after(3*time.Second, func() bool { return l.works("host3", m) }) < 0 {
			t.Fatalf("%s: no connection at the open port", m)
		}
	}
	time.Sleep(time.Second)
	l.login("host1", a, "good")
	if d := after(15*time.Second, func() bool { return l.works("host1", a) }); d < 0 {
		t.Error("the host with a password: no connection back at its first port")
	} else {
		t.Logf("with a password: %v", d)
	}
	if d := after(15*time.Second, func() bool { return l.works("host1", b) }); d < 0 {
		t.Error("the host known by its address: no connection back at its first port")
	} else {
		t.Logf("by address: %v", d)
	}
}

// A host known by its address alone is refused elsewhere while its session lasts: the one it leaves behind ends with the idle timeout.
func TestAnAddressMovesWhenItsPortLetsGoOnABridge(t *testing.T) {
	l := newLab(t)
	if l == nil {
		return
	}
	const idle = 4 * time.Second
	for _, noisy := range []bool{false, true} { // whether something else is heard on the port it left
		l.start(l.config(openwrt.Dot1XMACBased, idle, b))
		l.send("host1", broadcast(b))
		if after(3*time.Second, func() bool { return l.works("host1", b) }) < 0 {
			t.Fatal("no connection to begin with")
		}
		n := 0
		d := after(idle+20*time.Second, func() bool {
			if n++; noisy && n%10 == 0 {
				l.send("host1", broadcast(mac{2, 0, 0, 0, 0, 0x55}))
			}
			return l.works("host2", b)
		})
		t.Logf("noisy %v: at the other port after %v", noisy, d)
		if d < idle-time.Second {
			t.Errorf("noisy %v: moved after %v, while its session lasted", noisy, d)
		}
		l.stop()
	}
}

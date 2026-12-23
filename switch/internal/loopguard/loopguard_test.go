package loopguard

import (
	"bytes"
	"io"
	"log"
	"net"
	"testing"
	"time"
)

type fakeLinks struct{ admin map[string]bool }

func (f *fakeLinks) Up(dev string) (bool, bool, int) {
	up, ok := f.admin[dev]
	if !ok {
		return false, false, 0
	}
	return up, up, 7
}

func (f *fakeLinks) SetAdmin(dev string, up bool) error { f.admin[dev] = up; return nil }

func newService() (*Service, *fakeLinks, *time.Time) {
	now := time.Unix(1000, 0)
	l := &fakeLinks{admin: map[string]bool{"lan1": true, "lan2": true, "lan3": true}}
	s := &Service{MAC: net.HardwareAddr{2, 0, 0, 0, 0, 1}, Links: l, Log: log.New(io.Discard, "", 0),
		nonce: [8]byte{1, 2, 3}, now: func() time.Time { return now }}
	return s, l, &now
}

func TestProbeFrame(t *testing.T) {
	s, _, _ := newService()
	p := s.probe("lan1")
	if len(p) != minFrame || !bytes.Equal(p[:6], Group) || !bytes.Equal(p[6:12], s.MAC) || p[12] != 0x90 || p[13] != 0 {
		t.Fatalf("% x", p)
	}
}

func TestOwnProbeShutsThePort(t *testing.T) {
	s, l, _ := newService()
	s.Watch([]string{"lan1"}, nil)
	probe := s.probe("lan1")
	s.received("lan2", s.probe("lan2")) // not watched
	s.received("lan1", s.probe("lan2")) // left by another port: spanning tree's
	old := bytes.Replace(probe, []byte{1, 2, 3}, []byte{9, 9, 9}, 1)
	s.received("lan1", old) // another run's nonce
	s.received("lan1", probe[:20])
	if !l.admin["lan1"] || !l.admin["lan2"] || len(s.Down()) != 0 {
		t.Fatalf("shut without a loop: %v", l.admin)
	}
	s.received("lan1", append(probe, 0, 0)) // padded on the way
	if l.admin["lan1"] || s.Down()["lan1"] != Loop {
		t.Fatal("not shut")
	}
	if p := s.tick(); len(p) != 0 {
		t.Fatalf("a shut port is probed: %v", p)
	}
	l.admin["lan1"] = true // a network reload opened it
	s.tick()
	if l.admin["lan1"] {
		t.Fatal("not shut again after a reload")
	}
}

func TestAPortComesBack(t *testing.T) {
	shut := func() (*Service, *fakeLinks, *time.Time) {
		s, l, now := newService()
		s.Watch([]string{"lan1", "lan3"}, nil)
		s.received("lan1", s.probe("lan1"))
		if l.admin["lan1"] {
			t.Fatal("not shut")
		}
		return s, l, now
	}
	for name, act := range map[string]func(*Service, *time.Time){
		"re-enable":      func(s *Service, _ *time.Time) { s.Recover("lan1") },
		"time":           func(s *Service, now *time.Time) { *now = now.Add(RecoverAfter); s.tick() },
		"turned off":     func(s *Service, _ *time.Time) { s.Watch([]string{"lan3"}, nil) },
		"the agent ends": func(s *Service, _ *time.Time) { s.Release() },
	} {
		s, l, now := shut()
		act(s, now)
		if !l.admin["lan1"] || len(s.Down()) != 0 {
			t.Errorf("%s: still shut", name)
		}
	}
	s, _, _ := shut()
	if s.Recover("lan3") {
		t.Error("recovered a port that was not shut")
	}
}

func TestAPortLeftDownIsOpened(t *testing.T) {
	s, l, _ := newService()
	l.admin["lan1"] = false // an agent killed before
	s.Watch([]string{"lan1"}, nil)
	if !l.admin["lan1"] {
		t.Fatal("left down")
	}
}

func TestBPDUGuard(t *testing.T) {
	s, l, now := newService()
	s.Watch(nil, []string{"lan2"})
	bpdu := append([]byte{1, 0x80, 0xc2, 0, 0, 0, 2, 0, 0, 0, 0, 9, 0, 39, 0x42, 0x42, 3}, make([]byte, 43)...)
	other := bytes.Clone(bpdu)
	other[14], other[15] = 0xaa, 0xaa // SNAP, not spanning tree
	s.bpdu("lan2", other)
	s.bpdu("lan2", bpdu[:16])
	s.bpdu("lan1", bpdu) // not guarded
	if len(s.Down()) != 0 {
		t.Fatalf("shut: %v", s.Down())
	}
	s.bpdu("lan2", bpdu)
	if l.admin["lan2"] || s.Down()["lan2"] != BPDU {
		t.Fatalf("not shut: %v", s.Down())
	}
	*now = now.Add(24 * time.Hour)
	s.tick()
	s.Watch(nil, []string{"lan2"}) // the same config again
	if l.admin["lan2"] {
		t.Fatal("opened by itself")
	}
	if !s.Recover("lan2") || !l.admin["lan2"] {
		t.Fatal("not re-enabled")
	}
	s.bpdu("lan2", bpdu)
	s.Watch(nil, nil)
	if !l.admin["lan2"] {
		t.Fatal("still shut with the guard off")
	}
}

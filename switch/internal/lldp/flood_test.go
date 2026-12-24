package lldp

import (
	"bytes"
	"log"
	"strings"
	"testing"
	"time"
)

// A device that keeps introducing itself and leaving fills neither the log nor the wire.
func TestAFloodOfNeighbours(t *testing.T) {
	var logs bytes.Buffer
	now := time.Unix(1000, 0)
	s := &Service{Log: log.New(&logs, "", 0), now: func() time.Time { return now }}
	answers := 0
	flood := func() {
		for range 5000 {
			for _, ttl := range []int{120, 0} {
				if s.heard("lan1", Neighbour{ChassisID: "a", PortID: "p", TTL: ttl, MED: true}) {
					answers++
				}
			}
		}
	}
	flood()
	if n := strings.Count(logs.String(), "\n"); n != logPerPort+1 || answers != 1 {
		t.Fatalf("%d lines, %d answers", n, answers)
	}
	if !s.heard("lan2", Neighbour{ChassisID: "b", PortID: "p", TTL: 120, MED: true}) || !strings.Contains(logs.String(), "lan2: neighbour b") {
		t.Fatal("another port is held back too")
	}
	now = now.Add(time.Minute)
	flood()
	if n := strings.Count(logs.String(), "\n"); n != 2*(logPerPort+1)+1 || answers != 2 {
		t.Fatalf("a minute later: %d lines, %d answers", n, answers)
	}
}

package detect

import (
	"os"
	"path/filepath"
	"regexp"

	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// routing is off unless the settings file turns it on: packets between networks go through the switch's own processor
// (docs/switch.md, "Routing"), which carries far less than its ports, and nothing in the controller says so. It needs firewall4,
// without which nothing would keep the networks apart from each other and from the management network.
func (q Request) routing() Result {
	r := Result{Name: Routing}
	on, set := q.Set[Routing]
	switch {
	case set && !on:
		r.Why = "set in the settings file"
	case !q.Reader.Exists("usr/share/firewall4"):
		r.Why = "needs firewall4, which is not installed"
	case !ServiceEnabled(q.Reader, "firewall"):
		r.Why = "needs the firewall service, which is not enabled"
	case !set:
		r.Why = "left off: it would run on the switch's processor; option l3_routing '1' turns it on"
	default:
		r.On, r.Why = true, "set in the settings file; it runs on the switch's processor"
	}
	return r
}

var reStart = regexp.MustCompile(`^S\d\d`)

// ServiceEnabled says whether a service starts at boot.
func ServiceEnabled(r telemetry.Reader, name string) bool {
	entries, err := os.ReadDir(filepath.Join(r.Root, "etc/rc.d"))
	if err != nil {
		return false
	}
	for _, e := range entries {
		if len(e.Name()) > 3 && reStart.MatchString(e.Name()) && e.Name()[3:] == name {
			return true
		}
	}
	return false
}

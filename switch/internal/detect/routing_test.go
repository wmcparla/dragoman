package detect

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/telemetry"
)

// Routing is only on when the settings say so and the firewall that keeps the networks apart is there.
func TestRoutingNeedsTheSettingAndTheFirewall(t *testing.T) {
	yes, no := map[string]bool{Routing: true}, map[string]bool{Routing: false}
	for _, c := range []struct {
		files []string
		set   map[string]bool
		on    bool
		why   string
	}{
		{[]string{"usr/share/firewall4/main.uc", "etc/rc.d/S19firewall"}, nil, false, "left off"},
		{[]string{"usr/share/firewall4/main.uc", "etc/rc.d/S19firewall"}, yes, true, "set in"},
		{[]string{"usr/share/firewall4/main.uc", "etc/rc.d/S19firewall"}, no, false, "set in"},
		{[]string{"usr/share/firewall4/main.uc", "etc/rc.d/K19firewall"}, yes, false, "not enabled"},
		{nil, yes, false, "not installed"},
	} {
		root := t.TempDir()
		for _, f := range c.files {
			if err := os.MkdirAll(filepath.Dir(filepath.Join(root, f)), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(root, f), nil, 0o644); err != nil {
				t.Fatal(err)
			}
		}
		if r := (Request{Reader: telemetry.Reader{Root: root}, Set: c.set}).routing(); r.On != c.on || !strings.Contains(r.Why, c.why) {
			t.Errorf("%v %v: %+v", c.files, c.set, r)
		}
	}
}

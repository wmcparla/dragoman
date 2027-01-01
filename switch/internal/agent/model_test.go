package agent

import (
	"testing"

	"github.com/wmcparla/dragoman/switch/internal/config"
)

// The controller has lines for every port the switch reports, with its defaults for those beyond the model's (docs/protocol.md).
func TestPortsBeyondTheModels(t *testing.T) {
	text := "switch.port.26.name=a\nswitch.port.27.name=b\nswitch.port.28.name=c\n"
	for model, want := range map[string]int{"US24PRO2": 2, "US48PRO": 0, "made up": 0} {
		a := &Agent{cfg: config.Config{Model: model}}
		silent := 0
		for _, i := range a.parse(text, new([]string)).Silent(28) {
			if i > 26 {
				silent++
			}
		}
		if silent != want {
			t.Errorf("%s: %d ports without settings, want %d", model, silent, want)
		}
	}
}

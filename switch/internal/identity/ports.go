package identity

import (
	_ "embed"
	"encoding/json"
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

// ports.json is {model code or system id: ports}, written by tools/identity-json.py from agent/identity.py.
//
//go:embed ports.json
var portsJSON []byte

var portCounts = func() map[string]int {
	var m map[string]int
	if err := json.Unmarshal(portsJSON, &m); err != nil {
		panic(err) // a broken build; the tests load it
	}
	return m
}()

// PortCount is how many ports the controller takes settings for, 0 for a model that is not listed. It knows a switch by its
// system id first, and by its model code when it has none or an unknown one.
func PortCount(model string, sysID int) int {
	if n := portCounts[fmt.Sprint(sysID)]; n > 0 {
		return n
	}
	return portCounts[model]
}

// Known says whether a controller can be expected to know the switch: by its system id, or by its model code. The lists are
// dragoman's own, so a newer model may be missing.
func Known(model string, sysID int) bool {
	if portCounts[fmt.Sprint(sysID)] > 0 {
		return true
	}
	if _, err := strconv.Atoi(model); err == nil || model == "" {
		return false // "" is the fallback entry of models.json, and ports.json has the system ids too
	}
	_, listed := models[model]
	return listed || portCounts[model] > 0
}

var rePortLine = regexp.MustCompile(`^\s*switch\.(?:vlan\.[0-9]+\.)?port\.([0-9]+)\.`)

// OfTheModel is a system_cfg without the lines about ports the model does not have (agent/identity.py, of_the_model).
func OfTheModel(systemCfg, model string, sysID int) string {
	count := PortCount(model, sysID)
	if count == 0 {
		return systemCfg
	}
	var out []string
	for _, line := range strings.Split(systemCfg, "\n") {
		if m := rePortLine.FindStringSubmatch(line); m != nil {
			if n, err := strconv.Atoi(m[1]); err != nil || n > count {
				continue
			}
		}
		out = append(out, line)
	}
	return strings.Join(out, "\n")
}

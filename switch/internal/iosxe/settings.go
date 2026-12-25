package iosxe

import (
	"errors"
	"fmt"
	"net"
	"net/netip"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/config"
)

// Settings is the agent's settings file: "name = value" lines, with # for comments.
type Settings struct {
	InformURL, MAC, Model, ModelDisplay, Version, Hostname, IP, StateDir, Dohost string
	SysID                                                                        int
	Uplink                                                                       string   // short name; "": the port with the most addresses behind it
	Ports                                                                        []string // short names in order; nil: every switch port
	Protect                                                                      []string // ports that are never changed
	Mode, FirstPush, Python                                                      string
	Rollback                                                                     int // seconds
	Save                                                                         bool
}

var defaults = map[string]string{"model": "US48PRO", "model_display": "USW-Pro-48-PoE", "version": "8.0.8.17876",
	"state_dir": "/flash/dragoman", "dohost": "dohost", "sysid": "0",
	"mode": ModeShow, "first_push": "hold", "rollback": "90", "save": "1", "python": "python"}

var known = []string{"inform_url", "mac", "model", "model_display", "sysid", "version", "hostname", "ip", "uplink", "ports",
	"state_dir", "dohost", "mode", "protect", "first_push", "rollback", "save", "python"}

// LoadSettings reads and checks the file. The error lists every problem, one per line.
func LoadSettings(path string) (Settings, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return Settings{}, err
	}
	return parseSettings(string(b))
}

func parseSettings(text string) (Settings, error) {
	var problems []error
	bad := func(format string, args ...any) { problems = append(problems, fmt.Errorf(format, args...)) }
	got := map[string]string{}
	n := 0
	for line := range strings.Lines(text) {
		n++
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		name, value, ok := strings.Cut(line, "=")
		name, value = strings.TrimSpace(name), strings.TrimSpace(value)
		switch _, twice := got[name]; {
		case !ok || !slices.Contains(known, name):
			bad("line %d: %q is not a setting (%s)", n, name, strings.Join(known, ", "))
		case twice:
			bad("line %d: %s is given twice", n, name)
		default:
			got[name] = value
		}
	}
	get := func(name string) string {
		if v := got[name]; v != "" {
			return v
		}
		return defaults[name]
	}
	s := Settings{InformURL: get("inform_url"), Model: get("model"), ModelDisplay: get("model_display"), Version: get("version"),
		Hostname: get("hostname"), IP: get("ip"), StateDir: get("state_dir"), Dohost: get("dohost"),
		Mode: get("mode"), FirstPush: get("first_push"), Python: get("python"), Save: get("save") == "1"}
	if p := config.URLProblem(s.InformURL); p != "" {
		bad("inform_url: %s", p)
	}
	if hw, err := net.ParseMAC(get("mac")); err != nil || len(hw) != 6 || hw[0]&1 != 0 {
		bad("mac: %q: required, a unicast address made for this switch (docs/deploy.md, DEVICE_MAC)", get("mac"))
	} else {
		s.MAC = hw.String()
	}
	var err error
	if s.SysID, err = strconv.Atoi(get("sysid")); err != nil || s.SysID < 0 {
		bad("sysid: %q: a whole number", get("sysid"))
	}
	if s.IP != "" {
		if a, err := netip.ParseAddr(s.IP); err != nil || !a.Is4() {
			bad("ip: %q: an IPv4 address", s.IP)
		}
	}
	if v := get("ports"); v != "" {
		if s.Ports, err = ExpandPorts(v); err != nil {
			bad("ports: %v", err)
		}
	}
	if v := get("protect"); v != "" {
		if s.Protect, err = ExpandPorts(v); err != nil {
			bad("protect: %v", err)
		}
	}
	for name, values := range map[string][]string{"mode": {ModeShow, ModeDryRun, ModeApply}, "first_push": {"hold", "apply"}, "save": {"0", "1"}} {
		if !slices.Contains(values, get(name)) {
			bad("%s: %q: one of %s", name, get(name), strings.Join(values, ", "))
		}
	}
	if s.Rollback, err = strconv.Atoi(get("rollback")); err != nil || s.Rollback < 30 || s.Rollback > 600 {
		bad("rollback: %q: seconds, 30 to 600", get("rollback"))
	}
	if s.Mode != ModeShow && get("uplink") == "" {
		bad("uplink: required with mode = %s: the agent does not guess which port it must never cut", s.Mode)
	}
	if v := get("uplink"); v != "" {
		if s.Uplink = Short(v); s.Uplink == "" {
			bad("uplink: %q: a switch port such as Te1/1/1", v)
		} else if s.Ports != nil && !slices.Contains(s.Ports, s.Uplink) {
			bad("uplink: %s is not in ports", s.Uplink)
		}
	}
	return s, errors.Join(problems...)
}

var reRange = regexp.MustCompile(`^([A-Za-z]+\d+/\d+/)(\d+)(?:-(\d+))?$`)

// ExpandPorts is "Gi1/0/1-36,Te1/0/37-48" as a list of short names, in the order given.
func ExpandPorts(spec string) ([]string, error) {
	var out []string
	for part := range strings.SplitSeq(spec, ",") {
		part = strings.TrimSpace(part)
		m := reRange.FindStringSubmatch(part)
		if m == nil {
			return nil, fmt.Errorf("%q: not a port or a range such as Gi1/0/1-24", part)
		}
		first, _ := strconv.Atoi(m[2])
		last := first
		if m[3] != "" {
			last, _ = strconv.Atoi(m[3])
		}
		if last < first || last > 128 {
			return nil, fmt.Errorf("%q: not a range of ports", part)
		}
		for i := first; i <= last; i++ {
			name := Short(m[1] + strconv.Itoa(i))
			if name == "" {
				return nil, fmt.Errorf("%q: not a switch port", part)
			}
			if slices.Contains(out, name) {
				return nil, fmt.Errorf("%s is given twice", name)
			}
			out = append(out, name)
		}
	}
	return out, nil
}

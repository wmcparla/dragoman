// Package config reads the agent's settings from the UCI file /etc/config/dragoman (docs/switch.md, "Settings").
package config

import (
	"fmt"
	"net"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// Path is where OpenWrt keeps the file.
const Path = "/etc/config/dragoman"

// Config is the agent's settings.
type Config struct {
	InformURL    string
	MAC          string // lowercase, colon-separated
	Model        string
	ModelDisplay string
	SysID        int // 0: not reported
	Version      string
	Hostname     string // "": the kernel's host name
	IP           string // "": the switch's own source address toward the controller
	Uplink       string
	Apply        bool
	Rollback     int // seconds
	StateDir     string
	AllowReboot  bool
	LLDPTransmit bool // send LLDP frames; neighbours are heard either way
}

// defaults are the ones the Python agent uses for the identity (agent/dragoman.py).
var defaults = map[string]string{
	"model":         "US24PRO",
	"model_display": "USW-Pro-24-PoE",
	"version":       "8.0.8.17876",
	"uplink":        "lan24",
	"apply":         "0",
	"rollback":      "90",
	"state_dir":     "/etc/dragoman",
	"allow_reboot":  "0",
	"lldp_transmit": "1",
}

var known = map[string]bool{"inform_url": true, "mac": true, "model": true, "model_display": true, "sysid": true,
	"version": true, "hostname": true, "ip": true, "uplink": true, "apply": true, "rollback": true,
	"state_dir": true, "allow_reboot": true, "lldp_transmit": true}

// Load reads and checks the file. The error lists every problem, one per line.
func Load(path string) (Config, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return Config{}, err
	}
	opts, err := parseUCI(string(b))
	if err != nil {
		return Config{}, fmt.Errorf("%s: %v", path, err)
	}
	return check(opts)
}

// parseUCI reads the options of the first `config dragoman` section of a UCI file. Lists, unknown options and a
// repeated option are errors.
func parseUCI(text string) (map[string]string, error) {
	opts := map[string]string{}
	in, found := false, false
	for n, raw := range strings.Split(text, "\n") {
		words, err := fields(raw)
		if err != nil {
			return nil, fmt.Errorf("line %d: %v", n+1, err)
		}
		if len(words) == 0 {
			continue
		}
		switch words[0] {
		case "config":
			if len(words) < 2 || len(words) > 3 {
				return nil, fmt.Errorf("line %d: config <type> ['name']", n+1)
			}
			in = words[1] == "dragoman" && !found
			found = found || in
		case "option":
			if len(words) != 3 {
				return nil, fmt.Errorf("line %d: option <name> '<value>'", n+1)
			}
			if !in {
				continue
			}
			if !known[words[1]] {
				return nil, fmt.Errorf("line %d: unknown option %q", n+1, words[1])
			}
			if _, dup := opts[words[1]]; dup {
				return nil, fmt.Errorf("line %d: option %q given twice", n+1, words[1])
			}
			opts[words[1]] = words[2]
		case "list":
			if in {
				return nil, fmt.Errorf("line %d: no list options here", n+1)
			}
		default:
			return nil, fmt.Errorf("line %d: not a config, option or list line", n+1)
		}
	}
	if !found {
		return nil, fmt.Errorf("no 'config dragoman' section")
	}
	return opts, nil
}

// fields splits one UCI line into words: single or double quotes group, # outside quotes starts a comment.
func fields(line string) ([]string, error) {
	var out []string
	var cur strings.Builder
	var quote byte
	inWord := false
	for i := 0; i < len(line); i++ {
		c := line[i]
		switch {
		case quote != 0:
			if c == quote {
				quote = 0
			} else {
				cur.WriteByte(c)
			}
		case c == '\'' || c == '"':
			quote, inWord = c, true
		case c == '#':
			i = len(line)
		case c == ' ' || c == '\t' || c == '\r':
			if inWord {
				out = append(out, cur.String())
				cur.Reset()
				inWord = false
			}
		default:
			cur.WriteByte(c)
			inWord = true
		}
	}
	if quote != 0 {
		return nil, fmt.Errorf("unterminated quote")
	}
	if inWord {
		out = append(out, cur.String())
	}
	return out, nil
}

func check(opts map[string]string) (Config, error) {
	get := func(k string) string {
		if v, ok := opts[k]; ok {
			return v
		}
		return defaults[k]
	}
	var problems []string
	bad := func(format string, a ...any) { problems = append(problems, fmt.Sprintf(format, a...)) }
	c := Config{Model: get("model"), ModelDisplay: get("model_display"), Version: get("version"),
		Hostname: get("hostname"), Uplink: get("uplink"), StateDir: get("state_dir")}

	if p := URLProblem(get("inform_url")); p != "" {
		bad("inform_url: %s", p)
	}
	c.InformURL = get("inform_url")

	if get("mac") == "" {
		bad("mac: required (the MAC the switch presents to the controller)")
	} else if hw, err := net.ParseMAC(get("mac")); err != nil || len(hw) != 6 || hw[0]&1 != 0 {
		bad("mac %q: not a unicast MAC like 02:00:00:00:00:01", get("mac"))
	} else {
		c.MAC = hw.String()
	}
	for _, k := range []string{"model", "model_display", "version", "hostname"} {
		v := get(k)
		if (v == "" && k != "hostname") || strings.ContainsFunc(v, func(r rune) bool { return r < 0x20 || r == 0x7f }) {
			bad("%s %q: empty or has control characters", k, v)
		}
	}
	if v := get("sysid"); v != "" {
		n, err := strconv.ParseInt(v, 0, 32)
		if err != nil || n <= 0 || n > 0xffff {
			bad("sysid %q: not a number from 1 to 0xffff (decimal, or hex with 0x)", v)
		}
		c.SysID = int(n)
	}
	if v := get("ip"); v != "" {
		if a, err := netip.ParseAddr(v); err != nil || !a.Is4() {
			bad("ip %q: not an IPv4 address", v)
		}
		c.IP = v
	}
	if openwrt.PortIndex(c.Uplink) == 0 {
		bad("uplink %q: not a port (lan1 to lan%d)", c.Uplink, openwrt.NumPorts)
	}
	var err error
	if c.Apply, err = flag(get("apply")); err != nil {
		bad("apply: %v", err)
	}
	if c.AllowReboot, err = flag(get("allow_reboot")); err != nil {
		bad("allow_reboot: %v", err)
	}
	if c.LLDPTransmit, err = flag(get("lldp_transmit")); err != nil {
		bad("lldp_transmit: %v", err)
	}
	if c.Rollback, err = strconv.Atoi(get("rollback")); err != nil || c.Rollback < 30 || c.Rollback > 3600 {
		bad("rollback %q: seconds from 30 to 3600", get("rollback"))
	}
	if !filepath.IsAbs(c.StateDir) {
		bad("state_dir %q: not an absolute path", c.StateDir)
	}
	if len(problems) > 0 {
		return Config{}, fmt.Errorf("%s", strings.Join(problems, "\n"))
	}
	return c, nil
}

func flag(v string) (bool, error) {
	switch v {
	case "0":
		return false, nil
	case "1":
		return true, nil
	}
	return false, fmt.Errorf("%q: must be 0 or 1", v)
}

// URLProblem says why an inform URL is refused, or "" when it is acceptable: absolute http with an IP literal host
// (the controller refuses a host name in the inform_url the device reports), a valid port, and no credentials,
// query or fragment. agent/lifecycle.py's url_problem, without https: informs are plain HTTP (their payload is
// encrypted), and the agent carries no TLS code.
func URLProblem(raw string) string {
	if raw == "" {
		return "required (http://<controller address>:8080/inform)"
	}
	if len(raw) > 2048 || strings.ContainsFunc(raw, func(r rune) bool { return r <= ' ' || r == 0x7f }) {
		return fmt.Sprintf("%q: too long or has spaces or control characters", raw)
	}
	u, err := url.Parse(raw)
	switch {
	case err != nil:
		return fmt.Sprintf("%q: not a URL", raw)
	case u.Scheme != "http":
		return fmt.Sprintf("%q: not http", raw)
	case u.User != nil:
		return fmt.Sprintf("%q: carries credentials", raw)
	case u.RawQuery != "" || u.Fragment != "" || u.ForceQuery:
		return fmt.Sprintf("%q: carries a query or fragment", raw)
	}
	if _, err := netip.ParseAddr(u.Hostname()); err != nil {
		return fmt.Sprintf("%q: the host is not an IP address", raw)
	}
	if p := u.Port(); p != "" {
		if n, err := strconv.Atoi(p); err != nil || n < 1 || n > 65535 {
			return fmt.Sprintf("%q: bad port", raw)
		}
	}
	return ""
}

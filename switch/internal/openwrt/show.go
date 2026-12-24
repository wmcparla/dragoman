package openwrt

import (
	"fmt"
	"strings"
)

// ShowSection is one section of `uci show network` output.
type ShowSection struct {
	Name    string
	Type    string
	Options map[string][]string
}

// Get is the first value of an option, or "".
func (s *ShowSection) Get(key string) string {
	if v := s.Options[key]; len(v) > 0 {
		return v[0]
	}
	return ""
}

// Show is the switch's network config as `uci -q show network` prints it, sections in file order.
type Show struct {
	Sections map[string]*ShowSection
	Order    []string
}

// ParseShow reads `uci show network` output: "network.<section>=<type>" and "network.<section>.<option>=<value>",
// where a value is one or more single-quoted words: a list prints as several, and a quote inside a value closes
// the quoting, is escaped with a backslash and opens it again.
func ParseShow(text string) (Show, error) { return ParseShowOf(Config, text) }

// ParseShowOf is ParseShow for another config.
func ParseShowOf(config, text string) (Show, error) {
	out := Show{Sections: map[string]*ShowSection{}}
	for n, line := range strings.Split(text, "\n") {
		line = strings.TrimRight(line, "\r")
		if line == "" {
			continue
		}
		key, value, ok := strings.Cut(line, "=")
		rest, isNet := strings.CutPrefix(key, config+".")
		if !ok || !isNet || rest == "" {
			return Show{}, fmt.Errorf("uci show line %d: not %s.<section>[.<option>]=<value>: %q", n+1, config, line)
		}
		name, option, isOption := strings.Cut(rest, ".")
		if !isOption {
			out.Sections[name] = &ShowSection{Name: name, Type: value, Options: map[string][]string{}}
			out.Order = append(out.Order, name)
			continue
		}
		s := out.Sections[name]
		if s == nil {
			return Show{}, fmt.Errorf("uci show line %d: option of unknown section %q", n+1, name)
		}
		words, err := splitWords(value)
		if err != nil {
			return Show{}, fmt.Errorf("uci show line %d: %v", n+1, err)
		}
		s.Options[option] = words
	}
	return out, nil
}

// splitWords splits a uci show value into its words: single quotes group, a backslash outside quotes takes the next
// character as it is, and unquoted whitespace separates.
func splitWords(s string) ([]string, error) {
	var out []string
	var cur strings.Builder
	inWord, quoted := false, false
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch {
		case quoted:
			if c == '\'' {
				quoted = false
			} else {
				cur.WriteByte(c)
			}
		case c == '\'':
			quoted, inWord = true, true
		case c == '\\' && i+1 < len(s):
			i++
			cur.WriteByte(s[i])
			inWord = true
		case c == ' ' || c == '\t':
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
	if quoted {
		return nil, fmt.Errorf("unterminated quote in %q", s)
	}
	if inWord {
		out = append(out, cur.String())
	}
	return out, nil
}

// PVIDs is the native VLAN of each port netdev in the bridge's bridge-vlan sections, whoever wrote them: the VLAN
// that marks the port with "*", else the one VLAN it is in untagged (":u" or no flag). A port with neither is left
// out.
func (sh Show) PVIDs() map[string]int {
	star := map[string]int{}
	untagged := map[string][]int{}
	for _, name := range sh.Order {
		s := sh.Sections[name]
		if s.Type != "bridge-vlan" || s.Get("device") != BridgeDevice {
			continue
		}
		var vid int
		if _, err := fmt.Sscanf(s.Get("vlan"), "%d", &vid); err != nil {
			continue
		}
		for _, p := range s.Options["ports"] {
			// An option (not a list) of ports is one word holding them all.
			for _, w := range strings.Fields(p) {
				dev, flags, _ := strings.Cut(w, ":")
				if strings.Contains(flags, "*") {
					star[dev] = vid
				}
				if !strings.Contains(flags, "t") {
					untagged[dev] = append(untagged[dev], vid)
				}
			}
		}
	}
	out := map[string]int{}
	for dev, vids := range untagged {
		if len(vids) == 1 {
			out[dev] = vids[0]
		}
	}
	for dev, vid := range star {
		out[dev] = vid
	}
	return out
}

// DeviceOption is an option of the device section for a netdev (the agent's own if there is one), or "".
func (sh Show) DeviceOption(netdev, key string) string {
	if s := sh.Sections[Prefix+netdev]; s != nil && s.Type == "device" {
		return s.Get(key)
	}
	for _, name := range sh.Order {
		if s := sh.Sections[name]; s.Type == "device" && s.Get("name") == netdev {
			return s.Get(key)
		}
	}
	return ""
}

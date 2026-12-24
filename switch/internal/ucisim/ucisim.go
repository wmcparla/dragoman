// Package ucisim is a model of `uci batch` and `uci show` for the network config, for tests: it runs the batch
// lines the agent writes (delete, set, add_list) and prints the result as `uci show network` does.
package ucisim

import (
	"fmt"
	"slices"
	"strings"
)

type section struct {
	name, kind string
	keys       []string
	opts       map[string][]string
}

// Network is one /etc/config/network.
type Network struct{ sections []*section }

// Parse reads `uci show network` text (single-quoted values, lists as several words).
func Parse(show string) (*Network, error) {
	n := &Network{}
	return n, n.Batch(toBatch(show))
}

// toBatch turns show lines into the set and add_list lines that make them.
func toBatch(show string) string {
	var out []string
	for _, line := range strings.Split(show, "\n") {
		key, value, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		if strings.Count(key, ".") == 1 {
			out = append(out, "set "+line)
			continue
		}
		words := splitQuoted(value)
		if len(words) == 1 {
			out = append(out, "set "+key+"='"+words[0]+"'")
			continue
		}
		for _, w := range words {
			out = append(out, "add_list "+key+"='"+w+"'")
		}
	}
	return strings.Join(out, "\n")
}

func splitQuoted(v string) []string {
	var out []string
	for _, w := range strings.Split(v, "' '") {
		out = append(out, strings.Trim(w, "'"))
	}
	return out
}

func (n *Network) find(name string) *section {
	for _, s := range n.sections {
		if s.name == name {
			return s
		}
	}
	return nil
}

// Batch runs batch lines. Like uci, a delete of a section that is not there is an error.
func (n *Network) Batch(batch string) error {
	for _, line := range strings.Split(strings.TrimSpace(batch), "\n") {
		if line == "" {
			continue
		}
		cmd, arg, _ := strings.Cut(line, " ")
		key, value, _ := strings.Cut(arg, "=")
		path := strings.Split(strings.TrimPrefix(key, "network."), ".")
		value = strings.Trim(value, "'")
		switch {
		case cmd == "delete" && len(path) == 1:
			if n.find(path[0]) == nil {
				return fmt.Errorf("uci: Entry not found: %s", line)
			}
			n.sections = slices.DeleteFunc(n.sections, func(s *section) bool { return s.name == path[0] })
		case cmd == "delete" && len(path) == 2:
			s := n.find(path[0])
			if s == nil || !slices.Contains(s.keys, path[1]) {
				return fmt.Errorf("uci: Entry not found: %s", line)
			}
			s.keys = slices.DeleteFunc(s.keys, func(k string) bool { return k == path[1] })
			delete(s.opts, path[1])
		case cmd == "set" && len(path) == 1:
			if s := n.find(path[0]); s != nil {
				s.kind = value
			} else {
				n.sections = append(n.sections, &section{name: path[0], kind: value, opts: map[string][]string{}})
			}
		case (cmd == "set" || cmd == "add_list") && len(path) == 2:
			s := n.find(path[0])
			if s == nil {
				return fmt.Errorf("uci: Entry not found: %s", line)
			}
			if _, ok := s.opts[path[1]]; !ok {
				s.keys = append(s.keys, path[1])
			}
			if cmd == "set" {
				s.opts[path[1]] = []string{value}
			} else {
				s.opts[path[1]] = append(s.opts[path[1]], value)
			}
		default:
			return fmt.Errorf("uci: not understood: %s", line)
		}
	}
	return nil
}

// Show prints the config as `uci show network` does.
func (n *Network) Show() string {
	var b strings.Builder
	for _, s := range n.sections {
		fmt.Fprintf(&b, "network.%s=%s\n", s.name, s.kind)
		for _, k := range s.keys {
			fmt.Fprintf(&b, "network.%s.%s='%s'\n", s.name, k, strings.Join(s.opts[k], "' '"))
		}
	}
	return b.String()
}

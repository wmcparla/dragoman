package openwrt

import (
	"fmt"
	"slices"
	"strconv"
	"strings"
)

// Prefix names every section the agent writes, so a full desired state can replace exactly what the agent owns and
// leave the rest of /etc/config/network alone.
const (
	Prefix = "unifi_"
	Config = "network"
)

// Option is one UCI option of a section. A list option is written as one add_list line per value.
type Option struct {
	Key    string
	Values []string
	List   bool
}

// Section is one network section the agent writes, deleted and written again whole.
type Section struct {
	Name    string // with the prefix: unifi_lan3
	Type    string // device, bridge-vlan
	Options []Option
}

// Get is the values of an option, or nil.
func (s Section) Get(key string) []string {
	for _, o := range s.Options {
		if o.Key == key {
			return o.Values
		}
	}
	return nil
}

// newSection is section `unifi_<name>` of type kind.
func newSection(name, kind string) *Section {
	return &Section{Name: Prefix + name, Type: kind}
}

func (s *Section) set(key string, value any) *Section {
	s.Options = append(s.Options, Option{Key: key, Values: []string{fmt.Sprint(value)}})
	return s
}

func (s *Section) list(key string, values []string) *Section {
	s.Options = append(s.Options, Option{Key: key, Values: slices.Clone(values), List: true})
	return s
}

// Quote is a UCI value in single quotes. The values written are numbers, interface names and fixed words (and a
// MAC carried over from the switch); anything that would end the quoting is refused.
func Quote(value string) (string, error) {
	if strings.ContainsAny(value, "'\n") {
		return "", fmt.Errorf("not a UCI value: %s", strconv.Quote(value))
	}
	return "'" + value + "'", nil
}

// Lines is the batch lines that replace the section: a delete, the section, then each option in order.
func (s Section) Lines() ([]string, error) { return s.linesIn(Config) }

// linesIn is Lines for a section of another config.
func (s Section) linesIn(config string) ([]string, error) {
	full := config + "." + s.Name
	out := []string{"delete " + full, "set " + full + "=" + s.Type}
	for _, o := range s.Options {
		for _, v := range o.Values {
			q, err := Quote(v)
			if err != nil {
				return nil, err
			}
			if o.List {
				out = append(out, "add_list "+full+"."+o.Key+"="+q)
			} else {
				out = append(out, "set "+full+"."+o.Key+"="+q)
			}
		}
	}
	return out, nil
}

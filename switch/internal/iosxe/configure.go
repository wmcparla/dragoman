package iosxe

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"os/exec"
	"regexp"
	"strings"
	"time"
)

const configureTimeout = 120 * time.Second

// configure.py sends lines with the cli module of Guest Shell's Python. It runs on Python 2.7 and 3.
//
//go:embed configure.py
var configureScript string

// Configurer changes the switch.
type Configurer interface {
	Configure(ctx context.Context, lines []string) error // config-mode lines, in order
	Save(ctx context.Context) error                      // the running config, for the next start
}

// Python changes the switch through Python's cli module. dohost could, but Cisco documents only show commands for it,
// and the module says for each line whether IOS took it.
type Python struct {
	Path string
}

// allowed is every line that may be sent, whatever asks for it.
var allowed = regexp.MustCompile(`^(?:interface [A-Za-z]+\d+/\d+/\d+|(?:no )?vlan \d{1,4}|exit|(?:no )?shutdown|description [\x20-\x7e]{1,240}|no description|` +
	`switchport access vlan \d{1,4}|switchport trunk native vlan \d{1,4}|switchport trunk allowed vlan (?:add )?(?:none|[\d,-]+)|` +
	`switchport mode (?:access|trunk|dynamic auto|dynamic desirable)|switchport nonegotiate|` +
	`no switchport (?:access vlan|trunk native vlan|trunk allowed vlan|mode|nonegotiate))$`)

// Configure sends config lines. None is sent when one is not of the kinds above.
func (p Python) Configure(ctx context.Context, lines []string) error {
	for _, l := range lines {
		if !allowed.MatchString(l) {
			return fmt.Errorf("%q: not a line this agent may send", l)
		}
	}
	return p.run(ctx, map[string]any{"configure": append(append([]string{}, lines...), "end")})
}

// Save copies the running config to the startup config: all of it, also what others changed.
func (p Python) Save(ctx context.Context) error {
	return p.run(ctx, map[string]any{"execute": "write memory"})
}

// Check says whether Python and its cli module are there. It changes nothing.
func (p Python) Check(ctx context.Context) error {
	return p.run(ctx, map[string]any{})
}

func (p Python) run(ctx context.Context, job map[string]any) error {
	in, err := json.Marshal(job)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, configureTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, p.Path, "-c", configureScript)
	cmd.WaitDelay = time.Second
	out, stderr := &limited{max: 256 << 10}, &limited{max: 4 << 10}
	cmd.Stdin, cmd.Stdout, cmd.Stderr = strings.NewReader(string(in)), out, stderr
	if err := cmd.Run(); err != nil {
		if ctx.Err() != nil {
			err = ctx.Err()
		}
		return fmt.Errorf("%s: %v: %s", p.Path, err, lastLine(stderr.String()))
	}
	// The module may print something of its own: the answer is the last line.
	var answer struct {
		OK     bool     `json:"ok"`
		Errors []string `json:"errors"`
	}
	if err := json.Unmarshal([]byte(lastLine(out.String())), &answer); err != nil {
		return fmt.Errorf("%s: the answer was not understood: %q", p.Path, lastLine(out.String()))
	}
	if !answer.OK {
		return errors.New(strings.Join(answer.Errors, "; "))
	}
	return nil
}

func lastLine(s string) string {
	s = strings.TrimSpace(s)
	return s[strings.LastIndex(s, "\n")+1:]
}

// Package iosxe shows a Catalyst in the UniFi controller from the switch's own Guest Shell. It reads IOS with "show"
// commands through dohost, and changes ports and VLANs only when told to (docs/guestshell.md).
package iosxe

import (
	"bytes"
	"context"
	"fmt"
	"os/exec"
	"strings"
	"time"
)

const (
	showTimeout = 60 * time.Second // one command: "show interfaces" of a stack is long
	maxOutput   = 4 << 20
)

// Shell runs an IOS exec command and returns what it printed.
type Shell interface {
	Show(ctx context.Context, command string) (string, error)
}

// Dohost runs commands with Guest Shell's dohost, which needs "ip http server" on the switch.
type Dohost struct {
	Path string
}

// Show runs one show command. Anything else is refused here, so that no caller can change the switch this way.
func (d Dohost) Show(ctx context.Context, command string) (string, error) {
	if err := readOnly(command); err != nil {
		return "", err
	}
	ctx, cancel := context.WithTimeout(ctx, showTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, d.Path, command) // one argument, no shell
	cmd.WaitDelay = time.Second
	out, stderr := &limited{max: maxOutput}, &limited{max: 4 << 10}
	cmd.Stdout, cmd.Stderr = out, stderr
	err := cmd.Run()
	switch {
	case ctx.Err() != nil:
		return "", fmt.Errorf("%q: %w", command, ctx.Err())
	case err != nil:
		return "", fmt.Errorf("%q: %v: %s", command, err, firstLine(stderr.String()+out.String()))
	case out.over:
		return "", fmt.Errorf("%q: answer over %d bytes", command, maxOutput)
	}
	text := strings.ReplaceAll(out.String(), "\r", "")
	if line := refusal(text); line != "" {
		return "", fmt.Errorf("%q: IOS says %q", command, line)
	}
	if strings.TrimSpace(text) == "" {
		return "", fmt.Errorf("%q: no output (is \"ip http server\" configured?)", command)
	}
	return text, nil
}

// readOnly refuses everything but a single show command. A show piped to redirect, tee or append writes a file.
func readOnly(command string) error {
	if !strings.HasPrefix(command, "show ") || strings.ContainsAny(command, "\r\n;|") {
		return fmt.Errorf("%q: not a plain show command", command)
	}
	return nil
}

// refusal is the line in which IOS refuses a command, or "". It comes at once, after at most the command and the mark under
// the wrong word; further down it is text that somebody else wrote, such as an LLDP neighbour's description.
func refusal(text string) string {
	n := 0
	for line := range strings.Lines(text) {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		if n++; n > 3 {
			break
		}
		for _, p := range []string{"% Invalid input", "% Incomplete command", "% Ambiguous command", "% Authorization failed",
			"Command authorization failed"} {
			if strings.HasPrefix(line, p) {
				return line
			}
		}
	}
	return ""
}

func firstLine(s string) string {
	line, _, _ := strings.Cut(strings.TrimSpace(s), "\n")
	return line
}

// limited keeps at most max bytes and notes that there were more.
type limited struct {
	buf  bytes.Buffer // not embedded: its ReadFrom would go past max
	max  int
	over bool
}

func (l *limited) String() string { return l.buf.String() }

func (l *limited) Write(p []byte) (int, error) {
	if room := l.max - l.buf.Len(); len(p) > room {
		l.over = true
		l.buf.Write(p[:max(room, 0)])
		return len(p), nil // go on reading, or the command would block
	}
	return l.buf.Write(p)
}

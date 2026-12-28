package iosxe

import (
	"context"
	"fmt"
	"io"
	"os"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"time"
)

// Probe prints what a report needs to say whether this can work on a switch: the container, how long each command takes,
// and what was understood of its answer. It prints no address, serial number, host name or description. It is 0 when
// every command that the agent cannot do without worked.
func Probe(ctx context.Context, w io.Writer, ios Shell, python Python, stateDir string) int {
	line := func(name, format string, args ...any) {
		fmt.Fprintf(w, "%-28s %s\n", name, fmt.Sprintf(format, args...))
	}
	kernel, _ := os.ReadFile("/proc/sys/kernel/osrelease")
	line("kernel", "%s, this program is %s", strings.TrimSpace(string(kernel)), runtime.GOARCH)
	var fs syscall.Statfs_t
	if err := syscall.Statfs(stateDir, &fs); err != nil {
		line("state directory", "%s: %v", stateDir, err)
	} else {
		line("state directory", "%s, %d kB free", stateDir, uint64(fs.Bavail)*uint64(fs.Bsize)>>10)
	}
	show := func(command string, use func(string) string) bool {
		start := time.Now()
		text, err := ios.Show(ctx, command)
		took := time.Since(start).Round(10 * time.Millisecond)
		if err != nil {
			line(command, "FAILED after %s: %v", took, err)
			return false
		}
		line(command, "%s, %d bytes: %s", took, len(text), use(text))
		return true
	}
	ports := 0
	ok := show("show interfaces", func(t string) string {
		all := ParseInterfaces(t)
		names := SwitchPorts(all)
		if ports = len(names); ports == 0 {
			return "NO SWITCH PORT FOUND"
		}
		up, kinds := 0, []string{}
		for _, i := range all {
			if Short(i.Name) == "" {
				continue
			}
			if i.Up {
				up++
			}
			name, _, _ := portMedia(i)
			if k := fmt.Sprintf("%s as %s", orUnknown(i.Media), name); !slices.Contains(kinds, k) {
				kinds = append(kinds, k)
			}
		}
		return fmt.Sprintf("%d switch ports, %d up; media: %s", ports, up, strings.Join(kinds, "; "))
	})
	show("show mac address-table", func(t string) string { return fmt.Sprintf("%d addresses", len(ParseMACs(t))) })
	show("show lldp neighbors detail", func(t string) string {
		all, err := ParseLLDP(t)
		if err != nil {
			return "NOT USED: " + err.Error()
		}
		return fmt.Sprintf("%d neighbours", len(all))
	})
	show("show version", func(t string) string {
		v := ParseVersion(t)
		return fmt.Sprintf("%s, IOS XE %s, up %d s", orUnknown(v.Model), orUnknown(v.Release), v.Uptime)
	})
	show("show running-config", func(t string) string {
		all, left := ParseRunning(t), 0
		for _, p := range all {
			if p.Left != "" {
				left++
			}
		}
		return fmt.Sprintf("%d ports, the VLANs of %d are not for the agent to change", len(all), left)
	})
	show("show vlan brief", func(t string) string { return fmt.Sprintf("%d VLANs", len(ParseVLANs(t))) })
	if err := python.Check(ctx); err != nil {
		line("changing the switch", "NOT POSSIBLE: %v", err)
	} else {
		line("changing the switch", "%s has the cli module", python.Path)
	}
	if !ok || ports == 0 {
		return 1
	}
	return 0
}

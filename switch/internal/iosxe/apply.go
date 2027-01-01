package iosxe

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/exchange"
	"github.com/wmcparla/dragoman/switch/internal/identity"
)

// What the agent does with a config (the setting mode).
const (
	ModeShow   = "show"    // nothing: UniFi is not offered VLANs, and each config is reported as taken
	ModeDryRun = "dry-run" // logs the commands; reports a config only when the switch has it already
	ModeApply  = "apply"
)

const (
	settle     = 5 * time.Second  // after a change, before an answer of the controller counts
	checkEvery = 60 * time.Second // a config that waits is compared with the switch this often
	probeWait  = 5 * time.Second  // between informs while a change waits for the controller
	undoFile   = "undo.json"
	noteFile   = "mode.json"
)

// undo is what takes a change back. It is on the flash from before the first command until the change is confirmed or
// undone, so a restart in between undoes it.
type undo struct {
	Version string                `json:"version"`
	Ports   []string              `json:"ports"`
	Before  map[string]PortConfig `json:"before"` // of Ports
	VLANs   []int                 `json:"vlans"`  // made by the change
}

// note is what the agent remembers of the mode.
type note struct {
	Mode    string   `json:"mode"`
	Ports   []string `json:"ports"`
	Matched bool     `json:"matched"` // the switch had a config of the controller's once: the next ones may be applied
}

// writer is the part of the agent that changes the switch.
type writer struct {
	note      note
	change    *undo // waiting for the controller's answer, or to be undone
	undoing   bool
	settleAt  time.Time
	deadline  time.Time
	refused   string // a cfgversion that is not tried again
	checked   string // the cfgversion last compared, and when
	checkedAt time.Time
}

func readJSON(path string, v any) (bool, error) {
	b, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err == nil {
		err = json.Unmarshal(b, v)
	}
	if err != nil {
		return false, fmt.Errorf("%s: %w", path, err)
	}
	return true, nil
}

func (a *Agent) writeJSON(name string, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return exchange.WriteFile(filepath.Join(a.set.StateDir, name), append(b, '\n'), 0o600)
}

func (a *Agent) saveNote() {
	if err := a.writeJSON(noteFile, a.w.note); err != nil {
		a.log.Printf("STATE NOT SAVED (%v)", err)
	}
}

// loadWriter reads what an earlier run left. again says that UniFi must send its config once more: it says nothing about
// VLANs to a switch that did not offer them, and sends a config only for a version it does not know.
func (a *Agent) loadWriter() (again bool, err error) {
	found, err := readJSON(filepath.Join(a.set.StateDir, noteFile), &a.w.note)
	if err != nil {
		return false, err
	}
	var u undo
	left, err := readJSON(filepath.Join(a.set.StateDir, undoFile), &u)
	if err != nil {
		return false, err
	}
	if left {
		if a.set.Mode != ModeApply {
			return false, fmt.Errorf("a change was not confirmed when the agent stopped: start it with mode = apply, so that it can undo it, "+
				"or delete %s to keep the change", filepath.Join(a.set.StateDir, undoFile))
		}
		a.log.Printf("config %s was not confirmed when the agent stopped: undoing it", u.Version)
		a.w.change, a.w.undoing = &u, true
	}
	n := a.w.note
	again = found && n.Mode == ModeShow && a.set.Mode != ModeShow
	if n.Mode == ModeShow || !slices.Equal(n.Ports, a.ports) {
		n.Matched = false
	}
	n.Mode, n.Ports = a.set.Mode, a.ports
	if !found || n.Mode != a.w.note.Mode || !slices.Equal(n.Ports, a.w.note.Ports) || n.Matched != a.w.note.Matched {
		a.w.note = n
		a.saveNote()
	}
	return again, nil
}

// readConfig reads the ports' config and the VLANs.
func (a *Agent) readConfig(ctx context.Context) (map[string]PortConfig, map[int]bool, error) {
	text, err := a.ios.Show(ctx, "show running-config")
	if err != nil {
		return nil, nil, err
	}
	running := ParseRunning(text)
	if len(running) == 0 {
		return nil, nil, errors.New("no port found in \"show running-config\"")
	}
	text, err = a.ios.Show(ctx, "show vlan brief")
	if err != nil {
		return nil, nil, err
	}
	vlans := ParseVLANs(text)
	if len(vlans) == 0 {
		return nil, nil, errors.New("no VLAN found in \"show vlan brief\"")
	}
	return running, vlans, nil
}

func (a *Agent) fullNames() map[string]string {
	out := map[string]string{}
	for _, i := range a.interfaces {
		if s := Short(i.Name); s != "" {
			out[s] = i.Name
		}
	}
	return out
}

func (a *Agent) rules() Rules { return Rules{Uplink: a.set.Uplink, Protect: a.set.Protect} }

// work goes on with a change that waits, or starts the one that UniFi asks for. It runs before each inform.
func (a *Agent) work(ctx context.Context) {
	if a.w.change != nil {
		if !a.w.undoing && a.now().After(a.w.deadline) {
			a.log.Printf("config %s: no confirmation from the controller for %d s: undoing it", a.w.change.Version, a.set.Rollback)
			a.w.undoing = true
		}
		if a.w.undoing {
			a.takeBack(ctx)
		}
		return
	}
	version, text, ok := a.session.Pending()
	if !ok || version == a.w.refused || (version == a.w.checked && a.now().Sub(a.w.checkedAt) < checkEvery) {
		return
	}
	if a.set.Mode == ModeShow {
		a.log.Printf("config %s: NOT applied (mode is show); reported as taken", version)
		a.markApplied(version)
		return
	}
	a.w.checked, a.w.checkedAt = version, a.now()
	text = identity.OfTheModel(text, a.set.Model, a.set.SysID)
	running, vlans, err := a.readConfig(ctx)
	if err != nil {
		a.logOnce("config", "config %s: the switch's config was not read: %v", version, err)
		return
	}
	a.logOnce("config", "")
	plan := MakePlan(text, a.ports, a.fullNames(), running, vlans, a.rules())
	a.logOnce("notes", "%s", strings.Join(plan.Notes, "\n"))
	if plan.Empty() {
		a.log.Printf("config %s: the switch has it", version)
		a.matched()
		a.markApplied(version)
		return
	}
	what := "  " + strings.Join(plan.Words, "\n  ")
	held := !a.w.note.Matched && a.set.FirstPush != "apply"
	switch {
	case len(plan.Refused) > 0:
		a.logOnce("plan", "config %s: NOT APPLIED, nothing was changed: %s", version, strings.Join(plan.Refused, "; "))
	case a.set.Mode == ModeDryRun:
		a.logOnce("plan", "config %s: dry run, nothing was changed. The switch differs:\n%s\nIt would be sent:\n  %s", version, what,
			strings.Join(plan.Commands, "\n  "))
	case held:
		a.logOnce("plan", "config %s: HELD, nothing was changed. After an adoption UniFi sends its own defaults, so the first config must match the "+
			"switch. Change these in UniFi, or on the switch (or set first_push = apply to overwrite the switch):\n%s", version, what)
	default:
		a.logOnce("plan", "")
		a.log.Printf("config %s: applying:\n%s", version, what)
		a.apply(ctx, version, text, plan, running)
	}
}

func (a *Agent) apply(ctx context.Context, version, text string, plan Plan, before map[string]PortConfig) {
	u := &undo{Version: version, Ports: plan.Ports, VLANs: plan.VLANs, Before: map[string]PortConfig{}}
	for _, p := range plan.Ports {
		u.Before[p] = before[p]
	}
	if err := a.writeJSON(undoFile, u); err != nil { // without it a crash would leave the change for good
		a.log.Printf("config %s: NOT APPLIED, nothing was changed: %v", version, err)
		return
	}
	a.w.change = u
	err := a.conf.Configure(ctx, plan.Commands)
	if err == nil {
		var running map[string]PortConfig
		var vlans map[int]bool
		if running, vlans, err = a.readConfig(ctx); err == nil {
			rest := MakePlan(text, a.ports, a.fullNames(), running, vlans, a.rules())
			if !rest.Empty() {
				err = fmt.Errorf("the switch did not take: %s", strings.Join(rest.Words, "; "))
			}
		}
	}
	if err != nil {
		a.log.Printf("config %s: FAILED (%v): undoing it", version, err)
		a.w.undoing = true
		a.takeBack(ctx)
		return
	}
	a.w.settleAt = a.now().Add(settle)
	a.w.deadline = a.now().Add(time.Duration(a.set.Rollback) * time.Second)
}

// takeBack undoes the change that waits. It is tried again before every inform until the switch has its old lines.
func (a *Agent) takeBack(ctx context.Context) {
	u := a.w.change
	a.w.undoing, a.w.refused = true, u.Version
	const descr = "description "
	var running map[string]PortConfig
	different := func() ([]string, error) {
		now, vlans, err := a.readConfig(ctx)
		if err != nil {
			return nil, err
		}
		running = now
		made := slices.DeleteFunc(slices.Clone(u.VLANs), func(v int) bool { return !vlans[v] })
		return undoCommands(u.Before, running, u.Ports, a.fullNames(), made), nil
	}
	lines, err := different()
	if err == nil && len(lines) > 0 {
		if err = a.conf.Configure(ctx, lines); err == nil {
			if lines, err = different(); err == nil && len(lines) > 0 {
				err = fmt.Errorf("still different: %s", strings.Join(lines, "; "))
			}
		}
	}
	if err != nil {
		a.logOnce("undo", "config %s: NOT UNDONE YET (%v). It is tried again. A reload of the switch brings back the saved config", u.Version, err)
		return
	}
	if err := os.Remove(filepath.Join(a.set.StateDir, undoFile)); err != nil && !errors.Is(err, fs.ErrNotExist) {
		a.logOnce("undo", "STATE NOT SAVED (%v)", err)
		return
	}
	a.logOnce("undo", "")
	for _, p := range u.Ports {
		was, is := u.Before[p].Lines[descr], running[p].Lines[descr]
		if !slices.Equal(was, is) && !slices.Equal(was, sendable(was)) && slices.Equal(is, sendable(was)) {
			a.log.Printf("%s: its description from before was %q. It came back without the characters that this agent may not send", p, strings.Join(was, ""))
		}
	}
	a.log.Printf("config %s: undone, the switch has its settings from before. It is not tried again until UniFi sends another", u.Version)
	a.w.change, a.w.undoing = nil, false
}

// confirm keeps a change: the controller answered after it was made.
func (a *Agent) confirm(ctx context.Context) {
	u := a.w.change
	if err := os.Remove(filepath.Join(a.set.StateDir, undoFile)); err != nil {
		a.logOnce("undo", "STATE NOT SAVED (%v)", err)
		return // the deadline undoes it
	}
	a.w.change = nil
	a.matched()
	a.markApplied(u.Version)
	switch {
	case !a.set.Save:
		a.log.Printf("config %s: applied and confirmed; not saved (save = 0)", u.Version)
	default:
		if err := a.conf.Save(ctx); err != nil {
			a.log.Printf("config %s: applied and confirmed, but NOT SAVED (%v): a reload loses it", u.Version, err)
			return
		}
		a.log.Printf("config %s: applied, confirmed and saved", u.Version)
	}
}

func (a *Agent) matched() {
	if !a.w.note.Matched {
		a.w.note.Matched = true
		a.saveNote()
	}
}

func (a *Agent) markApplied(version string) {
	if err := a.session.MarkApplied(version); err != nil {
		a.log.Printf("STATE NOT SAVED (%v)", err)
	}
}

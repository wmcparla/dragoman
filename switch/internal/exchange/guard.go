package exchange

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"oddparts.dev/unifi-emu/inform"
)

// MarkFile keeps the replay mark, so an answer recorded before a restart is not taken after it.
const MarkFile = "answered.json"

// replayMark is the newest answer taken on an adopted key.
type replayMark struct {
	Key  string `json:"key"`  // which key it is for (keyID): a new adoption starts again
	Time int64  `json:"time"` // its server_time_in_utc, milliseconds

	config [sha256.Size]byte // the last setparam taken, without its time
}

// clockLead is how far a controller's clock may be from the switch's to be taken for right.
const clockLead = 5 * time.Minute

// Guard refuses answers that were played back.
type Guard struct {
	Dir    string // where the mark is kept
	Now    func() time.Time
	Synced func() bool // whether the clock was set from the network
	Log    func(format string, args ...any)
	Once   func(kind, format string, args ...any) // logs a message of a kind when it differs from the last; "" clears it
	mark   replayMark
}

// Load reads the mark an earlier run left.
func (g *Guard) Load() (err error) {
	g.mark, err = loadMark(g.Dir)
	return err
}

// keyID names a key without giving it away.
func keyID(key string) string {
	sum := sha256.Sum256([]byte(key))
	return hex.EncodeToString(sum[:8])
}

// loadMark reads the mark. A file that does not decode is an error, as for the state: starting without it would let old
// answers in.
func loadMark(dir string) (replayMark, error) {
	path := filepath.Join(dir, MarkFile)
	var m replayMark
	b, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return m, nil
	}
	if err == nil {
		err = json.Unmarshal(b, &m)
	}
	if err != nil {
		return m, fmt.Errorf("%s: %v; fix or delete it (deleting it lets recorded answers be played back once)", path, err)
	}
	return m, nil
}

// ClockSynced says whether the kernel's clock has been set from a time server. A switch has no clock of its own: until
// then it shows some time in the past.
func ClockSynced() bool {
	const timeError = 5 // TIME_ERROR: not synchronised
	var t syscall.Timex
	state, err := syscall.Adjtimex(&t)
	return err == nil && state != timeError
}

// Replayed says why an answer on an adopted key is one the agent has had before, or "": every answer but a noop carries
// the controller's clock, and only a newer one is taken. The mark is saved before the answer is acted on, or a recorded
// Restart would work again after each restart it causes.
//
// A controller whose clock was once far in the future would never be heard again. An older answer is therefore taken when
// the mark is ahead of the switch's clock and the answer is not, but only once that clock is known to be right.
func (g *Guard) Replayed(plain []byte, key string) string {
	if key == inform.DefaultKey {
		return ""
	}
	var r struct {
		Type string      `json:"_type"`
		Time json.Number `json:"server_time_in_utc"`
	}
	if json.Unmarshal(plain, &r) != nil || r.Type == "noop" {
		return ""
	}
	last := g.mark
	if last.Key != keyID(key) {
		last = replayMark{Key: keyID(key)}
	}
	sent, err := r.Time.Int64()
	if err != nil {
		if last.Time != 0 {
			return fmt.Sprintf("%q answer without the controller's time", r.Type)
		}
		return ""
	}
	if sent <= last.Time {
		now, lead := g.Now().UnixMilli(), clockLead.Milliseconds()
		if last.Time <= now+lead || sent > now+lead || sent < now-lead || !g.Synced() {
			return fmt.Sprintf("%q answer not newer than the last one (played back?)", r.Type)
		}
		g.Log("the controller's clock went back to %s: taken as set right", time.UnixMilli(sent).Format(time.DateTime))
	}
	next := replayMark{Key: last.Key, Time: sent}
	// A config the switch refuses comes back with every answer. One that differs only in its time changes nothing, now or
	// played back, so it is not worth a write to flash.
	if r.Type == "setparam" {
		next.config = configSum(plain)
	}
	same := r.Type == "setparam" && next.config == last.config && sent > last.Time
	g.mark = next
	if same {
		return ""
	}
	b, _ := json.Marshal(next)
	if err := WriteFile(filepath.Join(g.Dir, MarkFile), append(b, '\n'), 0o600); err != nil {
		g.Once("mark", "REPLAY MARK NOT SAVED (%v): after a restart this answer could be played back", err)
	} else {
		g.Once("mark", "")
	}
	return ""
}

// configSum is a setparam without its time.
func configSum(plain []byte) [sha256.Size]byte {
	var m map[string]json.RawMessage
	_ = json.Unmarshal(plain, &m) // it decoded before
	delete(m, "server_time_in_utc")
	b, _ := json.Marshal(m) // keys sorted
	return sha256.Sum256(b)
}

// Unproven names the type of an answer on the default key that is not to be acted on, or is "". That key is public, so
// such an answer proves nothing about its sender, and the only one a controller sends on it, besides a noop, is the
// setparam whose mgmt_cfg gives the device its key (docs/protocol.md, "Over inform").
func Unproven(plain []byte, key string) string {
	if key != inform.DefaultKey {
		return ""
	}
	var r struct {
		Type string `json:"_type"`
		Mgmt string `json:"mgmt_cfg"`
	}
	if json.Unmarshal(plain, &r) != nil || r.Type == "noop" {
		return "" // the Session says what is wrong with one that does not decode
	}
	if r.Type == "setparam" {
		given := "" // the last one counts, as in the Session
		for line := range strings.Lines(r.Mgmt) {
			if v, ok := strings.CutPrefix(strings.TrimSpace(line), "authkey="); ok {
				given = v
			}
		}
		if given != "" && given != inform.DefaultKey {
			return ""
		}
	}
	return fmt.Sprintf("%q", r.Type)
}

// IsSetparam says whether an answer is a setparam. On the default key, past Unproven, that is an adoption.
func IsSetparam(plain []byte) bool {
	var r struct {
		Type string `json:"_type"`
	}
	return json.Unmarshal(plain, &r) == nil && r.Type == "setparam"
}

// BadKey says what is wrong with the key an answer gives the device, or "": one that cannot be used would be saved, and
// the agent could neither inform nor start again.
func BadKey(plain []byte, key string) string {
	var r struct {
		Cmd  string `json:"cmd"`
		Key  string `json:"key"`
		Mgmt string `json:"mgmt_cfg"`
	}
	if json.Unmarshal(plain, &r) != nil {
		return ""
	}
	given := ""
	if r.Cmd == "set-adopt" || r.Cmd == "adopt" {
		given = r.Key
	} else if key == inform.DefaultKey { // the only time one in mgmt_cfg is taken
		for line := range strings.Lines(r.Mgmt) {
			if v, ok := strings.CutPrefix(strings.TrimSpace(line), "authkey="); ok {
				given = v
			}
		}
	}
	if given == "" {
		return ""
	}
	if _, err := inform.ParseKey(given); err != nil {
		return fmt.Sprintf("%d characters, not 32 hex digits", len(given))
	}
	return ""
}

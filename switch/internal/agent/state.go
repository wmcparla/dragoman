package agent

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"

	"oddparts.dev/unifi-emu/inform"
)

// The files the agent keeps in its state directory (on flash: each is written only when it changes).
const (
	stateFile   = "state.json"    // the Session's state: the inform key, cfgversion, the applied config
	journalFile = "rollback.json" // while a config is on probation: /etc/config/network from before it
)

// LoadState reads the saved Session state. A missing file is a device that was never adopted (nil, no error). A
// file that does not decode is an error: starting fresh would quietly drop an adoption.
func LoadState(dir string) (*inform.SessionState, error) {
	path := filepath.Join(dir, stateFile)
	b, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var st inform.SessionState
	if err := json.Unmarshal(b, &st); err != nil {
		return nil, fmt.Errorf("%s: %v; fix or delete it (deleting it forgets the adoption)", path, err)
	}
	if _, err := inform.ParseKey(st.Key); st.Key != "" && err != nil {
		return nil, fmt.Errorf("%s: %v; fix or delete it (deleting it forgets the adoption)", path, err)
	}
	return &st, nil
}

// SaveState is the Session's OnChange: the state, written whole. The Session calls it only when the state changed.
func SaveState(dir string) func(inform.SessionState) error {
	return func(st inform.SessionState) error {
		b, err := json.MarshalIndent(st, "", "  ")
		if err != nil {
			return err
		}
		return writeFile(filepath.Join(dir, stateFile), append(b, '\n'), 0o600)
	}
}

// writeFile writes through a temporary file in the same directory and a rename, so a reader, or a start after a
// power cut, sees the old file or the new one and never part of either.
func writeFile(path string, b []byte, mode fs.FileMode) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".*")
	if err != nil {
		return err
	}
	defer func() { _ = os.Remove(tmp.Name()) }() // a no-op once renamed
	if err := tmp.Chmod(mode); err != nil {
		_ = tmp.Close()
		return err
	}
	if _, err := tmp.Write(b); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}

// journal is a config on probation: the version applied ("" for a re-apply after drift) and the network config
// (and the others it changed) from before it, restored if the controller cannot be reached in time.
type journal struct {
	CfgVersion string `json:"cfgversion"`
	Network    string `json:"network"`
	// Others is the other configs the apply changed (routing), by name.
	Others map[string]string `json:"others,omitempty"`
	// Halfway is set while ports move into an aggregation (moveIn): the network config in place is neither the old nor the
	// new one, so a start that finds it rolls back at once.
	Halfway bool `json:"halfway,omitempty"`
}

func loadJournal(dir string) (*journal, error) {
	b, err := os.ReadFile(filepath.Join(dir, journalFile))
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var j journal
	if err := json.Unmarshal(b, &j); err != nil {
		return nil, fmt.Errorf("%s: %v", filepath.Join(dir, journalFile), err)
	}
	return &j, nil
}

func saveJournal(dir string, j journal) error {
	b, err := json.Marshal(j)
	if err != nil {
		return err
	}
	return writeFile(filepath.Join(dir, journalFile), b, 0o600)
}

func removeJournal(dir string) error {
	err := os.Remove(filepath.Join(dir, journalFile))
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	return err
}

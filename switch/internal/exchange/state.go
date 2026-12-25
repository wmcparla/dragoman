package exchange

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"

	"oddparts.dev/unifi-emu/inform"
)

// StateFile is the Session's state in the state directory: the inform key, cfgversion, the applied config. It is on
// flash, so it is written only when it changes.
const StateFile = "state.json"

// LoadState reads the saved Session state. A missing file is a device that was never adopted (nil, no error). A
// file that does not decode is an error: starting fresh would quietly drop an adoption.
func LoadState(dir string) (*inform.SessionState, error) {
	path := filepath.Join(dir, StateFile)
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
		return WriteFile(filepath.Join(dir, StateFile), append(b, '\n'), 0o600)
	}
}

// WriteFile writes through a temporary file in the same directory and a rename, so a reader, or a start after a
// power cut, sees the old file or the new one and never part of either.
func WriteFile(path string, b []byte, mode fs.FileMode) error {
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

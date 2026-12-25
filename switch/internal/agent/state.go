package agent

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"

	"github.com/wmcparla/dragoman/switch/internal/exchange"
)

// journalFile is kept in the state directory while a config is on probation: /etc/config/network from before it.
const journalFile = "rollback.json"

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
	return exchange.WriteFile(filepath.Join(dir, journalFile), b, 0o600)
}

func removeJournal(dir string) error {
	err := os.Remove(filepath.Join(dir, journalFile))
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	return err
}

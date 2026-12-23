package agent

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"time"
)

// Host is what the agent changes on the switch. OpenWrt is the real one; tests use a model.
type Host interface {
	ShowNetwork() (string, error) // uci -q show network
	Batch(batch string) error     // uci batch, the lines on stdin (changes are staged, not yet committed)
	Commit() error                // uci commit network
	Revert() error                // uci revert network: drops what is staged
	ReloadNetwork() error         // /etc/init.d/network reload, in a session of its own
	ReadNetwork() ([]byte, error) // /etc/config/network
	WriteNetwork(text []byte) error
	TC(args ...string) error             // tc, for what netifd cannot express (openwrt.TCRules)
	SetAlias(netdev, alias string) error // /sys/class/net/<netdev>/ifalias
	Reboot() error
}

// OpenWrt runs uci and the init scripts.
type OpenWrt struct {
	NetworkFile string // /etc/config/network
}

func run(stdin string, name string, args ...string) (string, error) {
	cmd := exec.Command(name, args...)
	cmd.Stdin = strings.NewReader(stdin)
	var out, errOut bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &errOut
	if err := cmd.Run(); err != nil {
		return out.String(), fmt.Errorf("%s %s: %v: %s", name, strings.Join(args, " "), err, strings.TrimSpace(errOut.String()))
	}
	return out.String(), nil
}

func (OpenWrt) ShowNetwork() (string, error) { return run("", "uci", "-q", "show", "network") }

// Ubus calls a ubus method that needs no session and returns its answer (poe.Ubus).
func (OpenWrt) Ubus(object, method, message string) (string, error) {
	args := []string{"-t", "5", "call", object, method}
	if message != "" {
		args = append(args, message)
	}
	return run("", "ubus", args...)
}

func (OpenWrt) SetAlias(netdev, alias string) error {
	return os.WriteFile("/sys/class/net/"+netdev+"/ifalias", []byte(alias+"\n"), 0o644)
}

func (OpenWrt) TC(args ...string) error {
	_, err := run("", "tc", args...)
	return err
}

// TCShow is a tc command that only reads.
func (OpenWrt) TCShow(args ...string) (string, error) { return run("", "tc", args...) }

// SetIsolated sets a bridge port's isolated flag, for the moment a test of it takes (package detect).
func (OpenWrt) SetIsolated(netdev string, on bool) error {
	text := "0"
	if on {
		text = "1"
	}
	return os.WriteFile("/sys/class/net/"+netdev+"/brport/isolated", []byte(text), 0o644)
}

func (OpenWrt) Batch(batch string) error {
	_, err := run(batch, "uci", "batch")
	return err
}

func (OpenWrt) Commit() error {
	_, err := run("", "uci", "commit", "network")
	return err
}

func (OpenWrt) Revert() error {
	_, err := run("", "uci", "revert", "network")
	return err
}

// reloadWait is how long the agent waits for the reload script before it goes on without it.
const reloadWait = 60 * time.Second

// ReloadNetwork runs the network reload in a session of its own, so whatever the reload does to the agent's
// process group cannot stop it, and waits for it at most reloadWait. netifd applies the change after the script has
// returned; the agent's probation (rollback) covers that.
func (OpenWrt) ReloadNetwork() error {
	cmd := exec.Command("/etc/init.d/network", "reload")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case err := <-done:
		return err
	case <-time.After(reloadWait):
		return fmt.Errorf("network reload still running after %s; not waiting for it", reloadWait)
	}
}

func (h OpenWrt) ReadNetwork() ([]byte, error) { return os.ReadFile(h.NetworkFile) }

// WriteNetwork replaces the file whole, keeping its mode.
func (h OpenWrt) WriteNetwork(text []byte) error {
	mode := os.FileMode(0o644)
	if fi, err := os.Stat(h.NetworkFile); err == nil {
		mode = fi.Mode().Perm()
	}
	return writeFile(h.NetworkFile, text, mode)
}

func (OpenWrt) Reboot() error {
	_, err := run("", "reboot")
	return err
}

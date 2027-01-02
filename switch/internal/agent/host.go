package agent

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/bridge"
	"github.com/wmcparla/dragoman/switch/internal/exchange"
	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// Host is what the agent changes on the switch. OpenWrt is the real one; tests use a model.
type Host interface {
	ShowNetwork() (string, error)                   // uci -q show network
	Batch(batch string) error                       // uci batch, the lines on stdin (changes are staged, not yet committed)
	Commit() error                                  // uci commit network
	Revert() error                                  // uci revert network: drops what is staged
	Staged() (bool, error)                          // whether uci has network changes that are not committed
	ReloadNetwork() error                           // /etc/init.d/network reload, in a session of its own
	HostRoutes() (map[bridge.HostRoute]bool, error) // the agent's own, and whether the chip has them
	SetHostRoute(r bridge.HostRoute, on bool) error
	RestartNetwork() error        // the same with restart, which takes every port down
	ReadNetwork() ([]byte, error) // /etc/config/network
	WriteNetwork(text []byte) error
	TCShow(args ...string) (string, error)
	TC(args ...string) error             // tc, for what netifd cannot express (openwrt.TCRules)
	NFT(script string) error             // nft -f, all of it or nothing
	HasTable(name string) bool           // whether the netdev table is loaded
	SetAlias(netdev, alias string) error // /sys/class/net/<netdev>/ifalias
	Reboot() error
	SetEdge(netdev, edge string) error      // ustpd's edge setting: auto, enabled, disabled, or openwrt.STPOff
	SetLocked(netdev string, on bool) error // the bridge port's lock (port security), and its static addresses
	Locked() (map[string]bool, error)
	AddStatic(netdev, mac string, vlan int) error
	DelStatic(netdev, mac string, vlan int) error
	Where(netdev, mac string, vlan int) (string, error) // the port that has the address, "" for none
	Unpin(netdev, mac string, vlan int) error           // the address's entry ages out, as a learned one does
	ConfigHost
}

// OpenWrt runs uci and the init scripts.
type OpenWrt struct {
	bridge.Netlink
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

func (OpenWrt) NFT(script string) error {
	_, err := run(script, "nft", "-f", "-")
	return err
}

func (OpenWrt) HasTable(name string) bool {
	_, err := run("", "nft", "-t", "list", "table", "netdev", name)
	return err == nil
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

// TakesEdge says whether ustpd is the patched one (switch/openwrt/patches).
func (OpenWrt) TakesEdge() bool {
	out, err := run("", "ubus", "-v", "list", "ustp")
	return err == nil && strings.Contains(out, `"port_config"`)
}

// TakesPortSTP says whether ustpd can have spanning tree off on one port (the second patch there).
func (OpenWrt) TakesPortSTP() bool {
	out, err := run("", "ubus", "-v", "list", "ustp")
	_, method, ok := strings.Cut(out, `"port_config"`)
	method, _, _ = strings.Cut(method, "\n")
	return err == nil && ok && strings.Contains(method, `"stp"`)
}

func (OpenWrt) SetEdge(netdev, edge string) error {
	stp := edge != openwrt.STPOff
	if !stp {
		edge = "enabled"
	}
	_, err := run("", "ubus", "call", "ustp", "port_config", fmt.Sprintf(`{"name":%q,"edge":%q,"stp":%t}`, netdev, edge, stp))
	return err
}

// SetAuthorized tells netifd whether a port with `option auth '1'` may have its VLANs. Netifd takes them again when the link
// goes down, and does not give them after a boot.
func (OpenWrt) SetAuthorized(netdev string, on bool) error {
	_, err := run("", "ubus", "-t", "5", "call", "network.device", "set_state", fmt.Sprintf(`{"name":%q,"auth_status":%t}`, netdev, on))
	return err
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

func (OpenWrt) Staged() (bool, error) {
	out, err := run("", "uci", "-q", "changes", "network")
	return strings.TrimSpace(out) != "", err
}

// reloadWait is how long the agent waits for the reload script before it goes on without it.
const reloadWait = 60 * time.Second

// ReloadNetwork runs the network reload in a session of its own, so whatever the reload does to the agent's
// process group cannot stop it, and waits for it at most reloadWait. netifd applies the change after the script has
// returned; the agent's probation (rollback) covers that.
func (OpenWrt) ReloadNetwork() error {
	return startAlone(exec.Command("/etc/init.d/network", "reload"), "network reload")
}

func (OpenWrt) RestartNetwork() error {
	return startAlone(exec.Command("/etc/init.d/network", "restart"), "network restart")
}

func startAlone(cmd *exec.Cmd, name string) error {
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
		return fmt.Errorf("%s still running after %s; not waiting for it", name, reloadWait)
	}
}

func (h OpenWrt) ReadNetwork() ([]byte, error) { return os.ReadFile(h.NetworkFile) }

// WriteNetwork replaces the file whole, keeping its mode.
func (h OpenWrt) WriteNetwork(text []byte) error {
	mode := os.FileMode(0o644)
	if fi, err := os.Stat(h.NetworkFile); err == nil {
		mode = fi.Mode().Perm()
	}
	return exchange.WriteFile(h.NetworkFile, text, mode)
}

func (OpenWrt) Reboot() error {
	_, err := run("", "reboot")
	return err
}

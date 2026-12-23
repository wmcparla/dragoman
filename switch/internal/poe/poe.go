// Package poe reads and switches Power over Ethernet through what OpenWrt has for it (docs/switch.md, "PoE"): the
// realtek-poe daemon, or the kernel's PSE drivers as netifd shows them. Both are read with the ubus command.
package poe

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"syscall"

	"oddparts.dev/unifi-emu/catalog/capbits"
)

// Port is one port's PoE.
type Port struct {
	On         bool // switched on: it gives power to a device that asks for it
	Known      bool // On was read; false when the PoE controller has not said yet
	Delivering bool // a device is drawing power
	Class      int  // the device's class; -1 when not told
	Watts      float64
	Caps       int // capbits.PoECap*
}

// Status is the switch's PoE.
type Status struct {
	Budget float64 // watts; 0 when not known
	Ports  map[string]Port
}

// Ubus runs `ubus call <object> <method> [<message>]` and returns what it prints.
type Ubus func(object, method, message string) (string, error)

// Source is one way to PoE.
type Source interface {
	Name() string
	Read() (Status, error)
	// Set switches a port's power on or off now. It says nothing about the next boot.
	Set(netdev string, on bool) error
	// InNetwork says whether the port's setting is an option of its device section in /etc/config/network, `pse`.
	InNetwork() bool
}

// Find is the switch's PoE, or nil. The daemon comes first: a switch it runs on has no kernel driver for the same chips.
func Find(ubus Ubus) Source {
	for _, s := range []Source{Daemon{ubus}, Kernel{Ubus: ubus}} {
		if st, err := s.Read(); err == nil && len(st.Ports) > 0 {
			return s
		}
	}
	return nil
}

// Daemon is OpenWrt's realtek-poe 1.3.2 (github.com/Hurricos/realtek-poe): `ubus call poe info` and `poe manage`.
type Daemon struct{ Ubus Ubus }

func (Daemon) Name() string    { return "realtek-poe" }
func (Daemon) InNetwork() bool { return false }

func (d Daemon) Read() (Status, error) {
	text, err := d.Ubus("poe", "info", "")
	if err != nil {
		return Status{}, err
	}
	var info struct {
		Budget float64 `json:"budget"`
		Ports  map[string]struct {
			Mode        string  `json:"mode"`
			Status      string  `json:"status"`
			Consumption float64 `json:"consumption"` // left out when 0
		} `json:"ports"`
	}
	if err := json.Unmarshal([]byte(text), &info); err != nil {
		return Status{}, fmt.Errorf("poe info: %w", err)
	}
	st := Status{Budget: info.Budget, Ports: map[string]Port{}}
	for dev, p := range info.Ports {
		caps := capbits.PoECap8023AF
		if p.Mode != "PoE" { // "PoE+", "pre-PoE+", "Legacy", or not read yet
			caps |= capbits.PoECap8023AT
		}
		// The status is "unknown" until the daemon has heard from the PoE controller. A fault, or a device waiting for
		// power, is a port that is on.
		st.Ports[dev] = Port{On: p.Status != "Disabled", Known: p.Status != "" && p.Status != "unknown",
			Delivering: p.Status == "Delivering power", Class: -1, Watts: p.Consumption, Caps: caps}
	}
	return st, nil
}

// Set asks the daemon. It answers success for a port its own settings switch off (/etc/config/poe, enable '0') and does
// nothing, so only a later Read shows whether it did it.
func (d Daemon) Set(netdev string, on bool) error {
	msg, _ := json.Marshal(map[string]any{"port": netdev, "enable": on})
	_, err := d.Ubus("poe", "manage", string(msg))
	return err
}

// Kernel is a PSE driver of the kernel (realtek-pse-mcu and others), read from netifd's device status. That netifd shows
// the port's `pse` is also the sign that it takes the `pse` option.
type Kernel struct {
	Ubus Ubus
	// SetPSE switches a port; nil asks the kernel (ETHTOOL_MSG_PSE_SET). Tests set it.
	SetPSE func(netdev string, on bool) error
}

func (Kernel) Name() string    { return "kernel PSE driver" }
func (Kernel) InNetwork() bool { return true }

func (k Kernel) Read() (Status, error) {
	text, err := k.Ubus("network.device", "status", "")
	if err != nil {
		return Status{}, err
	}
	var devices map[string]struct {
		PSE *struct {
			Admin  string `json:"c33-admin-state"`
			Status string `json:"c33-power-status"`
			Class  int    `json:"c33-power-class"`  // left out when 0
			Actual int    `json:"c33-actual-power"` // mW
			Limit  int    `json:"c33-available-power-limit"`
		} `json:"pse"`
	}
	if err := json.Unmarshal([]byte(text), &devices); err != nil {
		return Status{}, fmt.Errorf("network.device status: %w", err)
	}
	st := Status{Ports: map[string]Port{}}
	for dev, d := range devices {
		if d.PSE == nil || d.PSE.Admin == "" {
			continue // no PoE, or power over a single pair (PoDL), which UniFi does not have
		}
		p := Port{On: d.PSE.Admin == "enabled", Known: d.PSE.Admin != "unknown", Delivering: d.PSE.Status == "delivering",
			Class: -1, Watts: float64(d.PSE.Actual) / 1000, Caps: capbits.PoECap8023AF}
		if p.Delivering {
			p.Class = d.PSE.Class
		}
		// What the port may give at most says which standard it is good for.
		for _, c := range []struct{ above, bit int }{{15400, capbits.PoECap8023AT}, {30000, capbits.PoECap8023BTType3},
			{60000, capbits.PoECap8023BTType4}} {
			if d.PSE.Limit > c.above {
				p.Caps |= c.bit
			}
		}
		st.Ports[dev] = p
	}
	return st, nil
}

func (k Kernel) Set(netdev string, on bool) error {
	if k.SetPSE != nil {
		return k.SetPSE(netdev, on)
	}
	return setPSE(netdev, on)
}

// Generic netlink and ethtool numbers (linux/genetlink.h, linux/ethtool_netlink.h).
const (
	genlIDCtrl          = 16
	ctrlCmdGetFamily    = 3
	ctrlAttrFamilyID    = 1
	ctrlAttrFamilyName  = 2
	msgPSESet           = 37
	attrPSEHeader       = 1
	attrC33AdminControl = 6
	attrHeaderDevName   = 2
	adminDisabled       = 2
	adminEnabled        = 3
	nlaNested           = 0x8000
	genlHeaderLen       = 4
)

// setPSE is `ethtool --set-pse <netdev> c33-pse-admin-control enable|disable`.
func setPSE(netdev string, on bool) error {
	fd, err := syscall.Socket(syscall.AF_NETLINK, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, syscall.NETLINK_GENERIC)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	if err := syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 5}); err != nil {
		return err
	}
	answer, err := request(fd, genlIDCtrl, ctrlCmdGetFamily, attr(ctrlAttrFamilyName, []byte("ethtool\x00")))
	if err != nil {
		return fmt.Errorf("ethtool netlink family: %w", err)
	}
	id := find(answer, ctrlAttrFamilyID)
	if len(id) < 2 {
		return errors.New("ethtool netlink family: no id")
	}
	_, err = request(fd, binary.NativeEndian.Uint16(id), msgPSESet, pseSetAttrs(netdev, on))
	return err
}

// pseSetAttrs is the attributes of ETHTOOL_MSG_PSE_SET.
func pseSetAttrs(netdev string, on bool) []byte {
	state := make([]byte, 4)
	binary.NativeEndian.PutUint32(state, map[bool]uint32{false: adminDisabled, true: adminEnabled}[on])
	return append(attr(attrPSEHeader|nlaNested, attr(attrHeaderDevName, append([]byte(netdev), 0))),
		attr(attrC33AdminControl, state)...)
}

// attr is one netlink attribute, padded.
func attr(kind uint16, value []byte) []byte {
	b := make([]byte, 4, 4+len(value)+3)
	binary.NativeEndian.PutUint16(b[0:], uint16(4+len(value)))
	binary.NativeEndian.PutUint16(b[2:], kind)
	b = append(b, value...)
	for len(b)%4 != 0 {
		b = append(b, 0)
	}
	return b
}

// find is the value of the first attribute of a kind.
func find(attrs []byte, kind uint16) []byte {
	for len(attrs) >= 4 {
		l := int(binary.NativeEndian.Uint16(attrs))
		if l < 4 || l > len(attrs) {
			return nil
		}
		if binary.NativeEndian.Uint16(attrs[2:]) == kind {
			return attrs[4:l]
		}
		attrs = attrs[min((l+3)&^3, len(attrs)):]
	}
	return nil
}

// request sends one generic netlink request and returns the attributes of the answer, after the acknowledgement.
func request(fd int, family uint16, cmd uint8, attrs []byte) ([]byte, error) {
	msg := make([]byte, syscall.NLMSG_HDRLEN+genlHeaderLen, syscall.NLMSG_HDRLEN+genlHeaderLen+len(attrs))
	msg[syscall.NLMSG_HDRLEN], msg[syscall.NLMSG_HDRLEN+1] = cmd, 1
	msg = append(msg, attrs...)
	binary.NativeEndian.PutUint32(msg[0:], uint32(len(msg)))
	binary.NativeEndian.PutUint16(msg[4:], family)
	binary.NativeEndian.PutUint16(msg[6:], syscall.NLM_F_REQUEST|syscall.NLM_F_ACK)
	binary.NativeEndian.PutUint32(msg[8:], 1)
	if err := syscall.Sendto(fd, msg, 0, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK}); err != nil {
		return nil, err
	}
	var out []byte
	buf := make([]byte, 16<<10)
	for {
		n, _, err := syscall.Recvfrom(fd, buf, 0)
		if err != nil {
			return nil, err
		}
		msgs, err := syscall.ParseNetlinkMessage(buf[:n])
		if err != nil {
			return nil, err
		}
		for _, m := range msgs {
			switch {
			case m.Header.Type == syscall.NLMSG_ERROR && len(m.Data) >= 4:
				if e := int32(binary.NativeEndian.Uint32(m.Data)); e != 0 {
					return nil, syscall.Errno(-e)
				}
				return out, nil
			case m.Header.Type == family && len(m.Data) >= genlHeaderLen:
				out = append([]byte(nil), m.Data[genlHeaderLen:]...)
			}
		}
	}
}

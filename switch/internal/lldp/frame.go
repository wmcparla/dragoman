// Package lldp sends the switch's LLDP frames on its ports and keeps the neighbours heard on them (IEEE 802.1AB),
// for the inform's lldp_table (docs/switch.md, "LLDP").
package lldp

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"net"
	"strings"
	"unicode/utf8"
)

// EtherType and the nearest-bridge group address LLDP frames go to.
const EtherType = 0x88cc

var Multicast = net.HardwareAddr{0x01, 0x80, 0xc2, 0x00, 0x00, 0x0e}

// TLV types and subtypes used here.
const (
	tlvEnd         = 0
	tlvChassisID   = 1
	tlvPortID      = 2
	tlvTTL         = 3
	tlvPortDescr   = 4
	tlvSystemName  = 5
	tlvSystemDescr = 6
	tlvSystemCaps  = 7
	tlvOrg         = 127

	chassisMAC = 4
	portMAC    = 3
	portLocal  = 7

	capBridge = 0x0004

	// LLDP-MED (ANSI/TIA-1057)
	medCaps       = 1
	medPolicy     = 2
	medConnectors = 4      // device type: network connectivity
	medCapCaps    = 0x0001 // capabilities bits: LLDP-MED capabilities, network policy
	medCapPolicy  = 0x0002
	medVoice      = 1  // application type
	voicePriority = 5  // 802.1p, the usual class for voice
	voiceDSCP     = 46 // EF
	medPolicyTag  = 1 << 22
	medVLANShift  = 9
	medPrioShift  = 6
)

var medOUI = []byte{0x00, 0x12, 0xbb}

// MED is what a port tells an LLDP-MED endpoint (a phone).
type MED struct {
	VoiceVLAN int // tagged; 0 for none
}

// Local is what this switch says about itself.
type Local struct {
	MAC         net.HardwareAddr // the chassis ID and the frames' source
	SystemName  string
	SystemDescr string
}

// Encode is one LLDP frame, Ethernet header included, for the port named portID ("Port 24"). It carries what a
// UniFi switch sends: chassis ID (MAC), port ID (locally assigned, the port's name), TTL, port description (the
// same name), system name, system description and the bridge capability. A TTL of 0 tells neighbours to forget it.
// With med, the LLDP-MED capabilities and, for a voice VLAN, its network policy are added.
func Encode(l Local, portID string, ttl uint16, med *MED) []byte {
	b := make([]byte, 0, 128)
	b = append(b, Multicast...)
	b = append(b, l.MAC...)
	b = binary.BigEndian.AppendUint16(b, EtherType)
	tlv := func(typ int, v []byte) {
		if len(v) > 511 {
			v = v[:511]
		}
		b = binary.BigEndian.AppendUint16(b, uint16(typ<<9|len(v)))
		b = append(b, v...)
	}
	tlv(tlvChassisID, append([]byte{chassisMAC}, l.MAC...))
	tlv(tlvPortID, append([]byte{portLocal}, portID...))
	tlv(tlvTTL, binary.BigEndian.AppendUint16(nil, ttl))
	tlv(tlvPortDescr, []byte(portID))
	if l.SystemName != "" {
		tlv(tlvSystemName, []byte(l.SystemName))
	}
	if l.SystemDescr != "" {
		tlv(tlvSystemDescr, []byte(l.SystemDescr))
	}
	tlv(tlvSystemCaps, []byte{0, capBridge, 0, capBridge})
	if med != nil {
		org := func(subtype byte, v ...byte) { tlv(tlvOrg, append(append(append([]byte{}, medOUI...), subtype), v...)) }
		caps := byte(medCapCaps)
		if med.VoiceVLAN != 0 {
			caps |= medCapPolicy
		}
		org(medCaps, 0, caps, medConnectors)
		if med.VoiceVLAN != 0 {
			p := uint32(medPolicyTag | med.VoiceVLAN<<medVLANShift | voicePriority<<medPrioShift | voiceDSCP)
			org(medPolicy, medVoice, byte(p>>16), byte(p>>8), byte(p))
		}
	}
	tlv(tlvEnd, nil)
	return b
}

// Neighbour is what one LLDP frame said.
type Neighbour struct {
	ChassisID  string // "aa:bb:cc:dd:ee:ff" when ChassisMAC, else the ID as text
	ChassisMAC bool
	PortID     string // a MAC as "AA:BB:CC:DD:EE:FF", else the ID as text
	PortDescr  string
	SystemName string
	TTL        int  // seconds; 0 is a neighbour saying goodbye
	MED        bool // it speaks LLDP-MED
}

// Decode reads an LLDP frame, Ethernet header included. The chassis ID, port ID and TTL are required.
func Decode(frame []byte) (Neighbour, error) {
	var n Neighbour
	if len(frame) < 14 || binary.BigEndian.Uint16(frame[12:14]) != EtherType {
		return n, errors.New("not an LLDP frame")
	}
	seen := map[int]bool{}
	for p := frame[14:]; len(p) >= 2; {
		h := binary.BigEndian.Uint16(p[0:2])
		typ, l := int(h>>9), int(h&0x1ff)
		if 2+l > len(p) {
			return n, fmt.Errorf("TLV %d runs past the frame", typ)
		}
		v := p[2 : 2+l]
		p = p[2+l:]
		switch typ {
		case tlvEnd:
			p = nil
		case tlvChassisID:
			if l < 2 {
				return n, errors.New("empty chassis ID")
			}
			if v[0] == chassisMAC && l == 7 {
				n.ChassisID, n.ChassisMAC = net.HardwareAddr(v[1:]).String(), true
			} else {
				n.ChassisID = text(v[1:])
			}
		case tlvPortID:
			if l < 2 {
				return n, errors.New("empty port ID")
			}
			if v[0] == portMAC && l == 7 {
				n.PortID = strings.ToUpper(net.HardwareAddr(v[1:]).String())
			} else {
				n.PortID = text(v[1:])
			}
		case tlvTTL:
			if l < 2 {
				return n, errors.New("short TTL")
			}
			n.TTL = int(binary.BigEndian.Uint16(v))
		case tlvPortDescr:
			n.PortDescr = text(v)
		case tlvSystemName:
			n.SystemName = text(v)
		case tlvOrg:
			n.MED = n.MED || bytes.HasPrefix(v, medOUI)
		}
		seen[typ] = true
	}
	if !seen[tlvChassisID] || !seen[tlvPortID] || !seen[tlvTTL] {
		return n, errors.New("no chassis ID, port ID or TTL")
	}
	return n, nil
}

// text is a TLV value as printable text: control characters and invalid UTF-8 become "?", and a value that is
// mostly binary is shown as hex.
func text(v []byte) string {
	bad := 0
	s := strings.Map(func(r rune) rune {
		if r == utf8.RuneError || r < 0x20 || r == 0x7f {
			bad++
			return '?'
		}
		return r
	}, string(v))
	if bad*2 > len(v) {
		return fmt.Sprintf("%x", v)
	}
	return s
}

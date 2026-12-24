package dot1x

import (
	"encoding/binary"
	"fmt"
)

// EAPOL and EAP (IEEE 802.1X-2010, RFC 3748).
const (
	etherType = 0x888e

	eapolEAP    = 0
	eapolStart  = 1
	eapolLogoff = 2

	eapRequest  = 1
	eapResponse = 2
	eapSuccess  = 3
	eapFailure  = 4

	eapIdentity = 1
)

type mac [6]byte

// paeGroup is where frames go that are for whatever is on the port. Bridges do not pass it on.
var paeGroup = mac{0x01, 0x80, 0xc2, 0x00, 0x00, 0x03}

func (m mac) String() string {
	return fmt.Sprintf("%02x:%02x:%02x:%02x:%02x:%02x", m[0], m[1], m[2], m[3], m[4], m[5])
}

// dashed is the form of Calling-Station-Id (RFC 3580).
func (m mac) dashed() string {
	return fmt.Sprintf("%02X-%02X-%02X-%02X-%02X-%02X", m[0], m[1], m[2], m[3], m[4], m[5])
}

// plain is the user name of MAC authentication, as UniFi documents it.
func (m mac) plain() string {
	return fmt.Sprintf("%02X%02X%02X%02X%02X%02X", m[0], m[1], m[2], m[3], m[4], m[5])
}

// station says whether the address can be a host's.
func (m mac) station() bool { return m[0]&1 == 0 && m != (mac{}) }

// eapol is one EAPOL frame: its type and, for an EAP packet, that packet cut to its own length.
type eapol struct {
	Type byte
	EAP  []byte
}

// parseEAPOL reads a whole Ethernet frame. Everything in it comes from a host nobody has authenticated.
func parseEAPOL(f []byte, own mac) (src mac, e eapol, ok bool) {
	if len(f) < 18 || binary.BigEndian.Uint16(f[12:14]) != etherType {
		return src, e, false
	}
	src = mac(f[6:12])
	if dst := mac(f[0:6]); dst != paeGroup && dst != own || !src.station() || src == own {
		return src, e, false
	}
	n := int(binary.BigEndian.Uint16(f[16:18]))
	if n > len(f)-18 {
		return src, e, false
	}
	e.Type = f[15]
	if e.Type != eapolEAP {
		return src, e, e.Type == eapolStart || e.Type == eapolLogoff
	}
	e.EAP = whole(f[18 : 18+n])
	// A host only ever answers: a response, which has a type.
	return src, e, len(e.EAP) >= 5 && len(e.EAP) <= eapMax && e.EAP[0] == eapResponse
}

// whole is an EAP packet cut to the length in its header, or nil if that cannot be.
func whole(b []byte) []byte {
	if len(b) < 4 {
		return nil
	}
	n := int(binary.BigEndian.Uint16(b[2:4]))
	if n < 4 || n > len(b) {
		return nil
	}
	return b[:n]
}

// frame is an EAPOL frame around an EAP packet.
func frame(dst, src mac, eap []byte) []byte {
	b := append(append([]byte{}, dst[:]...), src[:]...)
	b = binary.BigEndian.AppendUint16(b, etherType)
	b = append(b, 2, eapolEAP)
	b = binary.BigEndian.AppendUint16(b, uint16(len(eap)))
	b = append(b, eap...)
	for len(b) < 60 {
		b = append(b, 0)
	}
	return b
}

func identityRequest(id byte) []byte { return []byte{eapRequest, id, 0, 5, eapIdentity} }
func result(code, id byte) []byte    { return []byte{code, id, 0, 4} }

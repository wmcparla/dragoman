package dot1x

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/md5"
	"crypto/rand"
	"crypto/subtle"
	"encoding/binary"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

// RADIUS codes, attributes and sizes (RFC 2865, 2868, 3579).
const (
	accessRequest   = 1
	accessAccept    = 2
	accessReject    = 3
	accessChallenge = 11

	attrUserName          = 1
	attrUserPassword      = 2
	attrNASIPAddress      = 4
	attrNASPort           = 5
	attrServiceType       = 6
	attrFramedMTU         = 12
	attrState             = 24
	attrSessionTimeout    = 27
	attrTerminationAction = 29
	attrCalledStationID   = 30
	attrCallingStationID  = 31
	attrNASIdentifier     = 32
	attrNASPortType       = 61
	attrTunnelType        = 64
	attrTunnelMedium      = 65
	attrEAPMessage        = 79
	attrMessageAuth       = 80
	attrTunnelGroup       = 81
	attrNASPortID         = 87
	attrNASIPv6Address    = 95

	radiusHeader = 20
	radiusMax    = 4096
	eapMax       = 1496 // an EAP packet that fits a frame
)

// request is what an Access-Request asks. EAP and Password exclude each other.
type request struct {
	User        string
	Password    string // MAC authentication: the address again
	EAP         []byte
	State       []byte
	Host        mac
	PortIndex   int
	PortName    string
	CallCheck   bool // Service-Type Call-Check, which says MAC authentication
	OwnMAC      mac
	NASIdentity string
}

// answer is a verified RADIUS answer.
type answer struct {
	Code           byte
	EAP            []byte
	State          []byte
	SessionTimeout time.Duration // 0: none
	Reauthenticate bool          // Termination-Action RADIUS-Request
	VLAN           int           // 0: none
	BadVLAN        bool          // it names a VLAN in a way that cannot be read
	Users          []string      // every User-Name that is not empty, as sent
}

var errAnswer = errors.New("not a valid answer")

// userName is a name from a host or a server as it can be reported, "" if it cannot: one line of printable UTF-8, as long as an attribute can
// be. unicode.IsPrint leaves out control characters and the invisible ones that turn or hide text.
func userName(s string) string {
	if len(s) > 253 || !utf8.ValidString(s) || strings.ContainsFunc(s, func(r rune) bool { return !unicode.IsPrint(r) }) {
		return ""
	}
	return strings.TrimSpace(s)
}

// encode is the Access-Request, and its Request Authenticator. Message-Authenticator is the first attribute, where a
// forged answer cannot use what follows it (Blast-RADIUS, CVE-2024-3596).
func encode(r request, id byte, secret string, local netip.Addr) ([]byte, [16]byte, error) {
	var auth [16]byte
	if _, err := rand.Read(auth[:]); err != nil {
		return nil, auth, err
	}
	b := make([]byte, radiusHeader, 512)
	b[0], b[1] = accessRequest, id
	copy(b[4:20], auth[:])
	add := func(typ byte, v []byte) {
		if len(v) > 0 && len(v) <= 253 {
			b = append(append(b, typ, byte(len(v)+2)), v...)
		}
	}
	num := func(typ byte, n int) { add(typ, binary.BigEndian.AppendUint32(nil, uint32(n))) }
	add(attrMessageAuth, make([]byte, 16))
	add(attrUserName, []byte(r.User))
	if r.EAP == nil {
		add(attrUserPassword, hidePassword(r.Password, secret, auth))
	}
	if local.Is4() {
		add(attrNASIPAddress, local.AsSlice())
	} else if local.Is6() {
		add(attrNASIPv6Address, local.AsSlice())
	}
	add(attrNASIdentifier, []byte(r.NASIdentity))
	num(attrNASPort, r.PortIndex)
	num(attrNASPortType, 15) // Ethernet
	add(attrNASPortID, []byte(r.PortName))
	add(attrCallingStationID, []byte(r.Host.dashed()))
	add(attrCalledStationID, []byte(r.OwnMAC.dashed()))
	if r.CallCheck {
		num(attrServiceType, 10)
	} else {
		num(attrServiceType, 2) // Framed
		num(attrFramedMTU, 1400)
	}
	for v := r.EAP; len(v) > 0; {
		n := min(len(v), 253)
		add(attrEAPMessage, v[:n])
		v = v[n:]
	}
	add(attrState, r.State)
	if len(b) > radiusMax {
		return nil, auth, fmt.Errorf("request of %d bytes too long", len(b))
	}
	binary.BigEndian.PutUint16(b[2:4], uint16(len(b)))
	m := hmac.New(md5.New, []byte(secret))
	m.Write(b)
	copy(b[radiusHeader+2:], m.Sum(nil))
	return b, auth, nil
}

// hidePassword is User-Password (RFC 2865, 5.2).
func hidePassword(password, secret string, auth [16]byte) []byte {
	p := []byte(password)
	for len(p) == 0 || len(p)%16 != 0 {
		p = append(p, 0)
	}
	prev := auth[:]
	for i := 0; i < len(p); i += 16 {
		sum := md5.Sum(append([]byte(secret), prev...))
		subtle.XORBytes(p[i:i+16], p[i:i+16], sum[:])
		prev = p[i : i+16]
	}
	return p
}

// decode checks an answer to the request with this id and authenticator and reads it. It is refused unless both its
// Response Authenticator and one Message-Authenticator are right: the first alone can be forged by somebody on the way
// to the server (Blast-RADIUS).
func decode(b []byte, id byte, auth [16]byte, secret string) (answer, error) {
	var a answer
	if len(b) < radiusHeader || len(b) > radiusMax {
		return a, errAnswer
	}
	n := int(binary.BigEndian.Uint16(b[2:4]))
	if n < radiusHeader || n > len(b) || b[1] != id {
		return a, errAnswer
	}
	b = bytes.Clone(b[:n])
	if a.Code = b[0]; a.Code != accessAccept && a.Code != accessReject && a.Code != accessChallenge {
		return a, errAnswer
	}
	h := md5.New()
	h.Write(b[:4])
	h.Write(auth[:])
	h.Write(b[radiusHeader:])
	h.Write([]byte(secret))
	if subtle.ConstantTimeCompare(h.Sum(nil), b[4:20]) != 1 {
		return a, errAnswer
	}
	type tunnel struct{ kind, medium, vlan int }
	tunnels := map[byte]tunnel{}
	var mark []byte
	states := 0
	for at := radiusHeader; at < n; {
		if n-at < 2 || int(b[at+1]) < 2 || int(b[at+1]) > n-at {
			return a, errAnswer
		}
		typ, v := b[at], b[at+2:at+int(b[at+1])]
		at += int(b[at+1])
		switch typ {
		case attrMessageAuth:
			if mark != nil || len(v) != 16 {
				return a, errAnswer
			}
			mark = v
		case attrUserName:
			if len(v) > 0 { // an empty one says nothing
				a.Users = append(a.Users, string(v))
			}
		case attrEAPMessage:
			a.EAP = append(a.EAP, v...)
		case attrState:
			a.State = bytes.Clone(v)
			states++
		case attrSessionTimeout:
			if len(v) == 4 {
				a.SessionTimeout = time.Duration(binary.BigEndian.Uint32(v)) * time.Second
			}
		case attrTerminationAction:
			a.Reauthenticate = len(v) == 4 && binary.BigEndian.Uint32(v) == 1
		case attrTunnelType, attrTunnelMedium:
			if len(v) == 4 {
				t, x := tunnels[v[0]], int(v[1])<<16|int(v[2])<<8|int(v[3])
				if typ == attrTunnelType {
					t.kind = x
				} else {
					t.medium = x
				}
				tunnels[v[0]] = t
			}
		case attrTunnelGroup:
			tag := byte(0)
			if len(v) > 0 && v[0] <= 0x1f {
				tag, v = v[0], v[1:]
			}
			t := tunnels[tag]
			if t.vlan, _ = strconv.Atoi(string(v)); t.vlan < 1 || t.vlan > 4094 {
				t.vlan = -1
			}
			tunnels[tag] = t
		}
	}
	if mark == nil || states > 1 {
		return a, errAnswer
	}
	got := bytes.Clone(mark)
	clear(mark)
	m := hmac.New(md5.New, []byte(secret))
	copy(b[4:20], auth[:])
	m.Write(b)
	if !hmac.Equal(m.Sum(nil), got) {
		return a, errAnswer
	}
	for _, t := range tunnels {
		switch {
		case t.kind == 13 && t.medium == 6 && t.vlan > 0 && (a.VLAN == 0 || a.VLAN == t.vlan):
			a.VLAN = t.vlan
		case t.vlan != 0 || t.kind == 13:
			a.BadVLAN = true
		}
	}
	return a, nil
}

// client asks the RADIUS servers. A conversation stays with the server it began with, as its State means nothing to
// another; a new one starts with the server that answered last.
type client struct {
	Servers []openwrt.Dot1XServer
	Wait    time.Duration // for each answer
	Tries   int           // per server
}

// ask sends the request to servers[first] and, when alone is false, to the others in turn. It returns the server that
// answered. Every packet that is not a right answer is ignored: it cannot shorten the wait for the right one. Each request has a socket of
// its own, whose port is one more thing a forger has to guess.
func (c client) ask(ctx context.Context, r request, first int, alone bool) (answer, int, error) {
	if len(c.Servers) == 0 {
		return answer{}, 0, errors.New("no RADIUS server")
	}
	var last error
	for i := range c.Servers {
		n := (first + i) % len(c.Servers)
		a, err := c.one(ctx, r, c.Servers[n])
		if err == nil {
			return a, n, nil
		}
		last = fmt.Errorf("RADIUS server %s: %w", c.Servers[n].Addr, err)
		if alone || ctx.Err() != nil {
			break
		}
	}
	return answer{}, 0, last
}

func (c client) one(ctx context.Context, r request, s openwrt.Dot1XServer) (answer, error) {
	conn, err := net.DialUDP("udp", nil, net.UDPAddrFromAddrPort(s.Addr))
	if err != nil {
		return answer{}, err
	}
	defer conn.Close()
	defer context.AfterFunc(ctx, func() { _ = conn.Close() })()
	var id [1]byte
	if _, err := rand.Read(id[:]); err != nil {
		return answer{}, err
	}
	local, _ := netip.AddrFromSlice(conn.LocalAddr().(*net.UDPAddr).IP)
	pkt, auth, err := encode(r, id[0], s.Secret, local.Unmap())
	if err != nil {
		return answer{}, err
	}
	buf := make([]byte, radiusMax+1)
	wrong := 0
	for range c.Tries {
		if _, err := conn.Write(pkt); err != nil {
			return answer{}, err
		}
		_ = conn.SetReadDeadline(time.Now().Add(c.Wait))
		for {
			n, err := conn.Read(buf)
			if err != nil {
				var t net.Error
				if errors.As(err, &t) && t.Timeout() {
					break
				}
				return answer{}, err
			}
			if a, err := decode(buf[:n], id[0], auth, s.Secret); err == nil {
				return a, nil
			}
			wrong++
		}
	}
	if wrong > 0 {
		return answer{}, fmt.Errorf("no valid answer; %d ignored (wrong secret, or no Message-Authenticator)", wrong)
	}
	return answer{}, errors.New("no answer")
}

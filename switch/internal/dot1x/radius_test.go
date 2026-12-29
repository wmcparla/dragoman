package dot1x

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/md5"
	"encoding/binary"
	"fmt"
	"net"
	"net/netip"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/wmcparla/dragoman/switch/internal/openwrt"
)

const secret = "not-a-real-secret"

type attribute struct {
	typ byte
	v   []byte
}

func u32(tag byte, n int) []byte {
	b := binary.BigEndian.AppendUint32(nil, uint32(n))
	b[0] |= tag
	return b
}

// reply is a right RADIUS answer to req with these attributes and a Message-Authenticator.
func reply(req []byte, code byte, key string, attrs ...attribute) []byte {
	b := append([]byte{code, req[1], 0, 0}, req[4:20]...)
	b = append(b, attrMessageAuth, 18)
	b = append(b, make([]byte, 16)...)
	for _, a := range attrs {
		b = append(append(b, a.typ, byte(len(a.v)+2)), a.v...)
	}
	binary.BigEndian.PutUint16(b[2:4], uint16(len(b)))
	m := hmac.New(md5.New, []byte(key))
	m.Write(b)
	copy(b[22:38], m.Sum(nil))
	return resign(b, req, key)
}

// resign makes the Response Authenticator right for what b holds now.
func resign(b, req []byte, key string) []byte {
	b = bytes.Clone(b)
	binary.BigEndian.PutUint16(b[2:4], uint16(len(b)))
	sum := md5.Sum(append(append(append(bytes.Clone(b[:4]), req[4:20]...), b[20:]...), key...))
	copy(b[4:20], sum[:])
	return b
}

func TestAnAnswerIsTakenOnlyWithBothProofs(t *testing.T) {
	req, auth, err := encode(request{User: "u", EAP: identityRequest(1)}, 7, secret, netip.MustParseAddr("192.0.2.1"))
	if err != nil {
		t.Fatal(err)
	}
	good := reply(req, accessAccept, secret, attribute{attrSessionTimeout, u32(0, 60)})
	if a, err := decode(good, 7, auth, secret); err != nil || a.SessionTimeout != time.Minute {
		t.Fatalf("the right answer: %+v %v", a, err)
	}
	if _, err := decode(append(bytes.Clone(good), 0, 0), 7, auth, secret); err != nil {
		t.Errorf("padding after the length is to be ignored: %v", err)
	}
	other := auth
	other[0] ^= 1
	noMark := append(bytes.Clone(good[:20]), good[38:]...)
	twice := append(bytes.Clone(good), good[20:38]...)
	badMark := bytes.Clone(good)
	badMark[25] ^= 1
	badAuth := bytes.Clone(good)
	badAuth[5] ^= 1
	changed := bytes.Clone(good)
	changed[0] = accessChallenge
	for name, c := range map[string][]byte{
		"no Message-Authenticator (Blast-RADIUS)": resign(noMark, req, secret),
		"two of them":                    resign(twice, req, secret),
		"a wrong one":                    resign(badMark, req, secret),
		"another code, signed again":     resign(changed, req, secret),
		"a wrong Response Authenticator": badAuth,
		"another secret":                 reply(req, accessAccept, "guess"),
		"code 1":                         reply(req, accessRequest, secret),
		"an attribute past the end":      resign(append(bytes.Clone(good), 1, 9, 0), req, secret),
		"an attribute of length 0":       resign(append(bytes.Clone(good), 1, 0), req, secret),
		"two States":                     reply(req, accessChallenge, secret, attribute{attrState, []byte("a")}, attribute{attrState, []byte("b")}),
		"cut short":                      good[:len(good)-1],
		"nothing":                        nil,
		"too long":                       make([]byte, radiusMax+1),
	} {
		if a, err := decode(c, 7, auth, secret); err == nil {
			t.Errorf("%s: taken: %+v", name, a)
		}
	}
	if _, err := decode(good, 8, auth, secret); err == nil {
		t.Error("the answer to another request taken")
	}
	if _, err := decode(good, 7, other, secret); err == nil {
		t.Error("a replayed answer taken")
	}
}

func TestTheRequestIsSigned(t *testing.T) {
	eap := append([]byte{eapResponse, 1, 1, 0x2c, 13}, make([]byte, 295)...)
	b, auth, err := encode(request{User: "u", EAP: eap, State: []byte("st"), Host: mac{2, 0, 0, 0, 0, 0xab}}, 1, secret, netip.MustParseAddr("192.0.2.1"))
	if err != nil || b[20] != attrMessageAuth {
		t.Fatalf("Message-Authenticator is not first: % x %v", b[:24], err)
	}
	got := bytes.Clone(b[22:38])
	clear(b[22:38])
	m := hmac.New(md5.New, []byte(secret))
	m.Write(b)
	if !hmac.Equal(got, m.Sum(nil)) || !bytes.Equal(auth[:], b[4:20]) {
		t.Error("not signed")
	}
	var carried []byte
	for at := 20; at < len(b); at += int(b[at+1]) {
		if b[at] == attrEAPMessage {
			carried = append(carried, b[at+2:at+int(b[at+1])]...)
		}
	}
	if !bytes.Equal(carried, eap) || !bytes.Contains(b, []byte("02-00-00-00-00-AB")) {
		t.Error("the EAP packet or the station is not in it")
	}
	if p := hidePassword("0123456789abcdefg", secret, auth); len(p) != 32 || bytes.Contains(p, []byte("0123")) {
		t.Errorf("password: % x", p)
	}
}

func TestTheVLANInAnAnswer(t *testing.T) {
	req, auth, _ := encode(request{User: "u"}, 7, secret, netip.MustParseAddr("192.0.2.1"))
	for _, c := range []struct {
		name  string
		attrs []attribute
		vlan  int
		bad   bool
	}{
		{"none", nil, 0, false},
		{"plain", []attribute{{64, u32(0, 13)}, {65, u32(0, 6)}, {81, []byte("20")}}, 20, false},
		{"tagged", []attribute{{64, u32(1, 13)}, {65, u32(1, 6)}, {81, []byte("\x0120")}}, 20, false},
		{"a name", []attribute{{64, u32(0, 13)}, {65, u32(0, 6)}, {81, []byte("staff")}}, 0, true},
		{"4095", []attribute{{64, u32(0, 13)}, {65, u32(0, 6)}, {81, []byte("4095")}}, 0, true},
		{"no medium", []attribute{{64, u32(0, 13)}, {81, []byte("20")}}, 0, true},
		{"no number", []attribute{{64, u32(0, 13)}, {65, u32(0, 6)}}, 0, true},
		{"two that differ", []attribute{{64, u32(1, 13)}, {65, u32(1, 6)}, {81, []byte("\x0120")}, {64, u32(2, 13)}, {65, u32(2, 6)}, {81, []byte("\x0230")}}, -1, true},
	} {
		a, err := decode(reply(req, accessAccept, secret, c.attrs...), 7, auth, secret)
		if err != nil || a.BadVLAN != c.bad || c.vlan >= 0 && a.VLAN != c.vlan {
			t.Errorf("%s: VLAN %d bad %v, %v", c.name, a.VLAN, a.BadVLAN, err)
		}
	}
}

// server is a RADIUS server on the loopback whose answers f makes.
func server(t *testing.T, f func(req []byte) [][]byte) openwrt.Dot1XServer {
	t.Helper()
	c, err := net.ListenPacket("udp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c.Close() })
	go func() {
		b := make([]byte, 5000)
		for {
			n, from, err := c.ReadFrom(b)
			if err != nil {
				return
			}
			for _, r := range f(bytes.Clone(b[:n])) {
				_, _ = c.WriteTo(r, from)
			}
		}
	}()
	return openwrt.Dot1XServer{Addr: c.LocalAddr().(*net.UDPAddr).AddrPort(), Secret: secret}
}

func TestForgedAnswersDoNotEndTheWait(t *testing.T) {
	var old []byte
	good := server(t, func(req []byte) [][]byte {
		a := reply(req, accessAccept, secret)
		noMark := resign(append(bytes.Clone(a[:20]), a[38:]...), req, secret)
		replayed := old
		old = a
		return [][]byte{noMark, reply(req, accessReject, "guess"), replayed, {1, 2, 3}, a}
	})
	silent := server(t, func([]byte) [][]byte { return nil })
	c := client{Servers: []openwrt.Dot1XServer{silent, good}, Wait: 100 * time.Millisecond, Tries: 2}
	for range 2 {
		if a, n, err := c.ask(context.Background(), request{User: "u"}, 0, false); err != nil || a.Code != accessAccept || n != 1 {
			t.Fatalf("%+v from server %d: %v", a, n, err)
		}
	}
	if _, _, err := c.ask(context.Background(), request{User: "u"}, 0, true); err == nil {
		t.Error("a conversation moved to another server")
	}
	forger := server(t, func(req []byte) [][]byte { return [][]byte{reply(req, accessAccept, "guess")} })
	c.Servers = []openwrt.Dot1XServer{forger}
	_, _, err := c.ask(context.Background(), request{User: "u"}, 0, false)
	if err == nil || !strings.Contains(err.Error(), "2 ignored") || strings.Contains(err.Error(), secret) {
		t.Errorf("%v", err)
	}
	if text := fmt.Sprintf("%v %+v %#v", forger, c, c.Servers); strings.Contains(text, secret) {
		t.Errorf("the secret is printed: %s", text)
	}
}

func FuzzFrames(f *testing.F) {
	own := mac{2, 0, 0, 0, 0, 1}
	f.Add(frame(own, mac{2, 0, 0, 0, 0, 9}, []byte{eapResponse, 1, 0, 6, eapIdentity, 'a'}))
	f.Fuzz(func(t *testing.T, b []byte) {
		if m, e, ok := parseEAPOL(b, own); ok && (!m.station() || e.Type == eapolEAP && (len(e.EAP) < 5 || len(e.EAP) > eapMax || e.EAP[0] != eapResponse)) {
			t.Errorf("% x: %v %+v", b, m, e)
		}
		_, _ = decode(b, 1, [16]byte{}, secret)
	})
}

func TestTheUserNamesInAnAnswer(t *testing.T) {
	req, auth, err := encode(request{User: "anonymous", EAP: identityRequest(1)}, 7, secret, netip.MustParseAddr("192.0.2.1"))
	if err != nil {
		t.Fatal(err)
	}
	for _, names := range [][]string{nil, {""}, {"anonymous"}, {"anonymous", "", "alice\x00"}} {
		var attrs []attribute
		var want []string
		for _, n := range names {
			attrs = append(attrs, attribute{attrUserName, []byte(n)})
			if n != "" {
				want = append(want, n)
			}
		}
		if got, err := decode(reply(req, accessAccept, secret, attrs...), 7, auth, secret); err != nil || !slices.Equal(got.Users, want) {
			t.Errorf("%q: %q %v", names, got.Users, err)
		}
	}
}

func TestNamesThatCanBeReported(t *testing.T) {
	long := strings.Repeat("n", 253)
	for name, want := range map[string]string{"alice@example.org": "alice@example.org", `EXAMPLE\alice`: `EXAMPLE\alice`, " Jürgen 名 ": "Jürgen 名", long: long,
		long + "n": "", "": "", "  ": "", "alice\n802.1X: lan1: let in": "", "alice\x00": "", "\x1b[2Jalice": "", "alice\u009b": "", "\u202eecila": "", "al\xffice": ""} {
		if got := userName(name); got != want {
			t.Errorf("%q: %q", name, got)
		}
	}
}

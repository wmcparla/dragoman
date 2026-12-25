package exchange

import (
	"bufio"
	"bytes"
	"compress/zlib"
	"crypto/aes"
	"crypto/cipher"
	"encoding/binary"
	"strings"
	"testing"

	"oddparts.dev/unifi-emu/inform"
)

const siteKey = "00112233445566778899aabbccddeeff"

// seal builds an answer packet with the given flags; GCM over the 40-byte header as unifi-emu and the controller do.
func seal(t *testing.T, flags uint16, payload []byte) []byte {
	t.Helper()
	if flags&flagZlib != 0 {
		var b bytes.Buffer
		zw := zlib.NewWriter(&b)
		zw.Write(payload)
		zw.Close()
		payload = b.Bytes()
	}
	key, _ := inform.ParseKey(siteKey)
	iv := bytes.Repeat([]byte{7}, 16)
	n := len(payload)
	if flags&flagGCM != 0 {
		n += 16
	}
	head := append([]byte("TNBU"), 0, 0, 0, 0, 2, 0, 0, 0, 0, 1)
	head = binary.BigEndian.AppendUint16(head, flags)
	head = append(head, iv...)
	head = binary.BigEndian.AppendUint32(head, 1)
	head = binary.BigEndian.AppendUint32(head, uint32(n))
	if flags&flagGCM != 0 {
		block, _ := aes.NewCipher(key)
		gcm, _ := cipher.NewGCMWithNonceSize(block, 16)
		payload = gcm.Seal(nil, iv, payload, head)
	}
	return append(head, payload...)
}

func TestDecodeAnswer(t *testing.T) {
	want := `{"_type":"noop","interval":28}`
	for _, flags := range []uint16{flagEncrypt | flagGCM, flagEncrypt | flagGCM | flagZlib} {
		got, err := DecodeAnswer(seal(t, flags, []byte(want)), siteKey)
		if err != nil || string(got) != want {
			t.Fatalf("flags %x: %q %v", flags, got, err)
		}
	}
	// What the library itself encodes.
	pkt, _ := (&inform.Packet{Payload: []byte(want)}).EncodeGCM(siteKey)
	if got, err := DecodeAnswer(pkt, siteKey); err != nil || string(got) != want {
		t.Fatalf("library packet: %q %v", got, err)
	}
}

func TestDecodeAnswerRefuses(t *testing.T) {
	cbc, _ := (&inform.Packet{Payload: []byte(`{}`)}).Encode(siteKey)
	bomb := seal(t, flagEncrypt|flagGCM|flagZlib, bytes.Repeat([]byte{'a'}, maxPayload+1))
	other, _ := (&inform.Packet{Payload: []byte(`{}`)}).EncodeGCM(inform.DefaultKey)
	for name, pkt := range map[string][]byte{
		"plain":          seal(t, 0, []byte(`{"_type":"setdefault"}`)),
		"cbc":            cbc,
		"zlib bomb":      bomb,
		"another key":    other,
		"short":          []byte("TNBU"),
		"length too big": append(seal(t, flagEncrypt|flagGCM, []byte(`{}`))[:36], 0, 1, 0, 0),
	} {
		if _, err := DecodeAnswer(pkt, siteKey); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestReadResponse(t *testing.T) {
	cases := map[string]struct {
		raw    string
		status int
		body   string
	}{
		"length":  {"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhelloextra", 200, "hello"},
		"chunked": {"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5;x=1\r\nhello\r\n3\r\nabc\r\n0\r\nX-T: 1\r\n\r\n", 200, "helloabc"},
		"to eof":  {"HTTP/1.0 404 Not Found\r\nServer: x\r\n\r\nnot here", 404, "not here"},
		"empty":   {"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n", 400, ""},
	}
	for name, c := range cases {
		status, body, err := readResponse(bufio.NewReader(strings.NewReader(c.raw)))
		if err != nil || status != c.status || string(body) != c.body {
			t.Errorf("%s: %d %q %v", name, status, body, err)
		}
	}
	for name, raw := range map[string]string{
		"not http":     "SSH-2.0-OpenSSH\r\n",
		"too long":     "HTTP/1.1 200 OK\r\nContent-Length: 3000000\r\n\r\n",
		"big chunk":    "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n300000\r\n",
		"short body":   "HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc",
		"bad length":   "HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n",
		"header flood": "HTTP/1.1 200 OK\r\nX: " + strings.Repeat("a", 9000) + "\r\n\r\n",
	} {
		if _, _, err := readResponse(bufio.NewReader(strings.NewReader(raw))); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

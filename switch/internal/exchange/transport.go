// Package exchange is an on-switch agent's side of the talk with the UniFi controller, whatever the switch: the HTTP
// round trip, the checks on what comes back, and the saved state. The protocol itself is unifi-emu's inform.Session.
package exchange

import (
	"bufio"
	"bytes"
	"compress/zlib"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/golang/snappy"
	"oddparts.dev/unifi-emu/inform"
)

// Limits on a controller's answer, as agent/inform.py has them: a controller's answer is a few tens of kilobytes.
const (
	maxPacket  = 2 << 20 // bytes on the wire
	maxPayload = 8 << 20 // bytes once decompressed
	// informTimeout bounds one inform, from connect to the last byte of the answer.
	informTimeout = 30 * time.Second
)

// Post sends one inform packet to an http:// URL and returns the HTTP status and the answer's body, over a new
// connection each time (a network reload drops old ones), within informTimeout from connect to the last byte.
// Redirects are not followed: only the controller's own adoption moves the agent to another URL.
//
// It is a plain HTTP/1.1 exchange written out here rather than net/http, which with its TLS and HTTP/2 code would
// add some 3 MB to a binary that lives on a switch's flash. Informs are plain HTTP (the payload is encrypted).
func Post(ctx context.Context, rawURL string, packet []byte) (int, []byte, error) {
	u, err := url.Parse(rawURL)
	if err != nil || u.Scheme != "http" {
		return 0, nil, fmt.Errorf("%q: not an http:// URL", rawURL)
	}
	host := u.Host
	if u.Port() == "" {
		host = net.JoinHostPort(u.Hostname(), "80")
	}
	deadline := time.Now().Add(informTimeout)
	ctx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	conn, err := (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, "tcp", host)
	if err != nil {
		return 0, nil, err
	}
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() }) // shutdown, or the deadline
	defer stop()
	if err := conn.SetDeadline(deadline); err != nil {
		return 0, nil, err
	}
	head := fmt.Sprintf("POST %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: AirControl Agent v1.0\r\n"+
		"Content-Type: application/x-binary\r\nContent-Length: %d\r\nConnection: close\r\n\r\n",
		u.RequestURI(), u.Host, len(packet))
	if _, err := conn.Write(append([]byte(head), packet...)); err != nil {
		return 0, nil, err
	}
	return readResponse(bufio.NewReader(conn))
}

// readResponse reads an HTTP/1.1 response: the status line, the headers, and a body of Content-Length bytes,
// chunked, or up to the end of the connection; at most maxPacket bytes of it.
func readResponse(r *bufio.Reader) (int, []byte, error) {
	line, err := readLine(r)
	if err != nil {
		return 0, nil, err
	}
	proto, rest, _ := strings.Cut(line, " ")
	code, _, _ := strings.Cut(rest, " ")
	status, err := strconv.Atoi(code)
	if !strings.HasPrefix(proto, "HTTP/1.") || err != nil || status < 100 || status > 999 {
		return 0, nil, fmt.Errorf("not an HTTP answer: %q", line)
	}
	length, chunked := int64(-1), false
	for {
		line, err := readLine(r)
		if err != nil {
			return 0, nil, err
		}
		if line == "" {
			break
		}
		name, value, _ := strings.Cut(line, ":")
		value = strings.TrimSpace(value)
		switch strings.ToLower(strings.TrimSpace(name)) {
		case "content-length":
			if length, err = strconv.ParseInt(value, 10, 64); err != nil || length < 0 {
				return 0, nil, fmt.Errorf("bad Content-Length %q", value)
			}
		case "transfer-encoding":
			chunked = strings.EqualFold(value, "chunked")
		}
	}
	var body []byte
	switch {
	case status == 204 || status == 304 || status < 200: // no body
	case chunked:
		body, err = readChunked(r)
	case length > maxPacket:
		err = fmt.Errorf("answer over %d bytes", maxPacket)
	case length >= 0:
		body = make([]byte, length)
		_, err = io.ReadFull(r, body)
	default:
		body, err = io.ReadAll(io.LimitReader(r, maxPacket+1))
	}
	if err == nil && len(body) > maxPacket {
		err = fmt.Errorf("answer over %d bytes", maxPacket)
	}
	if err != nil {
		return status, nil, err
	}
	return status, body, nil
}

// readLine reads one CRLF-terminated line of at most 8 KB.
func readLine(r *bufio.Reader) (string, error) {
	var line []byte
	for {
		part, more, err := r.ReadLine()
		if err != nil {
			return "", err
		}
		line = append(line, part...)
		if len(line) > 8<<10 {
			return "", errors.New("HTTP header line too long")
		}
		if !more {
			return string(line), nil
		}
	}
}

// readChunked reads a chunked body (RFC 9112, 7.1), ignoring chunk extensions and trailers.
func readChunked(r *bufio.Reader) ([]byte, error) {
	var body []byte
	for {
		line, err := readLine(r)
		if err != nil {
			return nil, err
		}
		sizeText, _, _ := strings.Cut(line, ";")
		size, err := strconv.ParseInt(strings.TrimSpace(sizeText), 16, 64)
		if err != nil || size < 0 || size > maxPacket || int64(len(body))+size > maxPacket {
			return nil, fmt.Errorf("bad or oversized chunk %q", line)
		}
		if size == 0 {
			for { // trailers, up to the empty line
				if line, err := readLine(r); err != nil || line == "" {
					return body, err
				}
			}
		}
		chunk := make([]byte, size)
		if _, err := io.ReadFull(r, chunk); err != nil {
			return nil, err
		}
		body = append(body, chunk...)
		if line, err := readLine(r); err != nil || line != "" {
			return nil, fmt.Errorf("chunk not followed by CRLF")
		}
	}
}

const (
	headerLen    = 40
	flagEncrypt  = 0x01
	flagZlib     = 0x02
	flagSnappy   = 0x04
	flagGCM      = 0x08
	sealedAnswer = flagEncrypt | flagGCM
)

// DecodeAnswer reads a controller's answer, sealed with keyHex. It does what inform.Decode does with two checks
// more, as agent/inform.py's decode_answer: the packet must say AES-GCM (the flags are the sender's word, and an
// answer that calls itself unencrypted needs no key at all), and it may not decompress past maxPayload (Decode reads
// a compressed payload whole, and the default key is public).
func DecodeAnswer(packet []byte, keyHex string) ([]byte, error) {
	if len(packet) < headerLen || string(packet[:4]) != "TNBU" {
		return nil, errors.New("not an inform packet")
	}
	flags := binary.BigEndian.Uint16(packet[14:16])
	if flags&sealedAnswer != sealedAnswer {
		return nil, fmt.Errorf("answer not sealed with AES-GCM (flags 0x%02x)", flags)
	}
	n := uint64(binary.BigEndian.Uint32(packet[36:40]))
	if n > uint64(len(packet)-headerLen) {
		return nil, fmt.Errorf("payload length %d, packet carries %d", n, len(packet)-headerLen)
	}
	key, err := inform.ParseKey(keyHex)
	if err != nil {
		return nil, err
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	gcm, err := cipher.NewGCMWithNonceSize(block, 16)
	if err != nil {
		return nil, err
	}
	plain, err := gcm.Open(nil, packet[16:32], packet[headerLen:headerLen+n], packet[:headerLen])
	if err != nil {
		return nil, errors.New("GCM open failed (wrong key?)")
	}
	switch {
	case flags&flagSnappy != 0:
		size, err := snappy.DecodedLen(plain)
		if err != nil || size > maxPayload {
			return nil, fmt.Errorf("snappy payload bad or over %d bytes", maxPayload)
		}
		return snappy.Decode(nil, plain)
	case flags&flagZlib != 0:
		zr, err := zlib.NewReader(bytes.NewReader(plain))
		if err != nil {
			return nil, fmt.Errorf("zlib: %v", err)
		}
		defer zr.Close()
		out, err := io.ReadAll(io.LimitReader(zr, maxPayload+1))
		if err != nil {
			return nil, fmt.Errorf("zlib: %v", err)
		}
		if len(out) > maxPayload {
			return nil, fmt.Errorf("zlib payload expands past %d bytes", maxPayload)
		}
		return out, nil
	}
	return plain, nil
}

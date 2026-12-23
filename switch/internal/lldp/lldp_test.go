package lldp

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"log"
	"net"
	"strings"
	"testing"
	"time"
)

var testMAC = net.HardwareAddr{0x02, 0, 0, 0, 0, 0x01}

func TestEncodeDecode(t *testing.T) {
	f := Encode(Local{MAC: testMAC, SystemName: "sw1", SystemDescr: "7.4.12.1073, USPM24P"}, "Port 24", TTL, nil)
	if !bytes.Equal(f[0:6], Multicast) || !bytes.Equal(f[6:12], testMAC) {
		t.Fatalf("header % x", f[:14])
	}
	n, err := Decode(f)
	if err != nil {
		t.Fatal(err)
	}
	want := Neighbour{ChassisID: "02:00:00:00:00:01", ChassisMAC: true, PortID: "Port 24", PortDescr: "Port 24",
		SystemName: "sw1", TTL: 120}
	if n != want {
		t.Fatalf("got %+v", n)
	}
	if !bytes.HasSuffix(f, []byte{0, 0}) {
		t.Error("no End TLV")
	}
}

// A frame as a UniFi switch sends it (USW Flex 2.5G 5, firmware 7.4.12), addresses and name replaced, its two
// IEEE 802.3 TLVs kept.
const unifiFrame = "0180c200000e" + "020000000002" + "88cc" +
	"0207" + "04" + "020000000002" + // chassis ID: MAC
	"0407" + "07" + "506f72742031" + // port ID: local, "Port 1"
	"0602" + "0078" + // TTL 120
	"0806" + "506f72742031" + // port description "Port 1"
	"0a03" + "737732" + // system name "sw2"
	"0c14" + "372e342e31322e313037332c2055534d32354735" + // system description "7.4.12.1073, USM25G5"
	"0e04" + "00040004" + // capabilities: bridge, enabled
	"fe09" + "00120f01036c010067" + // IEEE 802.3 MAC/PHY configuration
	"fe06" + "00120f0405f2" + // IEEE 802.3 maximum frame size 1522
	"0000"

func TestDecodeUniFi(t *testing.T) {
	b, err := hex.DecodeString(unifiFrame)
	if err != nil {
		t.Fatal(err)
	}
	n, err := Decode(b)
	if err != nil {
		t.Fatal(err)
	}
	want := Neighbour{ChassisID: "02:00:00:00:00:02", ChassisMAC: true, PortID: "Port 1", PortDescr: "Port 1",
		SystemName: "sw2", TTL: 120}
	if n != want {
		t.Fatalf("got %+v", n)
	}
}

func TestDecodeOther(t *testing.T) {
	// Chassis ID as a network address (subtype 5), port ID as a MAC (subtype 3), no End TLV.
	f := []byte{1, 0x80, 0xc2, 0, 0, 0x0e, 2, 0, 0, 0, 0, 3, 0x88, 0xcc,
		0x02, 0x06, 5, 1, 192, 0, 2, 1,
		0x04, 0x07, 3, 0x02, 0, 0, 0, 0, 0x0a,
		0x06, 0x02, 0, 0}
	n, err := Decode(f)
	if err != nil {
		t.Fatal(err)
	}
	if n.ChassisMAC || n.ChassisID != "01c0000201" || n.PortID != "02:00:00:00:00:0A" || n.TTL != 0 {
		t.Fatalf("got %+v", n)
	}
}

func TestDecodeRefuses(t *testing.T) {
	good := Encode(Local{MAC: testMAC}, "Port 1", TTL, nil)
	for name, f := range map[string][]byte{
		"short":      good[:10],
		"not LLDP":   append(append([]byte{}, good[:12]...), 0x08, 0x00),
		"truncated":  good[:len(good)-6],
		"no TTL":     append(append([]byte{}, good[:14+9+9]...), 0, 0),
		"empty port": append(append([]byte{}, good[:14+9]...), 0x04, 0x00),
	} {
		if _, err := Decode(f); err == nil {
			t.Errorf("%s: decoded", name)
		}
	}
}

func TestTable(t *testing.T) {
	now := time.Unix(1000, 0)
	var logs bytes.Buffer
	s := &Service{Log: log.New(&logs, "", 0), now: func() time.Time { return now }}
	up := Neighbour{ChassisID: "02:00:00:00:00:02", ChassisMAC: true, PortID: "Port 1", TTL: 120}
	s.heard("lan24", up)
	s.heard("lan24", up) // a repeat refreshes, logged once
	if got := s.Neighbours(); len(got) != 1 || got[0].Port != "lan24" || got[0].PortID != "Port 1" {
		t.Fatalf("%+v", got)
	}
	if strings.Count(logs.String(), "neighbour") != 1 {
		t.Errorf("log %q", logs.String())
	}
	now = now.Add(121 * time.Second)
	if got := s.Neighbours(); len(got) != 0 {
		t.Fatalf("not expired: %+v", got)
	}
	s.heard("lan24", up)
	gone := up
	gone.TTL = 0
	s.heard("lan24", gone)
	if len(s.Neighbours()) != 0 || !strings.Contains(logs.String(), "left") {
		t.Fatalf("TTL 0 did not remove it: %q", logs.String())
	}
	for i := range 20 {
		n := up
		n.ChassisID = net.HardwareAddr{2, 0, 0, 0, 1, byte(i)}.String()
		s.heard("lan3", n)
	}
	s.heard("lan24", up)
	if got := s.Neighbours(); len(got) != maxPerPort+1 {
		t.Fatalf("%d neighbours, want %d on lan3 and 1 on lan24", len(got), maxPerPort)
	}
	s.forget("lan3")
	if got := s.Neighbours(); len(got) != 1 || got[0].Port != "lan24" {
		t.Fatalf("after forget: %+v", got)
	}
}

// htons must put the protocol number in memory in network byte order, whatever the CPU's (the switch is big-endian).
func TestHtons(t *testing.T) {
	b := make([]byte, 2)
	binary.NativeEndian.PutUint16(b, htons(EtherType))
	if !bytes.Equal(b, []byte{0x88, 0xcc}) {
		t.Fatalf("% x in memory", b)
	}
}

func TestMED(t *testing.T) {
	s := &Service{Local: Local{MAC: testMAC}, Log: log.New(&bytes.Buffer{}, "", 0)}
	p := Port{Netdev: "lan5", Name: "Port 5"}
	s.SetMED(map[string]MED{"lan5": {VoiceVLAN: 30}})
	plain := s.frame(p, TTL)
	if n, _ := Decode(plain); n.MED {
		t.Fatal("LLDP-MED sent with no endpoint on the port")
	}
	phone := Neighbour{ChassisID: "02:00:00:00:00:09", ChassisMAC: true, PortID: "1", TTL: 120, MED: true}
	if !s.heard("lan5", phone) || s.heard("lan5", phone) {
		t.Fatal("a new endpoint is answered at once, a known one is not")
	}
	// Capabilities (MED + policy, network connectivity), then voice: tagged, VLAN 30, priority 5, DSCP 46.
	want, _ := hex.DecodeString("fe07" + "0012bb01" + "000304" + "fe08" + "0012bb02" + "01" + "403d6e")
	f := s.frame(p, TTL)
	if !bytes.Contains(f, want) {
		t.Fatalf("% x", f)
	}
	if n, err := Decode(f); err != nil || !n.MED {
		t.Fatalf("%+v %v", n, err)
	}
	s.SetMED(nil)
	if !bytes.Equal(s.frame(p, TTL), plain) {
		t.Error("LLDP-MED sent on a port with it off")
	}
}

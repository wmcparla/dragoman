package poe

import (
	"encoding/hex"
	"errors"
	"os"
	"reflect"
	"syscall"
	"testing"
)

// daemonInfo has the fields and texts of realtek-poe 1.3.2's `poe info` (src/main.c, ubus_poe_info_cb), made up from its
// source: no real switch's answer is at hand.
const daemonInfo = `{"firmware":"v16.1","mcu":"Nuvoton M05xx LAN Microcontroller","budget":65.000000,"consumption":7.400000,
"ports":{"lan1":{"priority":2,"mode":"PoE+","status":"Delivering power","consumption":7.400000},
"lan2":{"priority":2,"mode":"PoE+","status":"Searching"},
"lan3":{"priority":2,"mode":"PoE","status":"Disabled"},
"lan4":{"priority":2,"status":"unknown"},
"lan5":{"priority":2,"mode":"PoE+","status":"Fault"}}}`

// deviceStatus has the fields netifd's system-linux.c gives a device with a PSE, among one without and one with PoDL.
const deviceStatus = `{"lan1":{"type":"Network device","up":true,"pse":{"c33-admin-state":"enabled","c33-power-status":"delivering",
"c33-power-class":4,"c33-actual-power":12300,"c33-available-power-limit":30000,"priority-max":3,"priority":1}},
"lan2":{"pse":{"c33-admin-state":"disabled","c33-power-status":"disabled","c33-available-power-limit":90000}},
"lan3":{"pse":{"c33-admin-state":"enabled","c33-power-status":"searching","c33-available-power-limit":15400}},
"lan9":{"up":true},"lan10":{"pse":{"podl-admin-state":"enabled"}}}`

func TestDaemon(t *testing.T) {
	var calls []string
	d := Daemon{func(object, method, message string) (string, error) {
		calls = append(calls, object+" "+method+" "+message)
		return daemonInfo, nil
	}}
	st, err := d.Read()
	want := Status{Budget: 65, Ports: map[string]Port{
		"lan1": {On: true, Known: true, Delivering: true, Class: -1, Watts: 7.4, Caps: 3},
		"lan2": {On: true, Known: true, Class: -1, Caps: 3},
		"lan3": {Known: true, Class: -1, Caps: 1},
		"lan4": {On: true, Class: -1, Caps: 3},
		"lan5": {On: true, Known: true, Class: -1, Caps: 3},
	}}
	if err != nil || !reflect.DeepEqual(st, want) {
		t.Errorf("got  %+v %v\nwant %+v", st, err, want)
	}
	if err := d.Set("lan2", false); err != nil || calls[1] != `poe manage {"enable":false,"port":"lan2"}` {
		t.Errorf("%q %v", calls, err)
	}
}

func TestKernel(t *testing.T) {
	st, err := Kernel{Ubus: func(_, _, _ string) (string, error) { return deviceStatus, nil }}.Read()
	want := Status{Ports: map[string]Port{
		"lan1": {On: true, Known: true, Delivering: true, Class: 4, Watts: 12.3, Caps: 3},
		"lan2": {Known: true, Class: -1, Caps: 1 | 2 | 32 | 64},
		"lan3": {On: true, Known: true, Class: -1, Caps: 1},
	}}
	if err != nil || !reflect.DeepEqual(st, want) {
		t.Errorf("got  %+v %v\nwant %+v", st, err, want)
	}
}

func TestFind(t *testing.T) {
	for want, answers := range map[string]map[string]string{
		"realtek-poe":       {"poe": daemonInfo, "network.device": deviceStatus},
		"kernel PSE driver": {"network.device": deviceStatus},
		"":                  {"network.device": `{"lan1":{"up":true}}`},
	} {
		s := Find(func(object, _, _ string) (string, error) {
			if a, ok := answers[object]; ok {
				return a, nil
			}
			return "", errors.New("Command failed: Not found")
		})
		if (s == nil) != (want == "") || (s != nil && s.Name() != want) {
			t.Errorf("%v, want %q", s, want)
		}
	}
	if s := Find(func(_, _, _ string) (string, error) { return "not json", nil }); s != nil {
		t.Errorf("found %v in nonsense", s)
	}
}

func TestPSESetMessage(t *testing.T) {
	b := pseSetAttrs("lan1", true)
	if len(b)%4 != 0 || string(find(find(b, attrPSEHeader|nlaNested), attrHeaderDevName)) != "lan1\x00" ||
		len(find(b, attrC33AdminControl)) != 4 {
		t.Errorf("%s", hex.Dump(b))
	}
	if find([]byte{1, 0, 0}, 1) != nil || find([]byte{0xff, 0xff, 1, 0}, 1) != nil {
		t.Error("read past the end")
	}
}

// A real kernel reads the request: for a device without a PHY it says so, which is past every check of the message's form.
// It needs root, so it runs only when asked to (POE_KERNEL=1).
func TestTheKernelReadsPSESet(t *testing.T) {
	if os.Getenv("POE_KERNEL") == "" {
		t.Skip("POE_KERNEL is not set")
	}
	if err := setPSE("lo", true); err != syscall.EOPNOTSUPP {
		t.Errorf("%v, want %v", err, syscall.EOPNOTSUPP)
	}
	if err := setPSE("nosuchdev", true); err != syscall.ENODEV {
		t.Errorf("%v, want %v", err, syscall.ENODEV)
	}
}

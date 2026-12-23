package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func load(t *testing.T, text string) (Config, error) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "dragoman")
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	return Load(path)
}

func TestTheExampleFileNeedsItsPlaceholdersFilled(t *testing.T) {
	b, err := os.ReadFile("../../openwrt/etc/config/dragoman")
	if err != nil {
		t.Fatal(err)
	}
	_, err = load(t, string(b))
	if err == nil {
		t.Fatal("the example's placeholders were accepted")
	}
	filled := strings.NewReplacer("CONTROLLER_IP", "192.0.2.1", "SWITCH_MAC", "02:00:00:00:00:01").Replace(string(b))
	c, err := load(t, filled)
	if err != nil {
		t.Fatal(err)
	}
	if c.Apply || c.InformURL != "http://192.0.2.1:8080/inform" || c.MAC != "02:00:00:00:00:01" {
		t.Fatalf("%+v", c)
	}
}

func TestDefaults(t *testing.T) {
	c, err := load(t, "config dragoman 'main'\n\toption inform_url 'http://192.0.2.1:8080/inform'\n\toption mac '02:00:00:00:00:0A'\n")
	if err != nil {
		t.Fatal(err)
	}
	want := Config{InformURL: "http://192.0.2.1:8080/inform", MAC: "02:00:00:00:00:0a", Model: "US24PRO",
		ModelDisplay: "USW-Pro-24-PoE", Version: "8.0.8.17876", Uplink: "lan24", Rollback: 90, StateDir: "/etc/dragoman",
		LLDPTransmit: true}
	if c != want {
		t.Fatalf("got  %+v\nwant %+v", c, want)
	}
}

func TestEveryProblemOnItsOwnLine(t *testing.T) {
	_, err := load(t, `
config dragoman
	option inform_url 'http://controller:8080/inform'
	option mac '01:00:5e:00:00:01'
	option uplink 'lan27'
	option apply 'yes'
	option rollback '5'
	option sysid 'x'
	option state_dir 'state'
`)
	if err == nil {
		t.Fatal("accepted")
	}
	lines := strings.Split(err.Error(), "\n")
	want := []string{"inform_url", "mac", "sysid", "uplink", "apply", "rollback", "state_dir"}
	if len(lines) != len(want) {
		t.Fatalf("%d lines:\n%s", len(lines), err)
	}
	for i, w := range want {
		if !strings.HasPrefix(lines[i], w) {
			t.Fatalf("line %d %q, want %s", i, lines[i], w)
		}
	}
}

func TestFileErrors(t *testing.T) {
	for _, text := range []string{
		"",
		"config other\n\toption mac '02:00:00:00:00:01'\n",
		"config dragoman\n\toption colour 'blue'\n",
		"config dragoman\n\toption mac '02:00:00:00:00:01'\n\toption mac '02:00:00:00:00:02'\n",
		"config dragoman\n\tlist mac '02:00:00:00:00:01'\n",
		"config dragoman\n\toption mac '02:00:00:00:00:01\n",
	} {
		if _, err := load(t, text); err == nil {
			t.Fatalf("%q accepted", text)
		}
	}
}

func TestOtherSectionsAndCommentsAreIgnored(t *testing.T) {
	c, err := load(t, "# comment\nconfig other 'x'\n\toption colour 'blue'\n\nconfig dragoman 'main'\n"+
		"\toption inform_url \"http://[2001:db8::1]:8080/inform\" # the controller\n\toption mac 02:00:00:00:00:01\n\toption sysid '0xed2a'\n")
	if err != nil {
		t.Fatal(err)
	}
	if c.SysID != 0xed2a || c.InformURL != "http://[2001:db8::1]:8080/inform" {
		t.Fatalf("%+v", c)
	}
}

func TestURLProblem(t *testing.T) {
	for raw, ok := range map[string]bool{
		"http://192.0.2.1:8080/inform":     true,
		"http://192.0.2.1/inform":          true,
		"https://192.0.2.1/inform":         false,
		"http://unifi:8080/inform":         false,
		"ftp://192.0.2.1/inform":           false,
		"http://u:p@192.0.2.1:8080/inform": false,
		"http://192.0.2.1:8080/inform?x=1": false,
		"http://192.0.2.1:0/inform":        false,
		"http://192.0.2.1:8080/in form":    false,
	} {
		if got := URLProblem(raw) == ""; got != ok {
			t.Errorf("%s: ok=%v, want %v (%s)", raw, got, ok, URLProblem(raw))
		}
	}
}

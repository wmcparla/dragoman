"""Loopback SSH with a synthetic IOS XE switch, including intermediate states."""

import itertools
import tempfile
import unittest

import asyncssh

import tests.util  # noqa: F401
from tests.test_cmdssh import Loop
from tests.test_iosxe_power import PORT, VERSION, VirtualSwitch

import pin
from iosxe_port_cli import PortCLI, Profile, _Config, _steps
from iosxe_power import PowerError


ACCESS = Profile(True, 10, frozenset())
TRUNK = Profile(True, 20, frozenset({10, 21, 22}))
VLANS = "VLAN Name Status Ports\n" + "\n".join(f"{v} vlan{v} active" for v in (1, 10, 20, 21, 22, 30, 40))


class TestPlans(unittest.TestCase):
    def test_every_prefix_has_a_safe_return_path(self):
        def walk(start, end):
            current = start
            for field, value, cmd in _steps(start, end):
                following = current._replace(**{field: value})
                if following == current:
                    continue
                self.assertLess(len(cmd), 120)
                if following.trunk:
                    self.assertIsNotNone(following.allowed, "implicit ALL on a trunk")
                current = following
                yield current
            self.assertEqual(current, end)

        # Exercise the default VLAN, overlapping and disjoint lists and both admin states.
        ids = {1, 10, 11, 20}
        base = _Config(True, False, 1, 1, None, ())
        profiles = [base.target(Profile(on, native, frozenset(tags)))
                    for on in (False, True) for native in ids for n in range(len(ids))
                    for tags in itertools.combinations(ids - {native}, n)]
        for old, new in itertools.product(profiles, repeat=2):
            for partial in walk(old, new):
                list(walk(partial, old))


class Switch(VirtualSwitch):
    def __init__(self):
        super().__init__()
        self.name, self.short = PORT, "Gi3/0/31"
        self.description = "Test link"
        self.enabled, self.connected = True, True
        self.mode, self.access, self.native, self.allowed = "access", "10", "1", "ALL"
        self.writes, self.history = [], []
        self.deny = set()
        self.disconnect = self.skip = self.race = self.lagging = None

    def running(self):
        lines = ["Building configuration...", "Current configuration : 123 bytes", "!",
                 "interface " + self.name, " description " + self.description, " switchport nonegotiate",
                 " switchport mode " + self.mode]
        if self.access != "1":
            lines.append(" switchport access vlan " + self.access)
        if self.native != "1":
            lines.append(" switchport trunk native vlan " + self.native)
        if self.allowed != "ALL":
            lines.append(" switchport trunk allowed vlan " + self.allowed)
        if not self.enabled:
            lines.append(" shutdown")
        return "\n".join([*lines, self.policy, "end"])

    def switchport(self):
        mode = "static access" if self.mode == "access" else "trunk"
        oper = mode if self.connected and self.enabled else "down"
        return f"""Name: {self.short}
Switchport: Enabled
Administrative Mode: {mode}
Operational Mode: {oper}
Administrative Trunking Encapsulation: dot1q
Access Mode VLAN: {self.access} (test)
Trunking Native Mode VLAN: {self.native} (test)
Voice VLAN: none
Trunking VLANs Enabled: {self.allowed}
Protected: false"""

    def answers(self):
        link = "up, line protocol is up (connected)" if self.connected else "down, line protocol is down (notconnect)"
        if not self.enabled:
            link = "administratively down, line protocol is down (disabled)"
        return {"terminal length 0": "", "show version": VERSION,
                "show vlan brief": VLANS, "show vlan dot1q tag native": "dot1q native vlan tagging is disabled",
                "show interfaces " + self.name: self.name + " is " + link,
                f"show interfaces {self.name} switchport": self.switchport(),
                "show running-config interface " + self.name: self.running()}

    def apply(self, cmd):
        self.writes.append(cmd)
        if cmd in self.deny:
            return "% Command rejected: private switch data"
        if cmd == self.skip:
            return ""
        if cmd in ("shutdown", "no shutdown"):
            self.enabled = cmd != "shutdown"
        elif cmd in ("switchport mode access", "switchport mode trunk"):
            self.mode = cmd.split()[-1]
        elif cmd.startswith("switchport access vlan "):
            self.access = cmd.split()[-1]
        elif cmd.startswith("switchport trunk native vlan "):
            self.native = cmd.split()[-1]
        elif cmd.startswith("switchport trunk allowed vlan "):
            self.allowed = cmd.split()[-1]
        elif cmd == "no switchport access vlan":
            self.access = "1"
        elif cmd == "no switchport trunk native vlan":
            self.native = "1"
        elif cmd == "no switchport trunk allowed vlan":
            self.allowed = "ALL"
        else:
            return "% Invalid input"
        if cmd == self.race:
            self.description = "operator edit"
        self.history.append((self.mode, self.access, self.native, self.allowed))
        return ""

    async def handle(self, process):
        prompt = ""
        process.stdout.write("\r\nswitch#")
        while (cmd := await self.readline(process)) is not None:
            self.lines.append(cmd)
            out = ""
            if cmd in self.override:
                out = self.override[cmd]
            elif cmd == "configure terminal" and not prompt:
                prompt = "(config)"
            elif cmd == "interface " + self.name and prompt == "(config)":
                prompt = "(config-if)"
            elif cmd == "end":
                prompt = ""
            elif cmd.startswith("do show ") and prompt == "(config-if)":
                out = self.answers().get(cmd[3:], "% Invalid input")
            elif prompt == "(config-if)":
                out = self.apply(cmd)
                if cmd == self.disconnect:
                    process.exit(1)
                    return
            elif cmd.endswith(" switchport") and self.writes and self.lagging:
                out, self.lagging = self.lagging, None
            else:
                out = self.answers().get(cmd, "% Invalid input")
            process.stdout.write(f"{cmd}\r\n{out}\r\nswitch{prompt}#")


class TestPortCLI(unittest.TestCase):
    def setUp(self):
        self.loop, self.sw = Loop(), Switch()
        self.addCleanup(self.loop.close)
        self.loop.run(self.sw.start())
        self.addCleanup(self.loop.stop, self.sw.server)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pins = pin.Pins(directory.name, repin=False)
        self.cli = PortCLI("127.0.0.1", "operator", "test", self.pins,
                           self.sw.key.get_fingerprint("sha256"), port=self.sw.port)

    def test_recheck_controller_immediately_before_mutation(self):
        def changed():
            raise PowerError("controller changed")
        with self.assertRaisesRegex(PowerError, "controller changed"):
            self.cli.change(PORT, ACCESS, TRUNK, guard=changed)
        self.assertIn("interface " + PORT, self.sw.lines)
        self.assertFalse(self.sw.writes)

    def test_access_trunk_restore_and_noop(self):
        self.assertEqual(self.cli.inspect(PORT), ACCESS)
        before = self.sw.running()
        self.cli.change(PORT, ACCESS, ACCESS)
        self.assertNotIn("configure terminal", self.sw.lines)
        self.sw.lines.clear()
        self.cli.change(PORT, ACCESS, TRUNK)
        self.assertEqual(self.sw.logins, 3)  # one connection per call
        self.assertEqual(self.sw.writes, ["switchport trunk native vlan 20", "switchport trunk allowed vlan 10,20-22",
                                          "switchport mode trunk", "no switchport access vlan"])
        self.assertEqual(self.sw.lines.count("show interfaces " + PORT), 2)
        self.assertEqual(self.cli.inspect(PORT), TRUNK)
        self.cli.change(PORT, TRUNK, ACCESS)
        self.assertEqual(self.sw.writes[4:], ["switchport access vlan 10", "switchport mode access",
                                             "no switchport trunk native vlan", "no switchport trunk allowed vlan"])
        self.assertEqual(self.sw.running(), before)
        self.assertFalse(any(mode == "trunk" and allowed == "ALL" for mode, _, _, allowed in self.sw.history))
        self.assertNotIn("write memory", self.sw.lines)

    def test_change_native_keeps_only_common_tags(self):
        self.cli.change(PORT, ACCESS, TRUNK)
        self.sw.writes.clear()
        other = Profile(True, 10, frozenset({20, 22, 40}))
        self.cli.change(PORT, TRUNK, other)
        self.assertEqual(self.sw.writes, ["switchport trunk allowed vlan 22", "switchport trunk native vlan 10",
                                          "switchport trunk allowed vlan 10,20,22,40"])
        self.cli.change(PORT, other, Profile(True, 1, frozenset({30})))
        self.assertEqual(self.sw.writes[3:], ["switchport trunk allowed vlan none", "no switchport trunk native vlan",
                                             "switchport trunk allowed vlan 1,30"])

    def test_admin_only_and_default_vlan_on_disconnected_module_ports(self):
        self.sw.connected = False
        for prefix, short in (("GigabitEthernet", "Gi"), ("TenGigabitEthernet", "Te")):
            name = self.sw.name = prefix + "3/1/4"
            self.sw.short = short + "3/1/4"
            self.sw.writes.clear()
            off = ACCESS._replace(enabled=False)
            self.cli.change(name, ACCESS, off)
            self.assertEqual(self.cli.inspect(name), off)
            self.cli.change(name, off, ACCESS)
            self.assertEqual(self.sw.writes, ["shutdown", "no shutdown"])
            default = ACCESS._replace(native=1)
            self.cli.change(name, ACCESS, default)
            self.cli.change(name, default, ACCESS)
            self.assertEqual(self.sw.writes[2:], ["no switchport access vlan", "switchport access vlan 10"])

    def test_combined_disable_first_enable_last(self):
        off = TRUNK._replace(enabled=False)
        self.cli.change(PORT, ACCESS, off)
        self.cli.change(PORT, off, ACCESS)
        self.assertEqual((self.sw.writes[0], self.sw.writes[-1]), ("shutdown", "no shutdown"))

    def test_validation_before_login(self):
        with self.assertRaises(PowerError):
            self.cli.set_mode(PORT, "auto", "off")
        for name in ("Gi3/0/31", PORT + "\n", PORT + ",32", PORT + " ?", "GigabitEthernet1/0/49",
                     "TenGigabitEthernet1/0/1", "GigabitEthernet1/1/5", "TenGigabitEthernet9/1/1",
                     "GigabitEthernet3/1/01", "Port-channel1", 3):
            with self.subTest(name=name), self.assertRaises(PowerError):
                self.cli.change(name, ACCESS, TRUNK)
        for v in (None, tuple(ACCESS), ACCESS._replace(native="10\nend"), ACCESS._replace(native=True),
                  ACCESS._replace(native=1002), ACCESS._replace(native=4095), ACCESS._replace(enabled=1),
                  ACCESS._replace(tagged={20}), ACCESS._replace(tagged=frozenset({True})),
                  ACCESS._replace(tagged=frozenset({10})), ACCESS._replace(tagged=frozenset(range(20, 37)))):
            with self.subTest(profile=v), self.assertRaises(PowerError):
                self.cli.change(PORT, ACCESS, v)
        self.cli.fingerprint = asyncssh.generate_private_key("ssh-ed25519").get_fingerprint("sha256")
        with self.assertRaises(PowerError):
            self.cli.change(PORT, ACCESS, TRUNK)
        self.assertEqual(self.sw.logins, 0)

    def test_stale_unsupported_or_inactive_never_enters_configuration(self):
        with self.assertRaises(PowerError):
            self.cli.change(PORT, TRUNK, ACCESS)
        run, show = "show running-config interface " + PORT, f"show interfaces {PORT} switchport"
        for line in ("channel-group 2 mode active", "switchport voice vlan 21", "switchport mode trunk",
                     "switchport access vlan 20", "switchport trunk allowed vlan 10,20", "switchport protected",
                     "switchport trunk native vlan 30", "ip access-group 1 in", "switchport mode dynamic auto"):
            self.sw.policy = " " + line
            with self.subTest(policy=line), self.assertRaises(PowerError):
                self.cli.change(PORT, ACCESS, TRUNK)
        self.sw.policy = ""
        for cmd, output in (("show version", VERSION.replace("48P", "24P")),
                            ("show vlan brief", VLANS.replace("22 vlan22 active", "22 vlan22 suspend")),
                            ("show vlan brief", VLANS.replace("22 vlan22 active", "22 vlan22 active suspend")),
                            ("show vlan brief", VLANS.replace("21 vlan21 active", "")),
                            ("show vlan brief", VLANS + "\n10 vlan10 active"),
                            ("show vlan dot1q tag native", "dot1q native vlan tagging is enabled"),
                            ("show interfaces " + PORT, PORT + " is down, line protocol is down (err-disabled)"),
                            (run, self.sw.running().replace("switchport mode access", "")),
                            (run, self.sw.running().replace("end", "")),
                            (show, self.sw.switchport().replace("Gi3/0/31", "Gi3/0/32")),
                            (show, self.sw.switchport().replace("static access", "dynamic auto")),
                            (show, self.sw.switchport().replace("VLAN: 10", "VLAN: 20")),
                            (show, self.sw.switchport().replace("10 (test)", "10 (Inactive)")),
                            (show, self.sw.switchport() + "\nCapture Mode Enabled"),
                            (show, self.sw.switchport() + "\nName: Gi3/0/31")):
            self.sw.override = {cmd: output}
            with self.subTest(cmd=cmd, output=output), self.assertRaises(PowerError):
                self.cli.change(PORT, ACCESS, TRUNK)
        self.assertNotIn("configure terminal", self.sw.lines)

    def test_changed_while_entering_configuration(self):
        for command, answer in (("do show running-config interface " + PORT,
                                 self.sw.running().replace("Test link", "new description")),
                                ("do show vlan brief", VLANS.replace("22 vlan22 active", "")),
                                ("do show vlan dot1q tag native", "dot1q native vlan tagging is enabled")):
            self.sw.override = {command: answer}
            with self.subTest(command=command), self.assertRaises(PowerError):
                self.cli.change(PORT, ACCESS, TRUNK)
            self.assertIn(command, self.sw.lines)
        self.assertEqual(self.sw.writes, [])

    def test_readback_of_the_filter_required_before_activating_a_trunk(self):
        self.sw.skip = "switchport trunk allowed vlan 10,20-22"
        with self.assertRaisesRegex(PowerError, "original profile verified"):
            self.cli.change(PORT, ACCESS, TRUNK)
        self.assertNotIn("switchport mode trunk", self.sw.writes)
        self.assertEqual(self.cli.inspect(PORT), ACCESS)

    def test_intermediate_trunk_filter_restored_when_native_change_rejected(self):
        self.cli.change(PORT, ACCESS, TRUNK)
        original = self.sw.running()
        self.sw.writes.clear()
        self.sw.deny = {"switchport trunk native vlan 30"}
        with self.assertRaisesRegex(PowerError, "original profile verified"):
            self.cli.change(PORT, TRUNK, Profile(True, 30, frozenset({40})))
        self.assertEqual(self.sw.writes, ["switchport trunk allowed vlan none", "switchport trunk native vlan 30",
                                          "switchport trunk allowed vlan 10,20-22"])
        self.assertEqual(self.sw.running(), original)

    def test_unsuitable_trunks(self):
        self.sw.mode, self.sw.access = "trunk", "1"
        for allowed in ("ALL", "all", "none", "1", "10,20", "1,1,2", "1-4094", "1-0", "1-2,", "1,1003"):
            self.sw.allowed = allowed
            with self.subTest(allowed=allowed), self.assertRaises(PowerError):
                self.cli.inspect(PORT)
        self.sw.allowed = "1,20"
        self.sw.override = {f"show interfaces {PORT} switchport": self.sw.switchport().replace("1,20", "1,20,21")}
        with self.assertRaises(PowerError):
            self.cli.inspect(PORT)

    def test_refusal_and_silent_ignore_restore_known_partial_state(self):
        before = self.sw.running()
        for deny, skip in (({"no switchport access vlan"}, None), (set(), "switchport mode trunk")):
            self.sw.deny, self.sw.skip = deny, skip
            self.sw.writes.clear()
            with self.assertRaisesRegex(PowerError, "original profile verified") as caught:
                self.cli.change(PORT, ACCESS, TRUNK)
            self.assertNotIn("private", str(caught.exception))
            self.assertEqual(self.sw.writes.count("switchport mode trunk"), 1)
            self.assertEqual(self.sw.running(), before)
            self.assertFalse(any(mode == "trunk" and allowed == "ALL" for mode, _, _, allowed in self.sw.history))

    def test_rejected_rollback_stops(self):
        self.sw.deny = {"no switchport access vlan", "switchport mode access"}
        with self.assertRaisesRegex(PowerError, "rollback incomplete"):
            self.cli.change(PORT, ACCESS, TRUNK)
        self.assertEqual(self.sw.writes.count("switchport mode access"), 1)
        self.assertNotIn("no switchport trunk allowed vlan", self.sw.writes)

    def test_lost_reply_and_concurrent_edit_stop_without_writing_again(self):
        for event in ("race", "disconnect"):
            self.sw.race = self.sw.disconnect = None
            self.sw.native, self.sw.policy = "1", ""
            self.sw.writes.clear()
            setattr(self.sw, event, "switchport trunk native vlan 20")
            with self.subTest(event=event), self.assertRaises(PowerError):
                self.cli.change(PORT, ACCESS, TRUNK)
            self.assertEqual(self.sw.writes, ["switchport trunk native vlan 20"])
        self.assertEqual(self.sw.logins, 2)

    def test_stale_post_read_only_repeats_shows(self):
        self.sw.lagging = self.sw.switchport()
        self.cli.change(PORT, ACCESS, ACCESS._replace(enabled=False))
        self.assertEqual(self.sw.writes, ["shutdown"])
        self.assertEqual(self.sw.lines.count("show interfaces " + PORT), 3)

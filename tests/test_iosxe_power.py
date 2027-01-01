"""PoE operations against an in-process IOS CLI over real SSH on loopback."""

import tempfile
import unittest

import asyncssh

import tests.util  # noqa: F401
from tests.test_cmdssh import FakeIOS, Loop

import iosxe_power
import pin


PORT = "GigabitEthernet3/0/31"
VERSION = """Cisco IOS XE Software, Version 16.12.11
Switch Ports Model           SW Version  SW Image               Mode
------ ----- -----           ----------  ----------             ----
*    1 56    WS-C3850-48T    16.12.11    CAT3K_CAA-UNIVERSALK9 INSTALL
     3 56    WS-C3850-48P-S  16.12.11    CAT3K_CAA-UNIVERSALK9 INSTALL"""
ACCESS = """Name: Gi3/0/31
Switchport: Enabled
Administrative Mode: dynamic auto
Operational Mode: static access"""
CHECKS = ["show interfaces " + PORT, f"show interfaces {PORT} switchport",
          "show running-config interface " + PORT, "show power inline " + PORT]


class VirtualSwitch(FakeIOS):
    def __init__(self):
        super().__init__()
        self.key = asyncssh.generate_private_key("ssh-ed25519")
        self.logins, self.off, self.ignore, self.lag = 0, False, False, False
        self.policy, self.override = "", {}

    async def start(self):
        class Login(asyncssh.SSHServer):
            def password_auth_supported(server):
                return True

            def validate_password(server, username, password):
                self.logins += 1
                return True

        self.server = await asyncssh.listen(
            "127.0.0.1", 0, server_host_keys=[self.key], process_factory=self.handle,
            encoding="utf-8", line_editor=False, server_factory=Login)
        self.port = self.server.sockets[0].getsockname()[1]

    def answers(self):
        link = "down, line protocol is down (notconnect)" if self.off else "up, line protocol is up (connected)"
        power = " power inline never\n" if self.off else ""
        return {
            "show version": VERSION,
            CHECKS[0]: f"{PORT} is {link}\n  Hardware is Gigabit Ethernet",
            CHECKS[1]: ACCESS.replace("Mode: static access", "Mode: down") if self.off else ACCESS,
            CHECKS[2]: f"Building configuration...\n!\ninterface {PORT}\n{self.policy}{power}end",
            CHECKS[3]: "Gi3/0/31 off off 0.0 n/a n/a 30.0" if self.off else "Gi3/0/31 auto on 7.0 Ieee PD 3 30.0",
            "terminal length 0": "",
        }

    async def handle(self, process):
        prompt = ""
        process.stdout.write("\r\nswitch#")
        while (cmd := await self.readline(process)) is not None:
            self.lines.append(cmd)
            out = ""
            if cmd == CHECKS[3] and self.off and self.lag:
                self.lag = False
                out = "Gi3/0/31 auto on 7.0 Ieee PD 3 30.0"
            elif cmd in self.override:
                out = self.override[cmd]
            elif cmd == "configure terminal" and not prompt:
                prompt = "(config)"
            elif cmd == "interface " + PORT and prompt == "(config)":
                prompt = "(config-if)"
            elif cmd in ("power inline auto", "power inline never") and prompt == "(config-if)":
                if not self.ignore:
                    self.off = cmd == "power inline never"
            elif cmd == "end":
                prompt = ""
            else:
                out = self.answers().get(cmd, "% Invalid input")
            process.stdout.write(f"{cmd}\r\n{out}\r\nswitch{prompt}#")


class TestPowerCLI(unittest.TestCase):
    def setUp(self):
        self.loop, self.switch = Loop(), VirtualSwitch()
        self.addCleanup(self.loop.close)
        self.loop.run(self.switch.start())
        self.addCleanup(self.loop.stop, self.switch.server)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pins = pin.Pins(directory.name, repin=False)
        self.cli = self.client(self.switch.key)

    def client(self, key):
        return iosxe_power.PowerCLI("127.0.0.1", "operator", "test", self.pins,
                                    key.get_fingerprint("sha256"), port=self.switch.port)

    def test_recheck_owner_after_ssh_preflight(self):
        def changed():
            raise iosxe_power.PowerError("controller changed")

        with self.assertRaisesRegex(iosxe_power.PowerError, "controller changed"):
            self.cli.set_mode(PORT, "auto", "off", guard=changed)
        self.assertIn("interface " + PORT, self.switch.lines)
        self.assertNotIn("power inline never", self.switch.lines)

    def test_change_and_restore(self):
        self.assertEqual(self.cli.read(PORT), "auto")
        self.assertTrue(self.pins.expected(f"ssh 127.0.0.1:{self.switch.port}"))
        for before, after, cmd in (("auto", "off", "power inline never"), ("off", "auto", "power inline auto")):
            self.switch.lines.clear()
            self.cli.set_mode(PORT, before, after)
            self.assertEqual(self.switch.lines, ["terminal length 0", "show version", *CHECKS, "configure terminal",
                                                 "interface " + PORT, cmd, "end", *CHECKS])
            self.assertEqual(self.cli.read(PORT), after)

    def test_only_reread_stale_status(self):
        self.switch.lag = True
        self.cli.set_mode(PORT, "auto", "off")
        self.assertEqual(self.switch.lines.count("power inline never"), 1)
        self.assertEqual(self.switch.lines.count(CHECKS[3]), 3)

    def test_empty_default_port_is_still_auto(self):
        self.switch.override = {CHECKS[0]: PORT + " is down, line protocol is down (notconnect)",
                                CHECKS[1]: ACCESS.replace("static access", "down"),
                                CHECKS[3]: "Gi3/0/31 auto off 0.0 n/a n/a 30.0",
                                "show version": VERSION.replace("48P-S", "48P")}
        self.assertEqual(self.cli.read(PORT), "auto")

    def test_a_cycle_needs_delivery_on_the_cli_too(self):
        self.switch.override[CHECKS[3]] = "Gi3/0/31 auto off 0.0 n/a n/a 30.0"
        with self.assertRaisesRegex(iosxe_power.PowerError, "no power delivery"):
            self.cli.set_mode(PORT, "auto", "off", before_write=lambda: self.fail("armed recovery"))
        self.assertNotIn("configure terminal", self.switch.lines)

    def test_wrong_fingerprint_before_password_including_first_use(self):
        wrong = self.client(asyncssh.generate_private_key("ssh-ed25519"))
        with self.assertRaises(iosxe_power.PowerError):
            wrong.read(PORT)
        self.assertEqual(self.switch.logins, 0)
        self.assertFalse(self.pins.pins)
        self.cli.read(PORT)
        with self.assertRaises(iosxe_power.PowerError):
            wrong.read(PORT)
        self.assertEqual(self.switch.logins, 1)
        self.pins.repin = True
        with self.assertRaises(iosxe_power.PowerError):
            self.cli.read(PORT)
        self.assertEqual(self.switch.logins, 1)

    def test_no_arbitrary_interface_or_mode(self):
        for name in ("Gi3/0/31", PORT + "\n", PORT + ",32", PORT + " ?",
                     "GigabitEthernet1/1/1", "GigabitEthernet0/0", "GigabitEthernet1/0/49"):
            with self.assertRaises(iosxe_power.PowerError):
                self.cli.read(name)
        for desired in ("never", "auto", "off\nend", None):
            with self.assertRaises(iosxe_power.PowerError):
                self.cli.set_mode(PORT, "auto", desired)
        self.assertEqual(self.switch.logins, 0)

    def test_wrong_member_access_or_power_state(self):
        for cmd, output in (
                ("show version", VERSION.replace("48P-S", "24P")),
                ("show version", VERSION.replace("48P-S", "48T")),
                ("show version", VERSION.replace("16.12.", "17.12.")),
                (CHECKS[0], PORT + " is down, line protocol is down (err-disabled)"),
                (CHECKS[1], ACCESS.replace("static access", "trunk")),
                (CHECKS[1], ACCESS.replace("31", "32")),
                (CHECKS[2], "interface " + PORT),
                (CHECKS[3], "Gi3/0/31 auto power-deny 0.0 n/a n/a 30.0"),
                (CHECKS[3], "Gi3/0/31 auto on 7.0 Cisco AP 3 30.0"),
                (CHECKS[3], "Gi3/0/31 auto on 7.0 Ieee PD 3 12.0"),
                (CHECKS[3], "Gi3/0/31 off off 0.0 n/a n/a 30.0"),
                (CHECKS[3], "Gi3/0/32 auto on 7.0 Ieee PD 3 30.0")):
            self.switch.override = {cmd: output}
            with self.subTest(output=output), self.assertRaises(iosxe_power.PowerError):
                self.cli.set_mode(PORT, "auto", "off")
        self.assertNotIn("configure terminal", self.switch.lines)

    def test_no_overwrite(self):
        with self.assertRaises(iosxe_power.PowerError):
            self.cli.set_mode(PORT, "off", "auto")
        for line in ("channel-group 2 mode active", "switchport mode trunk", "shutdown", "power inline static",
                     "power inline auto max 12000", "power inline port priority high", "switchport protected"):
            self.switch.policy = f" {line}\n"
            with self.subTest(line=line), self.assertRaises(iosxe_power.PowerError):
                self.cli.set_mode(PORT, "auto", "off")
        self.assertNotIn("configure terminal", self.switch.lines)

    def test_arm_recovery_only_immediately_before_write(self):
        calls = []

        def arm():
            calls.append(self.switch.lines[-1])

        self.switch.off = True   # operator turned off the port after SNMP preflight
        with self.assertRaises(iosxe_power.PowerError):
            self.cli.set_mode(PORT, "auto", "off", before_write=arm)
        self.switch.off = False
        self.switch.override = {"interface " + PORT: "% not authorized"}
        with self.assertRaises(iosxe_power.PowerError):
            self.cli.set_mode(PORT, "auto", "off", before_write=arm)
        self.assertEqual(calls, [])
        self.switch.override.clear()
        self.cli.set_mode(PORT, "auto", "off", before_write=arm)
        self.assertEqual(calls, ["interface " + PORT])
        self.assertTrue(self.switch.off)

    def test_failed_journal_never_cuts_power(self):
        def fail():
            raise OSError("private path")

        with self.assertRaises(iosxe_power.PowerError) as caught:
            self.cli.set_mode(PORT, "auto", "off", before_write=fail)
        self.assertNotIn("private path", str(caught.exception))
        self.assertNotIn("power inline never", self.switch.lines)
        self.assertFalse(self.switch.off)

    def test_error_and_unconfirmed_change(self):
        self.switch.override = {"power inline never": "% Command rejected: private detail"}
        with self.assertRaises(iosxe_power.PowerError) as caught:
            self.cli.set_mode(PORT, "auto", "off")
        self.assertNotIn("private detail", str(caught.exception))
        self.switch.override.clear()
        self.switch.ignore = True
        with self.assertRaisesRegex(iosxe_power.PowerError, "readback"):
            self.cli.set_mode(PORT, "auto", "off")
        self.assertEqual(self.switch.lines.count("power inline never"), 2)

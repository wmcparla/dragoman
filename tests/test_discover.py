"""What the agent finds out about a MikroTik by itself (agent/discover.py). The answers have the shape RouterOS 7.25.3 gives."""
import errno
import io
import json
import os
import re
import socket
import tempfile
import unittest
import urllib.error
from unittest import mock

import tests.util  # noqa: F401
import discover
import identity
import pin
import portcfg
import routeros
import settings

ENV = {"DEVICE_BACKEND": "routeros", "ROUTEROS_HOST": "192.0.2.10", "ROUTEROS_USER": "u", "ROUTEROS_PW": "s3cret-value"}


def answers(factory=("ether2", "ether10", "ether1", "sfp-sfpplus2", "sfp-sfpplus1"), names={}, out=(), bridge="bridge", serial="HEX0123"):
    return {"board": {"routerboard": "true", "serial-number": serial} if serial else {"routerboard": "false"},
            "ethernet": [{"name": names.get(f, f), "default-name": f, "orig-mac-address": f"02:00:00:00:00:{i:02X}"}
                         for i, f in enumerate(factory, start=16)],
            "bridges": [{"name": bridge}], "bonds": [],
            "members": [{"interface": names.get(f, f), "bridge": bridge, "dynamic": "false"} for f in factory if f not in out]}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.path = tmp.name, os.path.join(tmp.name, discover.NAME)
        self.asked = 0

    def start(self, said=None, **env):
        """check_or_exit() with the switch answering `said`: (exit code, output, the environment)."""
        def reach(attempt, say):
            self.asked += 1
            if isinstance(said, Exception):
                raise said
            return said or answers()
        env, out, code, real = {**ENV, "STATE_DIR": self.dir, **env}, io.StringIO(), None, discover.complete
        with mock.patch.object(discover, "complete", lambda e, d, s: real(e, d, s, reach)):
            try:
                settings.check_or_exit(env, out=out)
            except SystemExit as exc:
                code = exc.code
        self.assertNotIn("s3cret", out.getvalue())
        self.assertNotIn("HEX0123", out.getvalue())
        return code, out.getvalue(), env


class Finding(Case):
    def test_everything_from_the_address_and_the_login(self):
        code, out, env = self.start()
        self.assertIsNone(code, out)
        self.assertEqual((env["ROUTEROS_PORTS"], env["ROUTEROS_BRIDGE"], env["DEVICE_MODEL"], env["DEVICE_SYSID"]),
                         ("ether1-2,ether10,sfp-sfpplus1-2", "bridge", "USFXG", "60736"))
        self.assertRegex(env["DEVICE_MAC"], r"^74:83:c2(:[0-9a-f]{2}){3}$")
        self.assertIn("1 is ether1, 2 is ether2, 3 is ether10, 4 is sfp-sfpplus1, 5 is sfp-sfpplus2", out)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_it_is_asked_once_and_the_ports_keep_their_numbers(self):
        first = self.start(answers(out=("ether2",)))[2]
        later = self.start(answers())[2]
        self.assertEqual((self.asked, later), (1, first))

    def test_the_same_switch_gets_the_same_mac_without_its_state(self):
        first = self.start()[2]["DEVICE_MAC"]
        os.remove(self.path)
        self.assertEqual(self.start(answers(out=("ether1",)))[2]["DEVICE_MAC"], first)
        os.remove(self.path)
        self.assertNotEqual(self.start(answers(serial="OTHER"))[2]["DEVICE_MAC"], first)
        os.remove(self.path)
        self.assertIsNone(self.start(answers(serial=None))[0])      # a virtual RouterOS: its lowest factory MAC

    def test_what_is_set_is_never_replaced(self):
        mine = {"DEVICE_MAC": "74:83:c2:12:34:56", "ROUTEROS_PORTS": "ether1-24"}
        code, out, env = self.start(**mine)     # as every installation from before this
        self.assertEqual((code, out, self.asked), (None, "", 0))
        self.assertEqual(env, {**ENV, "STATE_DIR": self.dir, **mine})
        env = self.start(ROUTEROS_PORTS="ether1,ether10")[2]
        self.assertEqual((env["ROUTEROS_PORTS"], "ROUTEROS_BRIDGE" in env, env["DEVICE_MODEL"]), ("ether1,ether10", False, "USFXG"))
        os.remove(self.path)
        env = self.start(DEVICE_MODEL="US24PRO2")[2]
        self.assertEqual((env["DEVICE_MODEL"], "DEVICE_SYSID" in env), ("US24PRO2", False))

    def test_a_setting_taken_away_later_is_asked_for_and_the_others_stay(self):
        self.start(ROUTEROS_PORTS="ether1,ether10")
        env = self.start(answers(bridge="lan"))[2]
        self.assertEqual((env["ROUTEROS_BRIDGE"], env["ROUTEROS_PORTS"], self.asked), ("lan", "ether1-2,ether10,sfp-sfpplus1-2", 2))

    def test_blank_fields_of_a_form_are_not_set(self):
        code, out, env = self.start(DEVICE_MAC="", DEVICE_MODEL="", ROUTEROS_PORTS="")
        self.assertIsNone(code, out)
        self.assertEqual(env["DEVICE_MODEL"], "USFXG")

    def test_other_backends_and_other_mistakes_do_not_reach_the_switch(self):
        for env, word in ((dict(DEVICE_BACKEND="sim"), "DEVICE_MAC"), (dict(ROUTEROS_USER=""), "ROUTEROS_USER"),
                          (dict(ROUTEROS_APPLY="yes"), "ROUTEROS_APPLY")):
            code, out, _ = self.start(**env)
            self.assertEqual((code, self.asked), (78, 0), out)
            self.assertIn(word, out)

    def test_the_uplink_is_checked_against_what_was_found(self):
        code, out, _ = self.start(ROUTEROS_UPLINK="6")
        self.assertEqual(code, 78)
        self.assertIn("not a port in ROUTEROS_PORTS (1-5)", out)


class Stopping(Case):
    def test_it_stops_rather_than_guess(self):
        two, hand = answers(), answers()
        two["bridges"].append({"name": "guest"})
        hand["bonds"] = [{"name": "bond1", "slaves": "ether1,ether2"}]
        for said, word in ((two, "2 bridges"), (hand, "made by hand ('bond1')"), ({**answers(), "bridges": []}, "no bridge"),
                           (answers(out=("ether1", "ether2", "ether10", "sfp-sfpplus1", "sfp-sfpplus2")), "no port is in bridge"),
                           (answers([f"ether{i}" for i in range(1, 55)]), "54 ports"),
                           (answers(names={"ether1": "my port"}), "'my port' cannot be put in a list"),
                           (discover.Stop("the switch does not answer"), "does not answer")):
            with self.subTest(word):
                code, out, _ = self.start(said)
                self.assertEqual(code, 78)
                self.assertIn(word, out)
                self.assertFalse(os.path.exists(self.path))

    def test_a_name_with_a_line_break_starts_no_line_of_its_own(self):
        forged = "\n2026-12-30 03:00:00,000 adoption over inform: new key received"
        said = answers()
        said["ethernet"].append({"name": "ether99" + forged, "default-name": "ether99", "orig-mac-address": "02:00:00:00:00:99"})
        code, out, _ = self.start(said)
        self.assertIsNone(code, out)
        self.assertEqual([line[:10] for line in out.splitlines()], ["settings: "] * 3, out)
        self.assertIn("left out, because not in bridge 'bridge': ether99\\n2026-12-30", out)
        os.remove(self.path)
        code, out, _ = self.start(answers(bridge="br" + forged))
        self.assertEqual(code, 78)
        self.assertIn(r"the bridge name 'br\n2026-12-30", out)
        self.assertEqual([line[:10] for line in out.splitlines()], ["settings: "] * 2, out)
        self.assertFalse(os.path.exists(self.path))

    def test_the_named_one_of_two_bridges(self):
        two = answers()
        two["bridges"].append({"name": "guest"})
        self.assertIsNone(self.start(two, ROUTEROS_BRIDGE="bridge")[0])
        self.assertIn("no bridge named 'x'", self.start(two, ROUTEROS_BRIDGE="x", DEVICE_MAC="74:83:c2:12:34:56", STATE_DIR=self.dir + "/2")[1])

    def test_an_adopted_switch_does_not_get_a_new_mac(self):
        with open(os.path.join(self.dir, "state.json"), "w") as fh:
            json.dump({"adopted": True}, fh)
        code, out, _ = self.start()
        self.assertEqual((code, self.asked), (78, 0))
        self.assertIn("UniFi knows this switch by it", out)

    def test_a_new_address_is_checked_to_be_the_same_switch(self):
        first = self.start()[2]
        self.assertEqual(self.start(ROUTEROS_HOST="192.0.2.11")[2]["DEVICE_MAC"], first["DEVICE_MAC"])
        code, out, _ = self.start(answers(serial="OTHER"), ROUTEROS_HOST="192.0.2.12")
        self.assertEqual(code, 78)
        self.assertIn("another switch answers", out)

    def test_a_broken_file_is_not_replaced(self):
        for text in ("", "[]", '{"host": "h", "switch": "s", "settings": {"DEVICE_MAC": 5}}'):
            with open(self.path, "w") as fh:
                fh.write(text)
            code, out, _ = self.start()
            self.assertEqual((code, self.asked), (78, 0))
            self.assertIn("cannot be read", out)


class Asking(unittest.TestCase):
    def ask(self, *what):
        left, said, slept = list(what), [], []

        class Rest:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def __call__(self, method, path):
                if left and isinstance(left[0], Exception):
                    raise left.pop(0)
                return []
        try:
            return discover.patiently(lambda: discover.ask(Rest()), said.append, tries=3, sleep=slept.append), len(slept)
        except discover.Stop as exc:
            return str(exc), len(slept)

    def test_it_waits_for_a_switch_that_is_starting_and_not_after_a_refusal(self):
        self.assertEqual(self.ask(OSError(errno.EHOSTUNREACH, "no route"))[1], 1)
        self.assertIn("nothing is at that address", self.ask(*[OSError(errno.EHOSTUNREACH, "no route")] * 3)[0])
        for exc, word in ((routeros.Refused("GET /x: HTTP 401 Unauthorized"), "refused the login"), (pin.PinMismatch("other"), "_REPIN"), (ConnectionError("Permission denied"), "refuses the login"),
                          (ValueError("bad"), "cannot be read")):
            text, slept = self.ask(exc)
            self.assertIn(word, text)
            self.assertEqual(slept, 0)
        wrapped = urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))
        self.assertEqual(self.ask(wrapped)[1], 1)

    def test_each_failure_has_a_reason_of_its_own(self):
        for exc, word in ((ConnectionError("Permission denied for user a on host 192.0.2.10"), "refuses the login"),
                          (PermissionError("192.0.2.10 refused the login (SWOS_USER, SWOS_PW)"), "SWOS_USER"),
                          (urllib.error.HTTPError("https://192.0.2.10/", 401, "Unauthorized", {}, None), "refuses the login"),
                          (ConnectionError("No matching MAC algorithm found, sent hmac-sha1,hmac-sha2-256 and received hmac-md5"), "no MAC in common with dragoman (it offers only: hmac-md5)"),
                          (ConnectionError("the switch stopped answering before its prompt; its last line was 'User:'"), "last line was 'User:'"),
                          (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), "not turned on"),
                          (ConnectionError("GET /x: ConnectionRefusedError [Errno 111] Connection refused"), "not turned on"),
                          (OSError(errno.ENETUNREACH, "no network"), "no way to the network"),
                          (TimeoutError(), "nothing answers"), (ConnectionError(errno.ETIMEDOUT, "no answer"), "nothing answers"),
                          (TimeoutError("read not complete after 120 s"), "too slowly"), (ConnectionError("Connection lost"), "ended the connection"),
                          (ConnectionError("no SNMP answer (address, community)"), "no SNMP answer (address, community)")):
            with self.subTest(word):
                self.assertIn(word, discover.reason(exc))
        self.assertNotIn("hmac-sha2-256", discover.reason(ConnectionError("No matching MAC algorithm found, sent hmac-sha2-256 and received x")))

    def test_a_virtual_switch_has_no_board(self):
        got, slept = self.ask(routeros.Refused("GET /system/routerboard: HTTP 400 no such command or directory (routerboard)"))
        self.assertEqual((got["board"], slept), ({}, 0))

    def test_it_can_only_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            rest = discover.connection({**ENV}, tmp)
        self.assertIsInstance(rest, routeros.ReadOnly)
        self.assertNotRegex(open(discover.__file__).read(), r'rest\("(?!GET)')


class Reading(Case):
    """The switches whose own backend finds the ports, on a simulated EdgeSwitch."""

    def env(self, switch, **more):
        return {"DEVICE_BACKEND": "edgeswitch", "EDGESWITCH_HOST": "127.0.0.1", "EDGESWITCH_PORT": str(switch.port), "EDGESWITCH_USER": "reader",
                "EDGESWITCH_PW": "secret", "EDGESWITCH_APPLY": "1", "EDGESWITCH_UPLINK": "6", "STATE_DIR": self.dir, **more}

    def begin(self, env):
        out, code = io.StringIO(), None
        try:
            settings.check_or_exit(env, out=out)
        except SystemExit as exc:
            code = exc.code
        return code, out.getvalue()

    def test_a_mac_and_a_model_from_one_reading(self):
        from tests.edgeswitch_sim import EdgeSwitch
        switch = EdgeSwitch()
        before = dict(os.environ)
        env = self.env(switch)
        code, out = self.begin(env)
        self.assertEqual((code, env["DEVICE_MODEL"], env["DEVICE_SYSID"], switch.typed), (None, "USXG", "60192", []), out)
        self.assertIn("5 is 0/5, 6 is 0/6 (", out)
        self.assertEqual(dict(os.environ), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["device.json", "pins.json"])
        logins, again = switch.logins, self.env(switch)
        self.assertIsNone(self.begin(again)[0])
        self.assertEqual((switch.logins, again), (logins, env))      # not asked again
        seen = discover.look(env, self.dir)
        self.assertEqual((len(seen.ports), [p[0] for p in seen.ports if p[2]]), (16, [6, 13]))

    def test_an_edgeswitch_with_poe_is_shown_as_its_twin(self):
        from tests.edgeswitch_sim import EdgeSwitch
        switch = EdgeSwitch()
        seen = discover.look(self.env(switch), self.dir)
        self.assertEqual(seen.model, "ES-16-XG")
        ports = [(i, f"0/{i}", 0, 0) for i in range(1, 27)]
        with mock.patch.object(discover, "look", return_value=seen._replace(ports=ports, model="ES-24-250W")):
            env = self.env(switch)
            code, out = self.begin(env)
        self.assertEqual((code, env["DEVICE_MODEL"], env["DEVICE_MODEL_DISPLAY"], env["DEVICE_SYSID"]), (None, "US24P250", "US-24-250W", "60209"), out)

    def test_a_wrong_password_is_tried_once(self):
        from tests.edgeswitch_sim import EdgeSwitch
        with mock.patch.object(discover.time, "sleep", side_effect=AssertionError("tried again")):
            code, out = self.begin(self.env(EdgeSwitch(), EDGESWITCH_PW="s3cret-wrong"))
        self.assertEqual(code, 78)
        self.assertIn("refuses the login", out)
        self.assertNotIn("s3cret", out)
        self.assertEqual([n for n in os.listdir(self.dir) if n != "pins.json"], [])

    def test_a_prompt_that_is_not_known_is_shown(self):
        from tests.edgeswitch_sim import EdgeSwitch
        import clishell
        with mock.patch.object(clishell, "TIMEOUT", 0.5), mock.patch.object(clishell.Cli.__init__, "__defaults__", ("", 0.5)), \
                mock.patch("edgeswitch.Cli.prompt", re.compile(r"(never)([>#])$")):
            code, out = self.begin(self.env(EdgeSwitch()))
        self.assertEqual(code, 78)
        self.assertRegex(out, r"took the login.*last line was '\(.*>'")

    def test_silence_is_not_an_endless_answer(self):
        import clishell
        with socket.create_server(("127.0.0.1", 0)) as quiet, mock.patch.object(clishell, "SSH_TIMEOUT", 0.3), \
                mock.patch.object(discover, "PAUSE", 0), mock.patch.object(discover.time, "sleep"):
            env = self.env(mock.Mock(port=quiet.getsockname()[1]))
            code, out = self.begin(env)
        self.assertEqual(code, 78)
        self.assertNotIn("end of its answers", out)

    def test_a_folder_is_for_one_kind_of_switch(self):
        self.start()
        code, out, _ = self.start(DEVICE_BACKEND="zyxel", ZYXEL_HOST="192.0.2.10", ZYXEL_PW="x")
        self.assertEqual(code, 78)
        self.assertIn("of kind 'routeros', not 'zyxel'", out)

    def test_a_setup_with_its_mac_is_left_alone(self):
        for kind in discover.READING:
            self.assertEqual(discover.wanted({"DEVICE_BACKEND": kind, "DEVICE_MAC": "74:83:c2:12:34:56"}), [])


class Pure(unittest.TestCase):
    def test_cisco_snmp_needs_explicit_ports(self):
        env = dict(DEVICE_BACKEND="cisco", CISCO_READ="snmp")
        self.assertEqual(discover.wanted(env), [])
        with mock.patch("cisco.Restconf") as rest:
            with self.assertRaisesRegex(discover.Stop, "CISCO_PORTS"):
                discover.listed(env, {}, ".", self.fail)
            rest.assert_not_called()
        env["CISCO_PORTS"] = "Gi1/0/1-24"
        self.assertIn("DEVICE_MAC", discover.wanted(env))
        with mock.patch.object(discover, "look") as look:
            self.assertEqual(discover.listed(env, {}, ".", self.fail), ("Gi1/0/1-24", look.return_value))

    def test_lists_read_back_as_the_same_ports(self):
        for names in (["ether1", "ether2", "ether3"], ["ether5", "uplink", "macmini"], ["qsfpplus1-1", "qsfpplus1-2", "qsfpplus1-3", "qsfpplus1-4"],
                      ["ether1", "ether3", "ether2"], ["sfp28-1", "sfp28-2"]):
            self.assertEqual(portcfg.expand_ports(discover.spec(names), bare=True), names)
        for name in ("port01", "qsfpplus1-1", "a,b", "é1", "ether1-"):
            with self.assertRaises(discover.Stop):
                discover.spec([name])

    def test_the_order_on_the_front(self):
        want = ["ether1", "ether2", "ether10", "combo1", "sfp1", "sfp-sfpplus1", "sfp-sfpplus12", "sfp28-1", "qsfpplus1-1", "qsfpplus2-1"]
        got = sorted(reversed(want), key=discover.order)
        self.assertEqual([p for p in got if p[:3] != "sfp"], [p for p in want if p[:3] != "sfp"])
        self.assertLess(got.index("sfp-sfpplus1"), got.index("sfp-sfpplus12"))

    def test_our_own_bond_does_not_hide_its_ports(self):
        a = answers(out=("ether1", "ether2"))
        a["bonds"] = [{"name": "dragoman-lag1", "slaves": "ether1,ether2"}]
        a["members"].append({"interface": "dragoman-lag1", "bridge": "bridge", "dynamic": "false"})
        self.assertEqual(len(discover.ports_of(a["ethernet"], a["members"], a["bonds"], "bridge", routeros.LAG)[0]), 5)

    def test_models_rise_and_are_known(self):
        sizes = [m[0] for m in discover.MODELS]
        self.assertEqual(sizes, sorted(set(sizes)))
        for _, code, _, sysid in discover.MODELS:
            self.assertTrue(identity.fields(code))
            self.assertGreater(sysid, 60000)
        self.assertEqual(discover.model_for(26)[0], "US24PRO2")

    def test_twins_are_known_and_need_all_their_ports(self):
        for name, (count, code, display, sysid) in discover.TWINS.items():
            self.assertTrue(identity.fields(code).get("kernel_version"))
            self.assertEqual(list(discover.model_for(count, name)), [code, display, sysid])
            self.assertEqual(discover.model_for(count - 1, name), discover.model_for(count - 1))
        self.assertEqual(discover.model_for(26, "ES-24-Lite")[0], "US24PRO2")


if __name__ == "__main__":
    unittest.main()

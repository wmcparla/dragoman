"""The setup command (agent/configure.py, docs/setup.md)."""
import http.server
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from unittest import mock

import tests.util  # noqa: F401
import configure
import discover
import envfile
import portcfg
import settings
from tests.test_discover import answers

SECRET = "s3cret 'value\"$#"


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = tmp.name

    def talk(self, typed, passwords=(SECRET,), certificate=("certificate sha256 ab",), said=None, likely=1, unifi=(True,), uid=None, copied=None):
        """Run it with these answers typed. Each of `certificate` and `unifi` is what one try gives, an exception included."""
        typed, passwords, out = iter(typed), iter(passwords), io.StringIO()

        def pinned(host, folder):
            got = certificate.pop(0)
            if isinstance(got, Exception):
                raise got
            with open(os.path.join(folder, "pins.json"), "w") as fh:
                fh.write("{}")
            return got

        def ask(rest):
            got = said.pop(0) if said else answers()
            if isinstance(got, Exception):
                raise got
            return got

        def look(env, folder, own=None):
            self.looked.append(dict(env))
            if env["DEVICE_BACKEND"] != "routeros" and said:
                raise said.pop(0)
            names = ("ether1", "ether2", "ether10", "sfp-sfpplus1", "sfp-sfpplus2")
            if env["DEVICE_BACKEND"] == "routeros":
                names = portcfg.expand_ports(env["ROUTEROS_PORTS"], bare=True)
            return discover.Look([(i, n, 1000 if i == 1 else 0, 3 if i == 1 else 0) for i, n in enumerate(names, start=1)], likely, None)
        self.looked = []
        spec = {"cisco": "Gi1/0/1-4,Te1/1/1", "junos": "ge-0/0/0-3,xe-0/1/0"}
        certificate, unifi, said = list(certificate), list(unifi), list(said or [])
        with mock.patch.object(configure, "fingerprint", pinned), mock.patch.object(discover, "ask", ask), mock.patch.object(discover, "front_ports", lambda env, *a: (spec[env["DEVICE_BACKEND"]], None)), \
                mock.patch.object(configure, "name_of", lambda *a: "rack-switch"), mock.patch.object(discover, "look", look), \
                mock.patch.object(configure, "controller", side_effect=unifi), mock.patch.object(configure, "OUT", self.out), mock.patch.object(configure, "copying", lambda *a: copied or {}), \
                mock.patch("builtins.input", lambda _: self.next(typed)), mock.patch.object(configure.getpass, "getpass", lambda _: self.next(passwords)), \
                mock.patch.object(configure.logging, "disable"), mock.patch.object(configure.os, "umask"), mock.patch("sys.stdout", out), \
                mock.patch.dict(os.environ, {"DRAGOMAN_VERSION": "0.26.0"}), \
                mock.patch.object(configure.os, "getuid", lambda: os.stat(self.out).st_uid if uid is None else uid), mock.patch.object(configure.os, "chown") as own:
            code = configure.main()
        self.assertNotIn("s3cret", out.getvalue())
        self.owned = [c.args[1:] for c in own.call_args_list]
        return code, out.getvalue()

    @staticmethod
    def next(answers):
        got = next(answers, None)
        if got is None:
            raise EOFError
        if isinstance(got, BaseException):
            raise got
        return got

    def read(self, *path):
        with open(os.path.join(self.out, *path)) as fh:
            return fh.read()


GOOD = ["1", "192.0.2.10", "", "", "", "192.0.2.1"]


class Talking(Case):
    def test_from_an_empty_folder_to_a_setup_that_starts(self):
        code, out = self.talk(GOOD)
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(os.listdir(self.out)), ["compose.yaml", "state"])
        for words in ("certificate sha256 ab", "USW-Flex-XG", "  1  ether1           1000 Mbit/s, 3 devices behind it", "  3  ether10          no link", "A UniFi controller answers", 'Adopt "rack-switch"'):
            self.assertIn(words, out)
        env = {"STATE_DIR": os.path.join(self.out, "state")}
        log = io.StringIO()
        with mock.patch.object(discover, "patiently", side_effect=AssertionError("the switch is not asked again")):
            settings.check_or_exit(env, out=log)
        self.assertNotIn("error", log.getvalue())
        self.assertEqual((env["ROUTEROS_PW"], env["ROUTEROS_UPLINK"], env["ROUTEROS_APPLY"], env["INFORM_URL"], env["DEVICE_HOSTNAME"]),
                         (SECRET, "1", "0", "http://192.0.2.1:8080/inform", "rack-switch"))

    def test_the_files_are_private_and_the_compose_file_has_no_password(self):
        self.talk(GOOD)
        for name in ("switch.env", "device.json"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.out, "state", name)).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.out, "state")).st_mode), 0o700)
        compose = self.read("compose.yaml")
        self.assertNotIn("s3cret", compose)
        for words in ("image: ghcr.io/wmcparla/dragoman:0.26.0\n", f'user: "{os.stat(self.out).st_uid}:{os.getgid()}"', '["./state:/state"]', "read_only: true"):
            self.assertIn(words, compose)

    def test_run_as_root_the_container_is_not(self):
        self.talk(GOOD, uid=0)
        self.assertNotIn("user:", self.read("compose.yaml"))
        self.assertEqual(set(self.owned), {(1000, 1000)})

    def test_every_answer_can_be_given_again(self):
        code, out = self.talk(["0", "16", "1", "bad address!", "192.0.2.10", "y", "", "me", "y", "", "", "9", "x", "5", "192.0.2.300", "192.0.2.3", "n", "192.0.2.2", "n", "192.0.2.1"],
                              passwords=["", " x", "wrong", SECRET], certificate=[OSError("refused"), "certificate sha256 ab"],
                              said=[discover.Stop("the switch refused the login (ROUTEROS_USER, ROUTEROS_PW)"), answers()],
                              unifi=[OSError("no route"), False, True])
        self.assertEqual(code, 0, out)
        self.assertIn("common-name=192.0.2.10", out)
        env = envfile.parse(self.read("state", "switch.env"))[0]
        self.assertEqual((env["ROUTEROS_USER"], env["ROUTEROS_UPLINK"], env["INFORM_URL"]), ("me", "5", "http://192.0.2.1:8080/inform"))

    def test_nothing_is_left_behind_when_it_stops(self):
        for typed, more, word in ((GOOD[:3], {}, "Nothing was written"), (GOOD[:5] + [KeyboardInterrupt()], {}, "Nothing was written"),
                                  (["1", "192.0.2.10", "n"], dict(certificate=[OSError("refused")]), "Nothing was written"),
                                  (GOOD[:3] + ["n"], dict(said=[discover.Stop("the switch has 2 bridges")]), "2 bridges")):
            code, out = self.talk(typed, **more)
            self.assertEqual((code, os.listdir(self.out)), (1, []), out)
            self.assertIn(word, out)

    def test_an_existing_setup_is_never_touched(self):
        for name in ("compose.yaml", "docker-compose.yml", "state"):
            path = os.path.join(self.out, name)
            os.symlink("/nowhere", path)
            code, out = self.talk(GOOD)
            self.assertEqual((code, os.listdir(self.out)), (1, [name]))
            self.assertIn("a folder of its own", out)
            os.remove(path)

    def test_a_folder_that_is_missing_or_not_ours(self):
        with mock.patch.object(configure.os, "access", return_value=False):
            self.assertIn("--user", self.talk(GOOD)[1])
        os.rmdir(self.out)
        self.assertIn("No folder is mounted", self.talk(GOOD)[1])
        os.mkdir(self.out)

    def test_an_uplink_that_is_not_known_has_to_be_named(self):
        code, _ = self.talk(["1", "192.0.2.10", "", "", "", "2", "192.0.2.1"], likely=None)
        self.assertEqual((code, envfile.parse(self.read("state", "switch.env"))[0]["ROUTEROS_UPLINK"]), (0, "2"))


    def test_every_switch_in_the_list(self):
        self.assertEqual({k for _, k, _, _ in configure.SWITCHES}, {"routeros", *discover.READING, *discover.LISTED})
        for i, (_, kind, guide, extra) in enumerate(configure.SWITCHES, start=1):
            with self.subTest(kind):
                self.assertTrue(os.path.isfile(os.path.join(tests.util.ROOT, "docs", guide + ".md")))
                user = [""] if configure.own(kind, "USER") else []
                enable = [""] if envfile.own_name(kind, "ENABLE_PW") in settings.BY_NAME else []
                code, out = self.talk([str(i), "192.0.2.10", *user, *([""] if kind in configure.PORTS else []), "", "192.0.2.1"], passwords=[SECRET, *enable])
                self.assertEqual(code, 0, out)
                env, log = {"STATE_DIR": os.path.join(self.out, "state")}, io.StringIO()
                with mock.patch.object(discover, "look", side_effect=AssertionError("asked again")):
                    settings.check_or_exit(env, out=log)
                self.assertEqual((env["DEVICE_BACKEND"], env[configure.own(kind, "PW")], env[configure.own(kind, "UPLINK")], env["DEVICE_MODEL"]),
                                 (kind, SECRET, "1", "USFXG"))
                self.assertFalse([k for k, v in env.items() if k.endswith("_APPLY") and v != "0"])
                self.assertLessEqual(extra.items(), env.items())
                self.assertEqual(len(self.looked), 1)        # one login is enough
                for root, folders, files in os.walk(self.out, topdown=False):
                    for name in files:
                        os.remove(os.path.join(root, name))
                    for name in folders:
                        os.rmdir(os.path.join(root, name))

    def test_ports_that_were_found_wrong_can_be_put_right(self):
        code, out = self.talk(["11", "192.0.2.10", "", "Gi1/0/x", "Gi1/0/1-4,Te1/1/3", "", "", "192.0.2.1"],
                              passwords=[SECRET, "s3cret-too"])
        self.assertEqual(code, 0, out)
        env = {"STATE_DIR": os.path.join(self.out, "state")}
        settings.check_or_exit(env, out=io.StringIO())
        self.assertEqual((env["CISCO_PORTS"], env["DEVICE_MODEL"], len(self.looked)), ("Gi1/0/1-4,Te1/1/3", "USFXG", 2))
        self.assertEqual([seen["CISCO_ENABLE_PW"] for seen in self.looked], ["s3cret-too"] * 2)
        self.assertEqual(env["CISCO_ENABLE_PW"], "s3cret-too")

    def test_a_port_of_a_mikrotik_can_be_left_out(self):
        code, out = self.talk(["1", "192.0.2.10", "", "ether2,ether10,ether11", "ether2,ether10,sfp-sfpplus1-2", "", "", "192.0.2.1"])
        self.assertEqual(code, 0, out)
        self.assertIn("ether11: not a port in the switch's bridge", out)
        self.assertIn("  1  ether2 ", out)
        env = {"STATE_DIR": os.path.join(self.out, "state")}
        with mock.patch.object(discover, "patiently", side_effect=AssertionError("the switch is not asked again")):
            settings.check_or_exit(env, out=io.StringIO())
        self.assertEqual((env["ROUTEROS_PORTS"], env["ROUTEROS_BRIDGE"], env["DEVICE_MODEL"], len(self.looked)),
                         ("ether2,ether10,sfp-sfpplus1-2", "bridge", "USFXG", 2))

    def test_the_model_goes_by_the_ports_that_are_left(self):
        said = answers()
        said["ethernet"] = [{"name": n, "default-name": n, "orig-mac-address": f"02:00:00:00:01:{i:02x}"} for i, n in
                            enumerate(["ether1"] + [f"sfp-sfpplus{n}" for n in range(1, 25)] + [f"qsfpplus{c}-{n}" for c in (1, 2) for n in range(1, 5)])]
        said["members"] = [{"interface": e["name"], "bridge": "bridge"} for e in said["ethernet"]]
        ports = "sfp-sfpplus1-24,qsfpplus1-1-4,qsfpplus2-1-4"
        code, out = self.talk(["1", "192.0.2.10", "", ports, "", "", "192.0.2.1"], said=[said, said])
        self.assertEqual(code, 0, out)
        self.assertIn(" 33  qsfpplus2-4", out)
        env = {"STATE_DIR": os.path.join(self.out, "state")}
        settings.check_or_exit(env, out=io.StringIO())
        self.assertEqual((env["ROUTEROS_PORTS"], env["DEVICE_MODEL"]), (ports, "USAGGPRO"))

    def test_a_refused_login_can_be_given_again(self):
        code, out = self.talk(["5", "192.0.2.10", "y", "", "192.0.2.1"], passwords=["wrong", SECRET], said=[ValueError("the switch refused the login")])
        self.assertEqual(code, 0, out)
        self.assertIn("docs/zyxel.md", out)

    def test_swos_may_have_no_password(self):
        code, out = self.talk(["2", "192.0.2.10", "", "", "192.0.2.1"], passwords=[""])
        self.assertEqual((code, envfile.parse(self.read("state", "switch.env"))[0]["SWOS_PW"]), (0, ""), out)

    def test_an_enable_password_is_kept(self):
        self.talk(["9", "192.0.2.10", "", "", "192.0.2.1"], passwords=[SECRET, "s3cret-too"])
        self.assertEqual(envfile.parse(self.read("state", "switch.env"))[0]["EDGESWITCH_ENABLE_PW"], "s3cret-too")


    def test_the_controllers_settings_are_kept_with_the_others(self):
        given = {"CONTROLLER_URL": "https://192.0.2.1", "CONTROLLER_PIN": "ab" * 32, "CONTROLLER_API_KEY": "s3cret-key"}
        code, out = self.talk(GOOD, copied=given)
        self.assertEqual(code, 0, out)
        self.assertIn("then copies its port settings", out)
        self.assertNotIn("set its ports there", out)
        env = {"STATE_DIR": os.path.join(self.out, "state")}
        settings.check_or_exit(env, out=io.StringIO())
        self.assertLessEqual(given.items(), env.items())
        self.assertNotIn("s3cret", self.read("compose.yaml"))

    def test_a_value_with_a_line_break_is_not_written(self):
        given = {"CONTROLLER_URL": "https://192.0.2.1", "CONTROLLER_PIN": "ab" * 32, "CONTROLLER_API_KEY": "s3cret-key",
                 "CONTROLLER_SITE": "\nFIRST_PUSH=apply"}
        code, out = self.talk(GOOD, copied=given)
        self.assertEqual(code, 1, out)
        self.assertIn("CONTROLLER_SITE: a value with a line break", out)
        self.assertEqual(os.listdir(self.out), [])


class Copying(unittest.TestCase):
    CONSOLE = ("https://192.0.2.1", True, "Office\x1b[2J", "ab" * 32)
    HOSTED = ("https://192.0.2.1:8443", False, "UniFi Network 10.6.109", "cd" * 32)

    def copy(self, typed, passwords=("s3cret-key",), found=CONSOLE, sites=(("default", "Default"),), networks=(1, 20), used=(1, 20)):
        typed, passwords, out, asked = iter(typed), iter(passwords), io.StringIO(), []

        class Api:
            def __init__(self, given):
                asked.append(dict(given))

            def sites(self):
                if "wrong" in str(asked[-1]):
                    raise configure.controller_api.APIError("the key or login is refused (HTTP 401)")
                return list(sites)

            def networks(self):
                return dict.fromkeys(networks, "id")
        with mock.patch.object(configure.controller_api, "find", return_value=found), mock.patch.object(configure.controller_api.Controller, "from_env", Api), \
                mock.patch.object(discover, "vlans", return_value=None if used is None else set(used)), mock.patch("sys.stdout", out), \
                mock.patch("builtins.input", lambda _: next(typed)), mock.patch.object(configure.getpass, "getpass", lambda _: next(passwords)):
            got = configure.copying({"INFORM_URL": "http://192.0.2.1:8080/inform"}, "/nowhere")
        self.assertNotIn("s3cret", out.getvalue())
        return got, out.getvalue()

    def test_a_console_takes_a_key(self):
        got, out = self.copy([""])
        self.assertEqual(got, {"CONTROLLER_URL": "https://192.0.2.1", "CONTROLLER_PIN": "ab" * 32, "CONTROLLER_API_KEY": "s3cret-key"})
        self.assertIn("ab" * 32, out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("no network for", out)

    def test_a_self_hosted_one_takes_a_login_and_a_site(self):
        got, _ = self.copy(["y", "admin", "3", "2"], ("s3cret-pw",), self.HOSTED, (("default", "Home"), ("x1y2", "Cabin")))
        self.assertEqual((got["CONTROLLER_USER"], got["CONTROLLER_PASS"], got["CONTROLLER_SITE"]), ("admin", "s3cret-pw", "x1y2"))
        self.assertNotIn("CONTROLLER_API_KEY", got)

    def test_vlans_without_a_network_are_named(self):
        self.assertIn("no network for VLANs 30, 40,", self.copy([""], used=(1, 30, 40))[1])
        self.assertIn("no network for VLAN 30,", self.copy([""], used=(1, 30))[1])
        self.assertNotIn("no network for", self.copy([""], used=None)[1])

    def test_no_or_not_found_or_refused(self):
        self.assertEqual(self.copy(["n"], [])[0], {})
        got, out = self.copy([""], [], None)
        self.assertEqual(got, {})
        self.assertIn("No UniFi web interface", out)
        self.assertEqual(self.copy(["", "n"], ["wrong"])[0], {})
        self.assertEqual(self.copy(["", "y"], ["wrong", "s3cret-key"])[0]["CONTROLLER_API_KEY"], "s3cret-key")


class Parts(unittest.TestCase):
    def test_what_goes_into_a_command_or_a_file_is_checked(self):
        for check, bad in ((configure.address, ("", "a b", "x;reboot", "x\ny", "-x", "http://x", "192.0.2.300", "192.0.2")), (configure.login_name, ("", "a\nROUTEROS_APPLY=1", " a")),
                           (configure.secret, ("", "a\nb", "a ")), (configure.inform_url, ("", "ftp://x", "http://u:p@x/", "x y"))):
            for text in bad:
                with self.assertRaises(ValueError, msg=repr(text)):
                    check(text)
        self.assertEqual(configure.inform_url("http://unifi:8080/inform"), "http://unifi:8080/inform")

    def test_names_from_the_switch_cannot_steer_the_terminal(self):
        with mock.patch("sys.stdout", io.StringIO()) as out:
            configure.show("a\x1b[2Jb\x07\nc")
        self.assertEqual(out.getvalue(), "a[2Jb\nc\n")

    def test_a_controller_is_known_by_its_answer(self):
        said = [json.dumps({"meta": {"rc": "ok"}, "data": []}), json.dumps({"meta": {"rc": "error"}}), "no", "[]"]

        class Answer(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(said.pop(0).encode())

            def log_message(self, *a):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/inform"
        self.assertEqual([configure.controller(url) for _ in range(4)], [True, False, False, False])
        server.shutdown()
        server.server_close()
        with self.assertRaises(OSError):
            configure.controller(url)


if __name__ == "__main__":
    unittest.main()

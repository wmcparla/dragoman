"""The SwOS Lite backend (agent/swos.py, docs/swos.md), against a small web server that behaves like a CSS610-8G-2S+ on
SwOS Lite 2.21. Settings, link and spanning tree are its replies; MAC and IP addresses are replaced."""
import hashlib
import http.server
import os
import re
import tempfile
import threading
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import lifecycle
import polled
import portcfg
import settings
import swos
from tests.test_portcfg import cfg

ZERO = "[" + ",".join(["0x00"] * 10) + "]"
PAGES = {
    "fwd.b": "{i01:0x03fe,i02:0x03fd,i03:0x03fb,i04:0x03f7,i05:0x03ef,i06:0x03df,i07:0x03bf,i08:0x037f,i09:0x02ff,i0a:0x01ff,"
             "i10:0x0000,i11:0x0000,i12:0x0000,i13:0x0000,i14:0x0001,i15:[0x02,0x02,0x02,0x02,0x02,0x02,0x02,0x02,0x02,0x02],"
             "i17:[0x00,0x02,0x02,0x02,0x02,0x00,0x02,0x02,0x02,0x02],i18:[0x0001,0x0078,0x0078,0x008c,0x0078,0x0001,0x0078,"
             f"0x0001,0x0078,0x0078],i19:0x0000,i1a:{ZERO},i1b:0x0000,i1c:0x03ff,i1d:{ZERO},i1e:{ZERO}}}",
    "vlan.b": "[{i01:0x0001,i02:0x00a1,i03:0x00},{i01:0x0078,i02:0x0377,i03:0x01},{i01:0x0082,i02:0x0021,i03:0x00},"
              "{i01:0x008c,i02:0x0009,i03:0x00}]",
    "link.b": "{i01:0x03ff,i0c:0x0000,i02:0x03ff,i03:0x03ff,i16:0x0000,i12:0x0000,i05:[0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,"
              "0x02,0x02],i06:0x00ab,i07:0x00ab,i13:0x0000,i14:0x0000,i15:0x0000,i0b:0x0000,i08:[0x02,0x01,0x07,0x01,0x07,0x02,"
              "0x07,0x01,0x07,0x07],i0a:['506f727431','506f727432','506f727433','506f727434','506f727435','506f727436',"
              "'506f727437','506f727438','53465031','53465032']}",
    "rstp.b": "{i01:0x03ff,i02:[0x02,0x03,0x03,0x03,0x03,0x03,0x03,0x03,0x03,0x03],i04:[0x00000004,0x00000013,0x00000000,"
              "0x00000013,0x00000000,0x00000004,0x00000000,0x00000013,0x00000000,0x00000000],i05:0x03ff,i06:0x03ff,i07:0x00aa,"
              "i08:0x00ab,i09:0x00ab}",
    "lacp.b": f"{{i01:{ZERO},i02:{ZERO},i03:{ZERO}}}",
    "sys.b": "{i01:0x004dc4fe,i05:'4d696b726f54696b',i0e:0x8000,i22:0x0025}",
    "!dhost.b": "[{i01:'020000000001',i02:0x00},{i01:'020000000002',i02:0x03},{i01:'020000000003',i02:0x00}]",
    "!stats.b": "{" + ",".join(
        f"i{n:02x}:[{','.join(['0x%08x' % (n if p == 0 else 0) for p in range(10)])}]" for n in range(1, 0x2d)) + "}",
}


class Switch(http.server.ThreadingHTTPServer):
    """`drop`: pages whose POST is answered but not kept. `after(page)`: called after each kept POST."""
    daemon_threads = True

    def __init__(self, password="secret", drop=()):
        super().__init__(("127.0.0.1", 0), Handler)
        self.pages, self.password, self.drop = {k: swos.decode(v) for k, v in PAGES.items()}, password, set(drop)
        self.posts, self.seen, self.nonce, self.after = [], [], 0, lambda page: None
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, code, body=b"", **headers):
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s, page = self.server, self.path[1:]
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        given = dict(re.findall(r'(\w+)="?([^",]*)"?', self.headers.get("Authorization", "")))
        md5 = lambda t: hashlib.md5(t.encode()).hexdigest()
        ok = given and given["nonce"] == f"n{s.nonce}" and given["response"] == md5(":".join((
            md5(f"admin:CSS610-8G-2S+:{s.password}"), given["nonce"], given["nc"], given["cnonce"], "auth",
            md5(f"{self.command}:{self.path}"))))
        if not ok:
            s.nonce += 1
            return self.answer(401, WWW_Authenticate=f'Digest realm="CSS610-8G-2S+", qop="auth", nonce="n{s.nonce}", stale=FALSE')
        if self.command == "GET":
            return self.answer(200, swos.encode(s.pages[page]).encode())
        s.posts.append(page)
        if page not in s.drop:
            self.keep(page, body)
            s.after(page)
        self.answer(200)

    def keep(self, page, body):
        s, new = self.server, swos.decode(body)
        s.pages[page] = new if isinstance(new, list) else {**s.pages[page], **new}
        f, v = s.pages["fwd.b"], {e["i01"]: e["i02"] for e in s.pages["vlan.b"]}
        # Which ports are cut off right now: strict, and not in their own default VLAN.
        s.seen.append([i + 1 for i in range(10) if f["i15"][i] == 2 and not v.get(f["i18"][i], 0) >> i & 1])

    do_POST = do_GET


NETS = [(1, "untagged"), (120, "tagged"), (130, "tagged"), (140, "tagged")]


def access(network):
    """An access port in the network with this place in NETS."""
    return {f"@{n}": "untagged" if n == network else "exclude" for n in range(1, 5)} | {"pvid": NETS[network - 1][0]}


def same():
    """The controller's config that matches the switch."""
    return {1: {}, 2: access(2), 3: access(2), 4: access(4), 5: access(2), 6: {"@4": "exclude"}, 7: access(2), 8: access(1),
            9: access(2), 10: access(2)}


class SwosTest(unittest.TestCase):
    def start(self, apply="1", first="apply", protect="", **kw):
        self.switch = Switch(**kw)
        self.addCleanup(self.switch.server_close)
        self.addCleanup(self.switch.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"SWOS_HOST": "127.0.0.1", "SWOS_PORT": str(self.switch.server_address[1]), "SWOS_USER": "admin",
               "SWOS_PW": "secret", "SWOS_UPLINK": "1", "SWOS_PROTECT": protect,
               "SWOS_APPLY": apply, "FIRST_PUSH": first}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(swos, "CONFIRM", 0.3),
                  mock.patch.object(polled.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)
        self.b = swos.SwosBackend(tmp.name)
        return self.b

    def apply(self, ports):
        return self.b.apply(cfg(ports, nets=NETS))

    # --- format
    def test_the_format_goes_both_ways(self):
        for page, raw in PAGES.items():
            value = swos.decode(raw)
            self.assertEqual(swos.decode(swos.encode(value)), value, page)
        self.assertEqual(swos.encode({"i01": 0x3ff, "i02": "", "i03": [0, 0x1e]}), "{i01:0x03ff,i02:'',i03:[0x00,0x1e]}")
        for bad in ("<html>", "{i01:", "", "{i01:alert(1)}"):
            self.assertRaises(ValueError, swos.decode, bad)
        self.assertRaises(ValueError, swos.encode, "x'}")

    # --- reading
    def test_port_table(self):
        b = self.start()
        b.tick()
        rows = b.table()
        self.assertEqual([r["up"] for r in rows], [True, True, False, True, False, True, False, True, False, False])
        self.assertEqual([rows[i]["speed"] for i in (0, 1, 2)], [1000, 100, 0])
        self.assertEqual([r["media"] for r in rows[7:]], ["GE", "SFP+", "SFP+"])
        self.assertEqual((rows[0]["stp_role"], rows[0]["stp_state"], rows[0]["stp_pathcost"], rows[0]["is_uplink"]),
                         ("root", "forwarding", 4, True))
        self.assertEqual((rows[1]["stp_edge_port"], rows[0]["stp_edge_port"]), (True, False))
        self.assertEqual(rows[0]["rx_bytes"], 1 + (2 << 32))
        self.assertEqual(rows[0]["mac_table_count"], 2)
        self.assertEqual(rows[3]["mac_table"], [{"mac": "02:00:00:00:00:02", "vlan": 140, "static": False, "age": 0}])
        self.assertEqual((b.system()["uptime"], b.environment()["general_temperature"]), (0x4DC4FE, 37))

    def test_config_is_read(self):
        c = self.start().read_config()
        self.assertEqual(c.ports[1], portcfg.Port(tagged=frozenset({120, 130, 140})))
        self.assertEqual(c.ports[6], portcfg.Port(tagged=frozenset({120, 130})))
        self.assertEqual(c.ports[4], portcfg.Port(native=140))
        self.assertEqual({c.ports[i] for i in (2, 3, 5, 7, 9, 10)}, {portcfg.Port(native=120)})

    def test_wrong_password_and_unknown_firmware(self):
        b = self.start(password="other")
        with self.assertRaisesRegex(PermissionError, "refused the login"):
            b.read_config()
        b.tick()
        self.assertEqual((b.table(), b.offline()), ([], True))
        b = self.start()
        self.switch.pages["link.b"] = {"en": 1023, "nm": []}   # full SwOS
        self.assertRaisesRegex(ValueError, "not the SwOS Lite", b.read_config)
        self.assertIsNone(self.apply(same()))
        self.assertEqual(self.switch.posts, [])

    # --- writing
    def test_a_config_that_matches_sends_nothing(self):
        self.start()
        self.assertIs(self.apply(same()), True)
        self.assertEqual(self.switch.posts, [])

    def test_dry_run_and_hold_send_nothing(self):
        self.start(apply="0")
        self.assertIs(self.apply({**same(), 3: access(4)}), True)
        self.assertEqual(self.switch.posts, [])
        self.start(first="hold")
        self.assertIs(self.apply({**same(), 3: access(4)}), lifecycle.HELD)
        self.assertEqual(self.switch.posts, [])
        self.assertIs(self.apply(same()), True)          # it matches: released
        self.assertIs(self.apply({**same(), 3: access(4)}), True)
        self.assertEqual(self.switch.posts, ["vlan.b", "fwd.b", "vlan.b"])

    def test_a_port_moves_without_losing_its_vlan_on_the_way(self):
        self.start()
        before = dict(self.switch.pages["fwd.b"])
        self.assertIs(self.apply({**same(), 3: access(4)}), True)
        self.assertEqual(self.switch.posts, ["vlan.b", "fwd.b", "vlan.b"])
        self.assertEqual(self.switch.seen, [[], [], []])
        self.assertEqual({v["i01"]: (v["i02"], v["i03"]) for v in self.switch.pages["vlan.b"]},
                         {1: (0xA1, 0), 120: (0x373, 1), 130: (0x21, 0), 140: (0x0D, 0)})
        after = self.switch.pages["fwd.b"]
        self.assertEqual(after["i18"], [1, 120, 140, 140, 120, 1, 120, 1, 120, 120])
        self.assertEqual({k: v for k, v in after.items() if k != "i18"}, {k: v for k, v in before.items() if k != "i18"})
        self.assertIs(self.apply(same()), True)          # and back
        self.assertEqual(self.b.read_config().ports[3], portcfg.Port(native=120))

    def test_a_tagged_vlan_on_an_access_port(self):
        self.start()
        self.assertIs(self.apply({**same(), 8: {"@2": "exclude", "@3": "exclude"}}), True)
        self.assertEqual(self.b.read_config().ports[8], portcfg.Port(tagged=frozenset({140})))
        self.assertEqual(self.switch.pages["fwd.b"]["i17"][7], swos.ANY)

    def test_names_disabled_and_spanning_tree(self):
        self.start()
        want = same()
        want[2] = {**want[2], "name": "A name longer than fifteen"}
        want[5] = {**want[5], "status": "disabled"}
        want[7] = {**want[7], "stp.port_mode": "disabled"}
        self.assertIs(self.apply(want), True)
        self.assertEqual(self.switch.posts, ["link.b", "rstp.b"])
        self.assertEqual(swos.text(self.switch.pages["link.b"]["i0a"][1]), "A name longer t")
        self.assertEqual((self.switch.pages["link.b"]["i01"], self.switch.pages["rstp.b"]["i01"]), (0x3EF, 0x3BF))
        self.assertEqual(self.switch.pages["link.b"]["i05"], [0] * 8 + [2, 2])
        self.assertIs(self.apply(same()), True)          # default again: undone
        self.assertEqual(self.switch.pages["link.b"]["i0a"], swos.decode(PAGES["link.b"])["i0a"])

    def test_a_name_unifi_cannot_show_is_not_rewritten(self):
        self.start()
        self.switch.pages["link.b"]["i0a"][3] = 'Room "yard"'.encode().hex()
        self.assertIs(self.apply({**same(), 4: {**access(4), "name": "Room yard"}, 2: {**access(2), "name": "Desk"}}), True)
        self.assertEqual([swos.text(n) for n in self.switch.pages["link.b"]["i0a"][1:4]], ["Desk", "Port3", 'Room "yard"'])

    def test_from_factory_settings(self):
        self.start()
        self.switch.pages["vlan.b"] = []
        self.switch.pages["fwd.b"].update(i15=[1] * 10, i17=[0] * 10, i18=[1] * 10)
        self.assertIs(self.apply(same()), True)
        self.assertEqual(self.switch.posts, ["vlan.b", "fwd.b"])   # nothing to take out of the table afterwards
        self.assertEqual(self.switch.seen, [[], []])

    # --- safety
    def test_the_uplink_is_never_cut(self):
        for port in (access(2), {"status": "disabled"}, {"stp.port_mode": "disabled"},
                     {"@1": "exclude"}, {"pvid": 130}):
            with self.subTest(port):
                self.start()
                self.assertIs(self.apply({**same(), 1: port}), False)
                self.assertEqual(self.switch.posts, [])

    def test_an_uplink_without_a_link_is_the_wrong_port(self):
        self.start()
        self.b.uplink = 3
        with self.assertLogs("dragoman.swos", "INFO") as logs:
            self.assertIs(self.apply({**same(), 2: access(4)}), False)
        self.assertIn("port 3 (SWOS_UPLINK) has no link", "\n".join(logs.output))
        self.assertEqual(self.switch.posts, [])

    def test_a_protected_port_is_never_changed(self):
        for change in ({3: access(4)}, {3: {**access(2), "status": "disabled"}}, {3: {**access(2), "name": "Desk"}},
                       {3: {**access(2), "stp.port_mode": "disabled"}}, {1: {"@4": "exclude"}}):
            with self.subTest(change):
                self.start(protect="3,1")
                with self.assertLogs("dragoman.swos", "INFO") as logs:
                    self.assertIs(self.apply({**same(), 2: access(4), **change}), False)
                self.assertIn("is in SWOS_PROTECT and would change", "\n".join(logs.output))
                self.assertEqual(self.switch.posts, [])   # port 2 neither
        self.start(protect="3,1")
        self.assertIs(self.apply({**same(), 2: access(4)}), True)   # the other ports still change
        self.assertEqual(self.b.read_config().ports[2].native, 140)
        self.start(protect="49")
        self.assertIsNone(self.apply({**same(), 2: access(4)}))
        self.assertEqual(self.switch.posts, [])

    def test_a_port_that_keeps_its_vlans_is_written_as_read(self):
        """No untagged VLAN can be written in more than one way; another port's change must not pick one for it."""
        for receive, default in ((swos.ONLY_TAGGED, 130), (swos.ANY, 130), (swos.ONLY_TAGGED, 1)):
            with self.subTest(receive=receive, default=default):
                self.start(protect="3")
                fwd, vlans = self.switch.pages["fwd.b"], self.switch.pages["vlan.b"]
                fwd["i17"][2], fwd["i18"][2] = receive, default
                for v in vlans:   # port 3: VLAN 120 tagged, and nothing else
                    v["i02"] = v["i02"] | 4 if v["i01"] == 120 else v["i02"] & ~4
                bare = {"@1": "exclude", "@2": "tagged", "@3": "exclude", "@4": "exclude", "pvid": ""}
                self.assertEqual(self.b.read_config().ports[3], portcfg.Port(native=None, tagged=frozenset({120})))
                self.assertIs(self.apply({**same(), 3: bare, 2: access(4)}), True)
                after = self.switch.pages["fwd.b"]
                self.assertEqual((after["i17"][2], after["i18"][2], after["i18"][1]), (receive, default, 140))

    def test_a_dry_run_says_what_would_be_refused(self):
        self.start(apply="0", protect="3")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(self.apply({**same(), 3: access(4)}), True)
        self.assertIn("would be REFUSED: port 3 is in SWOS_PROTECT", "\n".join(logs.output))
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(self.apply({**same(), 2: access(4)}), True)
        self.assertNotIn("REFUSED", "\n".join(logs.output))
        self.assertEqual(self.switch.posts, [])

    def test_aggregation_on_the_switch_is_left_alone(self):
        self.start()
        self.switch.pages["lacp.b"]["i03"][8:] = [1, 1]
        self.assertIs(self.apply(same()), False)
        self.assertEqual(self.switch.posts, [])

    def test_a_write_that_does_not_stick_is_undone(self):
        self.start(drop={"fwd.b"})
        old = {k: self.switch.pages[k] for k in ("vlan.b", "fwd.b", "link.b", "rstp.b")}
        self.assertIs(self.apply({**same(), 3: access(4)}), False)
        for page, value in old.items():
            self.assertEqual(self.switch.pages[page], value if isinstance(value, list) else {**value}, page)

    def test_a_push_that_breaks_off_is_undone(self):
        self.start()
        old = swos.decode(PAGES["vlan.b"])
        real, calls = self.b.api, []

        def flaky(method, page, value=None):
            if method == "POST":
                calls.append(page)
                if len(calls) == 2:
                    raise OSError("connection reset")
            return real(method, page, value)
        self.b.api = flaky
        self.assertIs(self.apply({**same(), 3: access(4)}), False)
        self.assertEqual(self.switch.pages["vlan.b"], [{"i01": e["i01"], "i02": e["i02"], "i03": e["i03"]} for e in old])

    def test_an_undo_that_leaves_vlan_receive_changed_is_not_confirmed(self):
        self.start()
        real, calls = self.b.api, []

        def lossy(method, page, value=None):
            if method == "POST":
                calls.append(page)
                if len(calls) in (1, 4):      # vlan.b of the change and fwd.b of the undo: answered, not kept
                    return None
            return real(method, page, value)
        self.b.api = lossy
        with self.assertLogs("dragoman.swos", "INFO") as logs:
            self.assertIsNone(self.apply({**same(), 5: {**access(2), "@3": "tagged", "@4": "tagged"}}))
        self.assertEqual(calls, ["vlan.b", "fwd.b", "vlan.b", "fwd.b", "vlan.b", "link.b", "rstp.b"])      # two of the change, five of the undo
        self.assertEqual(self.switch.pages["vlan.b"], swos.decode(PAGES["vlan.b"]))     # the VLANs are back, so UniFi's view is too
        self.assertEqual(self.switch.pages["fwd.b"]["i17"][4], swos.ANY)                # only untagged before
        self.assertIn("fwd.b reads back differently", "\n".join(logs.output))
        self.assertNotIn("from before the change again", "\n".join(logs.output))

    def test_settings(self):
        env = {"DEVICE_BACKEND": "swos", "DEVICE_MAC": "02:00:00:00:00:01", "SWOS_HOST": "192.0.2.1", "SWOS_USER": "admin",
               "SWOS_PW": "x", "STATE_DIR": tempfile.gettempdir()}
        self.assertEqual(settings.validate(env)[0], [])
        self.assertIn("SWOS_UPLINK", settings.validate({**env, "SWOS_APPLY": "1"})[0][0])
        self.assertEqual(settings.validate({**env, "SWOS_APPLY": "1", "SWOS_UPLINK": "1"})[0], [])
        self.assertEqual(settings.validate({**env, "SWOS_PROTECT": "3,5-7"})[0], [])
        self.assertIn("SWOS_PROTECT", settings.validate({**env, "SWOS_PROTECT": "ether3"})[0][0])


if __name__ == "__main__":
    unittest.main()

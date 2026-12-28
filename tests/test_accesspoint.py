"""What an access point's inform says (agent/accesspoint.py), whatever the access point."""
import copy
import importlib
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import accesspoint
import backend
import dragoman
import polled
from accesspoint import Air, Radio, Station, Vap
from devauth import DeviceAuth, site_users

NG = Radio("wifi0", "ng", up=True, channel=11, width=20, power=14, min_power=2, max_power=14, nss=3, gain=4, noise=-94,
           busy=13, busy_tx=5, busy_rx=2, generation="n", tx_packets=1000, tx_retries=100, tx_dropped=10, rx_packets=500)
NA = Radio("wifi1", "na", up=True, channel=60, width=80, power=18, min_power=2, max_power=18, nss=3, gain=5, noise=-98,
           busy=2, busy_tx=1, busy_rx=0, generation="ac", tx_packets=9, tx_retries=0, tx_dropped=0, rx_packets=9)
PHONE = Station("02:00:00:00:0a:01", "wifi1", "Lab", ip="192.0.2.20", hostname="", vlan=10, signal=-54, snr=40, uptime=90,
                rx_bytes=10, tx_bytes=20, rx_packets=1, tx_packets=2, tx_retries=1, tx_rate=780000, mcs=9, nss=2,
                generation="ac")
AIR = Air([NG, NA], [Vap("wifi0", "Lab", "02:00:00:00:01:00"), Vap("wifi1", "Lab", "02:00:00:00:01:0f")], [PHONE])
ID = "6b0000000000000000000001"
CFG = f"""aaa.1.id={ID}
aaa.1.ssid=Lab
aaa.1.status=enabled
aaa.2.id={ID}
aaa.2.ssid=Lab
aaa.3.ssid=no id
wireless.1.ssid=Lab
"""


class Rates(unittest.TestCase):
    def test_known_rates(self):
        for generation, width, mcs, nss, kbps in (("n", 20, 7, 1, 65000), ("n", 40, 7, 2, 270000), ("ac", 80, 9, 2, 780000),
                                                  ("ac", 20, 0, 1, 6500), ("ax", 80, 11, 2, 1200980)):
            self.assertAlmostEqual(accesspoint.kbps(generation, width, mcs, nss), kbps, delta=20)

    def test_what_a_generation_cannot_do_is_no_rate(self):
        self.assertIsNone(accesspoint.kbps("n", 80, 9, 1))
        self.assertIsNone(accesspoint.kbps("g", 20, 7, 1))

    def test_an_80_mhz_radio_serves_an_n_client_at_40(self):
        self.assertEqual(accesspoint.kbps("n", 80, 7, 1), accesspoint.kbps("n", 40, 7, 1))


class Tables(unittest.TestCase):
    def test_radio_table(self):
        ng, na = accesspoint.radio_table(AIR)
        self.assertEqual((ng["name"], ng["radio"], ng["channel"], ng["ht"], ng["tx_power"], ng["nss"]),
                         ("wifi0", "ng", 11, "20", 14, 3))
        self.assertEqual((na["radio"], na["ht"], na["max_txpower"], na["is_11ac"], ng["is_11ac"]), ("na", "80", 18, True, False))
        self.assertEqual(ng["athstats"], {"cu_total": 13, "cu_self_tx": 5, "cu_self_rx": 2, "cu_interf": 6})
        self.assertEqual(ng["radio_caps"], 0x20)     # 3x3

    def test_radio_stats_count_the_clients_of_each_radio(self):
        ng, na = accesspoint.radio_stats(AIR)
        self.assertEqual((ng["num_sta"], na["num_sta"], ng["noise"], ng["state"]), (0, 1, -94, "RUN"))
        self.assertEqual((ng["tx_packets"], ng["tx_retries"], ng["tx_dropped"]), (1000, 100, 10))

    def test_a_radio_that_is_off_says_so(self):
        off = AIR._replace(radios=[NG._replace(up=False)], stations=[])
        self.assertNotEqual(accesspoint.radio_stats(off)[0]["state"], "RUN")
        self.assertFalse(accesspoint.vap_table(off, {"Lab": ID}, "02:00:00:00:01:aa")[0]["up"])

    def test_a_reading_the_access_point_does_not_give_is_left_out(self):
        bare = AIR._replace(radios=[NG._replace(noise=None, busy=None, busy_tx=None, busy_rx=None)])
        row = accesspoint.radio_stats(bare)[0]
        self.assertFalse({"noise", "cu_total", "cu_self_tx"} & set(row))
        self.assertNotIn("athstats", accesspoint.radio_table(bare)[0])

    def test_a_total_without_its_shares_is_sent_alone(self):
        air = AIR._replace(radios=[NG._replace(busy_tx=None, busy_rx=None)])
        row = accesspoint.radio_stats(air)[0]
        self.assertEqual({k: v for k, v in row.items() if k.startswith("cu_")}, {"cu_total": 13})
        self.assertEqual(accesspoint.radio_table(air)[0]["athstats"], {"cu_total": 13})


class Wlans(unittest.TestCase):
    def test_the_controllers_ids_by_ssid(self):
        self.assertEqual(accesspoint.wlan_ids(CFG), {"Lab": ID})
        self.assertEqual(accesspoint.wlan_ids(""), {})

    def test_clients_are_listed_in_their_ssid_on_their_radio(self):
        ng, na = accesspoint.vap_table(AIR, {"Lab": ID}, "02:00:00:00:01:aa")
        self.assertEqual((na["id"], na["essid"], na["bssid"], na["radio"], na["num_sta"]),
                         (ID, "Lab", "02:00:00:00:01:0f", "na", 1))
        self.assertEqual((ng["num_sta"], ng["sta_table"]), (0, []))
        sta = na["sta_table"][0]
        self.assertEqual((sta["mac"], sta["ip"], sta["signal"], sta["rssi"], sta["noise"]),
                         ("02:00:00:00:0a:01", "192.0.2.20", -54, 40, -98))
        self.assertEqual((sta["tx_bytes"], sta["rx_bytes"], sta["tx_rate"], sta["tx_mcs"], sta["nss"], sta["uptime"]),
                         (20, 10, 780000, 9, 2, 90))
        self.assertEqual((sta["is_11ac"], sta["is_11n"], sta["radio_proto"], sta["ap_mac"]),
                         (True, False, "ac", "02:00:00:00:01:aa"))
        self.assertNotIn("hostname", sta)   # not known: not sent, so the controller keeps the name it has
        self.assertNotIn("rx_rate", sta)

    def test_an_ssid_the_controller_does_not_have_is_left_out(self):
        # The controller drops a vap whose id is none of its WLANs, and logs an error at every inform.
        self.assertEqual(accesspoint.vap_table(AIR, {}, "02:00:00:00:01:aa"), [])
        self.assertEqual(accesspoint.missing(AIR, {}), ["Lab"])
        self.assertEqual(accesspoint.missing(AIR, {"Lab": ID}), [])


class Experience(unittest.TestCase):
    """The controller stores the score the access point sends, and shows 0 % for a client without one."""

    def score(self, **change):
        return accesspoint.Experience().scores([PHONE._replace(**change)])[PHONE.mac]

    def test_a_good_client(self):
        self.assertEqual(self.score(), 100)

    def test_the_weakest_term_decides(self):
        self.assertEqual(self.score(snr=10), 65)
        self.assertEqual(self.score(snr=3), 0)
        self.assertEqual(self.score(tx_rate=12000), 25)
        self.assertEqual(self.score(tx_rate=65000), 85)

    def test_retries_count_from_one_reading_to_the_next(self):
        e = accesspoint.Experience()
        first = PHONE._replace(tx_packets=1000, tx_retries=100000)
        self.assertEqual(e.scores([first])[PHONE.mac], 100)            # what was before the agent started says nothing
        self.assertEqual(e.scores([first._replace(tx_packets=1100, tx_retries=100020)])[PHONE.mac], 100)
        self.assertEqual(e.scores([first._replace(tx_packets=1200, tx_retries=100320)])[PHONE.mac], 34)   # 300 in 400

    def test_retries_that_arrive_before_their_packets_wait_for_them(self):
        # Seen on an AIR-AP2802I: packets move every 90 s, retries every 30 s.
        e = accesspoint.Experience()
        base = PHONE._replace(tx_packets=1000, tx_retries=500)
        seen = [e.scores([base._replace(tx_packets=p, tx_retries=r)])[PHONE.mac]
                for p, r in ((1000, 500), (1000, 514), (1000, 539), (1130, 560), (1130, 585))]
        self.assertEqual(seen, [100, 100, 100, 92, 92])     # 60 retries for 130 packets: 31 %, kept until the next packets

    def test_a_client_that_came_back_starts_again(self):
        e = accesspoint.Experience()
        e.scores([PHONE._replace(tx_packets=1000, tx_retries=100)])
        self.assertEqual(e.scores([PHONE._replace(tx_packets=5, tx_retries=50)])[PHONE.mac], 100)

    def test_no_signal_no_score(self):
        self.assertEqual(accesspoint.Experience().scores([PHONE._replace(snr=None)]), {})

    def test_it_reaches_the_client_its_ssid_and_its_radio(self):
        scores = {PHONE.mac: 80}
        ng, na = accesspoint.vap_table(AIR, {"Lab": ID}, "02:00:00:00:01:aa", scores)
        self.assertEqual((ng["satisfaction"], na["satisfaction"], na["sta_table"][0]["satisfaction"]), (-1, 80, 80))
        ng, na = accesspoint.radio_table(AIR, scores)
        self.assertEqual((ng["athstats"]["satisfaction"], na["athstats"]["satisfaction"]), (-1, 80))   # -1: no client


class Retries(unittest.TestCase):
    def test_attempts_are_sent_beside_the_retries(self):
        # Without them the controller divides by nothing and shows 0 or 100 %.
        ng = accesspoint.radio_stats(AIR)[0]
        self.assertEqual((ng["wifi_tx_attempts"], ng["wifi_tx_dropped"], ng["tx_retries_pct"]), (1100, 10, 9))
        na = accesspoint.vap_table(AIR, {"Lab": ID}, "02:00:00:00:01:aa")[1]
        self.assertEqual((na["wifi_tx_attempts"], na["sta_table"][0]["wifi_tx_attempts"]), (3, 3))


class Counters(unittest.TestCase):
    def test_a_32_bit_counter_that_wraps_goes_on(self):
        c = accesspoint.Counters()
        self.assertEqual(c.total("rx", 4294967000, 100), 4294967000)
        self.assertEqual(c.total("rx", 704, 130), 4294968000)

    def test_a_restart_starts_again(self):
        c = accesspoint.Counters()
        c.total("rx", 5000, 100)
        self.assertEqual(c.total("rx", 40, 10), 40)


class Shown(accesspoint.AccessPoint, backend.Backend):
    """An access point that is only shown, as a backend for one would be."""
    docs = "docs/accesspoint.md"
    name, ip, netmask, gateway = "AP-North", "192.0.2.12", "255.255.255.0", "192.0.2.1"

    def tick(self):
        self.heard(AIR)

    def table(self):
        return [{**polled.row(1, "eth0", True, 1000, False, counters={"rx_bytes": 5, "tx_bytes": 6}), "is_uplink": True}]


STATE = {"adopted": True, "authkey": "0" * 32, "cfgversion": "1", "inform_url": "http://192.0.2.1:8080/inform"}
SECRETS = f"""aaa.1.id={ID}
aaa.1.ssid=Lab
aaa.1.wpa.psk=wifi-password
aaa.1.iapp_key=0123456789abcdef
aaa.1.radius.auth.1.secret=radius-password
aaa.1.some.new.field=new-password
wireless.1.ssid=Lab
users.status=enabled
users.1.name=admin
users.1.password=$6$abcdefgh$hash
sshd.auth.passwd=enabled
"""


class Inform(unittest.TestCase):
    def body(self):
        b = Shown()
        b.tick()
        b.apply(CFG)
        return b, dragoman.payload(dict(STATE), b, "198.51.100.1")

    def test_it_is_the_access_points(self):
        _, body = self.body()
        self.assertEqual((body["hostname"], body["ip"], body["gateway_ip"]), ("AP-North", "192.0.2.12", "192.0.2.1"))
        self.assertEqual((len(body["radio_table"]), len(body["radio_table_stats"]), len(body["vap_table"])), (2, 2, 2))
        self.assertEqual((body["if_table"][0]["rx_bytes"], body["port_table"][0]["is_uplink"]), (5, True))

    def test_only_the_named_fields_are_copied(self):
        # A field the agent gives switches one day must not reach an access point's inform by itself.
        b, _ = self.body()
        before = {"mac": "02:00:00:00:01:aa", "ip": "198.51.100.1", "new_switch_field": 1,
                  "port_table": [{"port_idx": 1, "up": True, "new_port_field": 1, "stp_state": "forwarding"}]}
        given = copy.deepcopy(before)
        body = b.inform(given)
        self.assertNotIn("new_switch_field", body)
        self.assertEqual(body["port_table"], [{"port_idx": 1, "up": True}])
        self.assertEqual(given, before)

    def test_nothing_of_a_switch_is_in_it(self):
        _, body = self.body()
        own = {"radio_table", "radio_table_stats", "vap_table", "if_table", "satisfaction"}
        self.assertEqual(set(body) - own - set(accesspoint.FIELDS), set())
        self.assertFalse({"switch_caps", "stp_priority", "root_switch", "total_max_power", "fan_level", "general_temperature",
                          "has_fan", "stack_table"} & set(body))


class MissingWlan(unittest.TestCase):
    """The log names an SSID the controller has no WLAN for, once."""
    GUEST = AIR._replace(vaps=[*AIR.vaps, Vap("wifi0", "Guest", "02:00:00:00:01:01")])

    def named(self, *steps):
        """What each step logs."""
        out = []
        for step in steps:
            with self.assertLogs("dragoman.ap", "INFO") as logs:
                accesspoint.log.info("-")           # assertLogs wants a line
                step()
            out.append([line.split("named ")[1].split(":")[0] for line in logs.output[1:]])
        return out

    def test_an_ssid_that_shows_up_later(self):
        b = Shown()
        self.assertEqual(self.named(lambda: b.heard(AIR), lambda: b.apply(CFG), lambda: b.heard(self.GUEST),
                                    lambda: b.heard(self.GUEST), lambda: b.heard(AIR), lambda: b.heard(self.GUEST)),
                         [[], [], ["'Guest'"], [], [], ["'Guest'"]])

    def test_a_config_applied_before_the_first_reading(self):
        b = Shown()                                  # as at a restart
        self.assertEqual(self.named(lambda: b.apply(""), lambda: b.heard(AIR), lambda: b.heard(AIR)), [[], ["'Lab'"], []])

    def test_nothing_is_missing_before_the_controllers_config(self):
        b = Shown()
        self.assertEqual(self.named(lambda: b.heard(AIR)), [[]])


class Switches(unittest.TestCase):
    """The hooks an access point needs do nothing to a switch."""

    def test_a_switchs_inform_is_sent_as_it_was_made(self):
        made = {}

        def hook(self, body):
            made.update(before=copy.deepcopy(body), after=backend.Backend.inform(self, body))
            return made["after"]
        for units in (1, 3):
            with self.subTest(units=units), mock.patch.object(dragoman, "STACK_UNITS", units), \
                    mock.patch.object(dragoman.Ports, "inform", hook, create=True):
                body = dragoman.payload(dict(STATE), dragoman.Ports(), "192.0.2.10")
                self.assertEqual(body, made["before"])
                self.assertIn("switch_caps", body)

    def test_no_switch_backend_has_hooks_of_its_own(self):
        agent = os.path.join(tests.util.ROOT, "agent")
        for fn in os.listdir(agent):
            if fn.endswith(".py") and "Backend)" in open(os.path.join(agent, fn)).read():
                importlib.import_module(fn[:-3])
        found, todo = set(), [backend.Backend]
        while todo:
            for cls in todo.pop().__subclasses__():
                todo.append(cls)
                if cls.__module__.split(".")[0] != "tests" and not issubclass(cls, accesspoint.AccessPoint):
                    found.add(cls.__name__)
                    self.assertIs(cls.inform, backend.Backend.inform, cls)
                    self.assertIs(cls.keep, backend.Backend.keep, cls)
        self.assertTrue({"CiscoBackend", "Ports", "SnmpBackend", "HoracoBackend"} <= found, found)

    def test_a_switchs_config_is_kept_whole(self):
        self.assertEqual(dragoman.Ports().keep(SECRETS), SECRETS)


class OnDisk(unittest.TestCase):
    """The controller sends an access point every Wi-Fi password of its site."""

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.dir = state.name
        for p in (mock.patch.object(dragoman, "STATE_DIR", self.dir), mock.patch.object(dragoman, "AUTH", DeviceAuth()),
                  mock.patch.object(dragoman, "CFG_HISTORY", 3),
                  mock.patch.object(dragoman, "STATE_FILE", os.path.join(self.dir, "state.json"))):
            p.start()
            self.addCleanup(p.stop)

    def files(self):
        return {os.path.relpath(os.path.join(d, fn), self.dir): open(os.path.join(d, fn)).read()
                for d, _, fns in os.walk(self.dir) for fn in fns}

    def test_no_wifi_password_is_written(self):
        b = Shown()
        b.tick()
        dragoman.handle({"_type": "setparam", "cfgversion": "2", "system_cfg": SECRETS}, dict(STATE), b)
        self.assertEqual(b.ids, {"Lab": ID})
        files = self.files()
        self.assertIn("system_cfg.txt", files)
        self.assertIn("messages.jsonl", files)
        self.assertTrue([n for n in files if n.startswith("cfg" + os.sep)], files)     # the history
        for name, text in files.items():
            for secret in ("wifi-password", "0123456789abcdef", "radius-password", "new-password"):
                self.assertNotIn(secret, text, name)

    def test_a_line_break_in_a_name_adds_no_line(self):
        """Characters splitlines() ends a line at, and the carriage return a text file is read with as one."""
        for end in "\v\f\r\x1c\x1d\x1e\x85\u2028\u2029":
            with self.subTest(repr(end)):
                text = SECRETS.replace("$6$abcdefgh$hash", "$1$abcdefgh$" + "a" * 22).replace("aaa.1.ssid=Lab", f"aaa.1.ssid=Lab{end}users.1.status=disabled{end}aaa.2.id=x{end}aaa.2.ssid=y")
                name = f"Lab{end}users.1.status=disabled{end}aaa.2.id=x{end}aaa.2.ssid=y"
                kept = Shown().keep(text)
                self.assertEqual((accesspoint.wlan_ids(text), accesspoint.wlan_ids(kept)), ({name: ID}, {name: ID}))
                self.assertEqual(site_users(kept), {"admin": "$1$abcdefgh$" + "a" * 22})

    def test_what_is_kept_is_enough_to_start_again(self):
        kept = Shown().keep(SECRETS)
        b, auth = Shown(), DeviceAuth()
        b.tick()
        b.apply(kept)
        auth.configure(kept)
        self.assertEqual(b.ids, {"Lab": ID})
        self.assertTrue(auth.adopted)


if __name__ == "__main__":
    unittest.main()

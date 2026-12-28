import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

from tests.util import fixture
import cisco
import cisco_telemetry as tel


def load(name):
    return json.loads(fixture(name))


class FakeRc:
    """Stands in for Restconf: answers by path, counts reads, can be told to fail."""

    def __init__(self, replies):
        self.replies, self.reads, self.fail = replies, [], set()

    def get(self, path):
        self.reads.append(path)
        key = path.split("?")[0]
        if key in self.fail:
            raise OSError("down")
        return self.replies[key]


def rc_for(ifs="telemetry_interfaces.json", xcvr="telemetry_transceiver_dac.json"):
    return FakeRc({tel.IF_PATH: load(ifs), tel.ENV_PATH: load("telemetry_environment.json"),
                   tel.XCVR_PATH: load(xcvr)})


class ParseTest(unittest.TestCase):
    def test_interfaces(self):
        ifs = tel.parse_interfaces(load("telemetry_interfaces.json"))
        gi = ifs["GigabitEthernet1/0/11"]
        self.assertTrue(gi["up"])
        self.assertEqual(gi["speed"], 1000)
        self.assertTrue(gi["full_duplex"])
        self.assertEqual(gi["mtu"], 1500)
        self.assertEqual(ifs["TenGigabitEthernet1/1/3"]["speed"], 10000)
        self.assertFalse(ifs["GigabitEthernet1/0/1"]["up"])
        self.assertFalse(ifs["TenGigabitEthernet1/1/1"]["up"])   # not-present

    def test_last_change_ignores_the_jittering_fraction(self):
        d = load("telemetry_interfaces.json")
        a = tel.parse_interfaces(d)["GigabitEthernet1/0/11"]["last_change"]
        for i in d["Cisco-IOS-XE-interfaces-oper:interface"]:
            i["last-change"] = i["last-change"][:20] + "999999+00:00"
        self.assertEqual(tel.parse_interfaces(d)["GigabitEthernet1/0/11"]["last_change"], a)

    def test_environment(self):
        env = tel.parse_environment(load("telemetry_environment.json"))
        self.assertEqual(env["general_temperature"], 32)   # outlet; the hotspot (39) is not used
        self.assertTrue(env["has_temperature"] and env["has_fan"] and env["fans_ok"])
        self.assertFalse(env["overheating"])
        self.assertEqual(dict(env["psus"]), {"Power Supply A": "Shutdown", "Power Supply B": "Normal"})

    def test_environment_red_sensor_and_failed_fan(self):
        d = load("telemetry_environment.json")
        sensors = d["Cisco-IOS-XE-environment-oper:environment-sensors"]["environment-sensor"]
        for s in sensors:
            if s["name"].startswith("HotSpot"):
                s["state"] = "RED"
            if s["name"] == "FAN - T1 2":
                s["state"] = "Fault"
        env = tel.parse_environment(d)
        self.assertTrue(env["overheating"])
        self.assertFalse(env["fans_ok"])

    def test_dac_has_identity_and_no_dom(self):
        m = tel.parse_transceivers(load("telemetry_transceiver_dac.json"))["TenGigabitEthernet1/1/3"]
        self.assertEqual(m, {"sfp_found": True, "sfp_vendor": "OEM", "sfp_part": "SFP-H10GB-CU3M",
                             "sfp_serial": "SER0000000001", "sfp_rev": "R", "sfp_compliance": "10GBASE-CX1"})

    def test_optic_dom_is_reported(self):
        # Synthetic: the lab has no optic, so the DOM reply is the DAC's with readings filled in.
        d = load("telemetry_transceiver_dac.json")
        t = d["Cisco-IOS-XE-transceiver-oper:transceiver-oper-data"]["transceiver"][0]
        t.update({"ethernet-pmd": "SFP-10GBase-LR", "internal-temp": "35.5"})
        t["output-power"]["instant"], t["input-power"]["instant"] = "-2.1", "-5.25"
        t["laser-bias-current"]["instant"] = "6.4"
        m = tel.parse_transceivers(d)["TenGigabitEthernet1/1/3"]
        self.assertEqual((m["sfp_compliance"], m["sfp_temperature"], m["sfp_txpower"], m["sfp_rxpower"], m["sfp_current"]),
                         ("10GBASE-LR", 35.5, -2.1, -5.25, 6.4))

    def test_absent_module_is_skipped(self):
        d = load("telemetry_transceiver_dac.json")
        d["Cisco-IOS-XE-transceiver-oper:transceiver-oper-data"]["transceiver"][0]["present"] = False
        self.assertEqual(tel.parse_transceivers(d), {})
        self.assertEqual(tel.parse_transceivers({}), {})   # a switch with no modules answers an empty body


class LinkWatchTest(unittest.TestCase):
    def test_counts_down_and_quick_flap(self):
        w = tel.LinkWatch()
        self.assertEqual(w.update("p", True, "t1"), 0)
        self.assertEqual(w.update("p", True, "t1"), 0)
        self.assertEqual(w.update("p", False, "t2"), 1)      # up -> down
        self.assertEqual(w.update("p", False, "t2"), 1)
        self.assertEqual(w.update("p", True, "t3"), 1)       # coming up is not a down
        self.assertEqual(w.update("p", True, "t4"), 2)       # down and up again between two polls
        self.assertEqual(w.update("p", True, "t4", switch_flaps=5), 5)   # the switch's own count wins when larger


class BackendTest(unittest.TestCase):
    def backend(self, rc):
        env = {"CISCO_HOST": "x", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Gi1/0/1,Gi1/0/11,Te1/1/1,Te1/1/3-4"}
        with mock.patch.dict(os.environ, env), tempfile.TemporaryDirectory() as d:
            b = cisco.CiscoBackend(d)
        b.rc = b.tel.rc = rc
        b._macs = lambda: {}
        b._stp_ports = lambda: {}   # spanning tree is read over SSH (tests/test_stp.py)
        return b

    def test_port_table_is_read_from_the_switch(self):
        rows = {r["name"]: r for r in self.backend(rc_for()).table()}
        gi, te, cage, empty = (rows["GigabitEthernet1/0/11"], rows["TenGigabitEthernet1/1/3"],
                               rows["TenGigabitEthernet1/1/1"], rows["TenGigabitEthernet1/1/4"])
        self.assertTrue(gi["up"] and gi["speed"] == 1000 and gi["full_duplex"] and not gi["jumbo"])
        self.assertGreater(gi["rx_bytes"], 0)
        self.assertGreater(gi["tx_dropped"], 0)   # the live server port drops on output; seen in the capture
        self.assertEqual((te["speed"], te["sfp_found"], te["sfp_part"]), (10000, True, "SFP-H10GB-CU3M"))
        self.assertNotIn("sfp_temperature", te)
        self.assertFalse(cage["sfp_found"] or empty["sfp_found"])
        self.assertNotIn("sfp_found", gi)

    def test_a_gigabit_cage_is_no_copper_port(self):
        d = load("telemetry_interfaces.json")
        found = d["Cisco-IOS-XE-interfaces-oper:interface"]
        found.append({**next(i for i in found if i["name"] == "GigabitEthernet1/0/11"), "name": "GigabitEthernet1/1/2"})
        rc = rc_for()
        rc.replies[tel.IF_PATH] = d
        b = self.backend(rc)
        b.ports = ["GigabitEthernet1/0/11", "GigabitEthernet1/1/1", "GigabitEthernet1/1/2"]
        copper, empty, cage = b.table()
        self.assertEqual((copper["media"], copper["speed_caps"]), ("GE", cisco.GE_CAPS))
        self.assertEqual((empty["media"], empty["sfp_found"], empty["up"]), ("SFP", False, False))
        self.assertEqual((cage["media"], cage["speed_caps"], cage["speed"]), ("SFP", cisco.SFP_1G_CAPS, 1000))

    def test_a_switch_out_of_reach_too_long_goes_offline(self):
        # The reviewed failure: the agent kept reporting the last port table for ever, so the controller showed a
        # dead switch as connected and Docker called the container healthy.
        rc = rc_for()
        b = self.backend(rc)
        rows = b.table()
        b.rc = b.tel.rc = mock.Mock(get=mock.Mock(side_effect=OSError("timed out")))
        self.assertEqual(b.table(), rows)   # a short outage: the last table
        self.assertFalse(b.offline())
        self.assertIsNone(b.problem())
        b._stale_since -= cisco.STALE_MAX
        with self.assertLogs("dragoman.cisco", "INFO") as logs:
            b.table()
        self.assertIn("not informing until a read works", "\n".join(logs.output))
        self.assertTrue(b.offline())
        self.assertRegex(b.problem(), r"^x unreachable for \d+ s: not informing$")
        b.rc = b.tel.rc = rc
        b.table()
        self.assertFalse(b.offline())
        self.assertIsNone(b.problem())

    def test_a_switch_without_restconf_is_told_from_one_that_stopped_answering(self):
        """Classic IOS answers 404 from the start (issue #146): the log names the snmp backend, once, and no TLS pin."""
        gone = mock.Mock(get=mock.Mock(side_effect=urllib.error.HTTPError("https://x", 404, "Not Found", None, None)))
        for answered in (False, True):
            b = self.backend(rc_for())
            if answered:
                b.table()
            b.rc = b.tel.rc = gone
            with self.subTest(answered=answered), self.assertLogs("dragoman", "INFO") as logs:
                b.table()
                b.table()
                b._stale_since -= cisco.STALE_MAX
                b.table()
            text = "\n".join(logs.output)
            self.assertEqual(text.count("DEVICE_BACKEND=snmp"), 0 if answered else 1)
            self.assertEqual("CISCO_REPIN" in text, answered)

    def test_an_unplugged_uplink_cuts_the_switch_off(self):
        # Seen live: the 24T's uplink was unplugged, but the agent still reached it out of band and kept informing,
        # so the controller showed the switch connected with its uplink up. A real switch would have gone silent.
        b = self.backend(rc_for())
        self.assertIsNone(b.cut_off())   # no table read yet: inform once
        b.table()
        b.uplink = 4                     # Te1/1/3, up in the capture
        self.assertIsNone(b.cut_off())
        b.uplink = 3                     # Te1/1/1, an empty cage
        self.assertEqual(b.cut_off(), "uplink port 3 (TenGigabitEthernet1/1/1) is down")
        self.assertIsNone(b.problem())   # the agent works: the health check stays good
        b.require_uplink = False         # CISCO_REQUIRE_UPLINK=0: a bench switch keeps informing
        self.assertIsNone(b.cut_off())

    def test_without_a_fixed_uplink_it_is_cut_off_only_with_no_port_up(self):
        rc = rc_for()
        b = self.backend(rc)
        b.uplink = None
        b.table()
        self.assertIsNone(b.cut_off())
        d = load("telemetry_interfaces.json")
        for i in d["Cisco-IOS-XE-interfaces-oper:interface"]:
            i["oper-status"] = "if-oper-state-lower-layer-down"
        rc.replies[tel.IF_PATH] = d
        b.table()
        self.assertEqual(b.cut_off(), "no port is up")

    def test_link_down_count_follows_polls(self):
        rc = rc_for()
        b = self.backend(rc)
        b.table()
        d = load("telemetry_interfaces.json")
        for i in d["Cisco-IOS-XE-interfaces-oper:interface"]:
            if i["name"] == "GigabitEthernet1/0/11":
                i["oper-status"] = "if-oper-state-lower-layer-down"
        rc.replies[tel.IF_PATH] = d
        rows = {r["name"]: r for r in b.table()}
        self.assertEqual(rows["GigabitEthernet1/0/11"]["link_down_count"], 1)
        self.assertEqual(rows["GigabitEthernet1/0/11"]["speed"], 0)

    def test_failed_read_keeps_the_last_table(self):
        rc = rc_for()
        b = self.backend(rc)
        first = b.table()
        rc.fail.add(tel.IF_PATH)
        self.assertEqual(b.table(), first)
        self.assertTrue(b.table_stale)   # rates.py repeats the last rates for now

    def test_long_failed_reads_stop_repeating_the_rates(self):
        # A refused TLS pin fails every read for good: the last traffic must not be reported for hours.
        rc = rc_for()
        b = self.backend(rc)
        b.table()
        rc.fail.add(tel.IF_PATH)
        with mock.patch.object(cisco, "STALE_MAX", 600), mock.patch.object(cisco.time, "time", return_value=1000):
            b.table()
            self.assertTrue(b.table_stale)
        with mock.patch.object(cisco.time, "time", return_value=1700):
            b.table()
            self.assertFalse(b.table_stale)
        rc.fail.discard(tel.IF_PATH)
        b.table()
        self.assertEqual((b.table_stale, b._stale_since), (False, 0))

    def test_environment_fields_and_drops(self):
        env = self.backend(rc_for()).environment()
        self.assertEqual((env["general_temperature"], env["has_fan"], env["overheating"]), (32, True, False))
        self.assertIsNone(env["fan_level"])
        body = __import__("dragoman").with_environment({"fan_level": 40, "general_temperature": 41, "x": 1}, env)
        self.assertEqual((body["general_temperature"], body["x"]), (32, 1))
        self.assertNotIn("fan_level", body)

    def test_nothing_is_claimed_before_the_first_read(self):
        rc = rc_for()
        rc.fail.add(tel.ENV_PATH)
        env = self.backend(rc).environment()
        self.assertFalse(env["has_temperature"] or env["has_fan"])
        self.assertIsNone(env["general_temperature"])

    def test_slow_reads_are_cached(self):
        rc = rc_for()
        b = self.backend(rc)
        for _ in range(3):
            b.table()
            b.environment()
        paths = [p.split("?")[0] for p in rc.reads]
        self.assertEqual(paths.count(tel.ENV_PATH), 1)
        self.assertEqual(paths.count(tel.XCVR_PATH), 1)
        self.assertEqual(paths.count(tel.IF_PATH), 3)   # counters are read on every inform

    def test_failed_environment_read_is_not_retried_every_inform(self):
        rc = rc_for()
        rc.fail.add(tel.ENV_PATH)
        b = self.backend(rc)
        for _ in range(3):
            b.environment()
        self.assertEqual(len([p for p in rc.reads if p == tel.ENV_PATH]), 1)


class SimBackendTest(unittest.TestCase):
    def test_simulated_backend_keeps_its_own_values(self):
        import dragoman
        env = dragoman.Ports().environment()
        body = dragoman.with_environment({"fan_level": 40}, env)
        self.assertEqual(body, {"fan_level": 40})


if __name__ == "__main__":
    unittest.main()

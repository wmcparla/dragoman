"""A simulated Linux bridge. Feed the collector's output to the container, then replay controller replies."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from tests import replay, util
import backend
import dragoman
import linuxbridge
import settings

spec = importlib.util.spec_from_file_location("collector", Path(util.ROOT) / "tools/linuxbridge-snapshot.py")
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)

CHASSIS = "02:00:00:00:00:ab"
PARENT = "02:00:00:00:00:01"
CHILD = "02:00:00:00:00:02"
CLIENT = "02:00:00:00:00:cc"
ENV = dict(DEVICE_BACKEND="linuxbridge", DEVICE_MAC="02:00:00:00:00:42", LINUXBRIDGE_PORTS="lan,spare,wan",
           LINUXBRIDGE_UPLINK="3", LINUXBRIDGE_CHASSIS=CHASSIS.upper(), LINUXBRIDGE_NATIVE_VLAN="10")


def bridge(name):
    return dict(ifname=name, linkinfo=dict(info_kind="bridge", info_data=dict(vlan_filtering=0)))


def nic(name, up=True):
    stats = dict(bytes=1234, packets=56, errors=0, dropped=0)
    return dict(ifname=name, link_type="ether", master="br0", flags=["UP", "LOWER_UP"] if up else ["UP"],
                linkinfo={"info_slave_kind": "bridge"}, stats64={"rx": stats, "tx": dict(stats, bytes=4321)})


def tagged(name, parent, vid=20):
    return dict(ifname=name, master="tagged", link=parent,
                linkinfo=dict(info_kind="vlan", info_data={"id": vid, "protocol": "802.1Q"}))


def fdb(name, mac=CLIENT, br="br0", state=""):
    return dict(ifname=name, mac=mac, master=br, state=state, flags=[])


def lldp(name, mac, port, local=False):
    return dict(name=name, via="LLDP", chassis=[{"id": [{"type": "local" if local else "mac", "value": mac}]}],
                port=[{"id": [{"value": port}], "descr": [{"value": "eth1"}]}])


class BridgeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "sample.json"
        (self.root / "uptime").write_text("1234.56 987.65\n")
        self.links = [bridge("br0"), nic("wan"), nic("lan"), nic("spare", False), bridge("tagged"),
                      tagged("red", "lan"), tagged("wan.20", "wan"), bridge("unrelated")]
        self.links[1]["address"] = CHASSIS
        self.fdb = [fdb("lan"), fdb("lan", CLIENT.upper()), fdb("red", br="tagged"), fdb("wan", PARENT),
                    fdb("lan", CHASSIS), fdb("lan", CHILD, state="permanent"), fdb("spare"),
                    fdb("lan", "01:00:5e:00:00:01"), fdb("unused", br="unrelated")]
        self.interfaces = [lldp(n, CHASSIS.upper(), n, True) for n in ("wan", "lan", "spare")]
        self.neighbors = [lldp("wan", PARENT, "02:00:00:00:00:03", True), lldp("lan", CHILD, "Port 1")]
        for name, speed in (("wan", 1000), ("lan", 2500), ("spare", None)):
            path = self.root / name
            (path / "device").mkdir(parents=True)
            if speed:
                (path / "speed").write_text(str(speed))
                (path / "duplex").write_text("full\n")
        self.env = dict(ENV, LINUXBRIDGE_SNAPSHOT=str(self.path))
        self.unit = self.make()

    def make(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            return linuxbridge.LinuxBridgeBackend(str(self.root), self.env["DEVICE_MAC"])

    def collect(self):
        def command(argv, timeout):
            answers = {("ip", "-j", "-d", "-s", "link", "show"): self.links, ("bridge", "-j", "fdb", "show"): self.fdb,
                       ("lldpcli", "-f", "json0", "show", "interfaces"): {"lldp": [{"interface": self.interfaces}]},
                       ("lldpcli", "-f", "json0", "show", "neighbors"): {"lldp": [{"interface": self.neighbors}]}}
            return json.dumps(answers[argv]).encode()

        with mock.patch.multiple(collector, NET=self.root, UPTIME=self.root / "uptime"), \
                mock.patch.object(collector.subprocess, "check_output", command):
            return collector.snapshot("br0", "lldpcli")

    def publish(self, sample=None):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.collect() if sample is None else sample))
        tmp.replace(self.path)
        self.unit.tick()

    def test_one_switch_even_with_renamed_vlan_interfaces(self):
        self.publish()
        lan, spare, wan = self.unit.table()
        self.assertEqual([(p["name"], p["speed"], p["is_uplink"]) for p in self.unit.table()],
                         [("lan", 2500, False), ("spare", 0, False), ("wan", 1000, True)])
        self.assertTrue(spare["enable"])
        self.assertFalse(spare["up"])
        self.assertEqual((lan["rx_bytes"], lan["tx_bytes"], lan["media"]), (1234, 4321, "2P5GE"))
        self.assertEqual([(e["mac"], e["vlan"]) for e in lan["mac_table"]], [(CLIENT, 10), (CLIENT, 20)])
        self.assertEqual(spare["mac_table"] + wan["mac_table"], [])
        self.assertEqual(self.unit.chassis, CHASSIS)
        self.assertEqual(self.unit.system(), {"uptime": 1234})
        self.assertEqual([(e["local_port_idx"], e["chassis_id"], e["port_id"]) for e in self.unit.lldp()],
                         [(3, PARENT, "02:00:00:00:00:03"), (1, CHILD, "Port 1")])

    def test_no_native_vlan_guess_and_no_stale_entries_on_a_down_port(self):
        del self.env["LINUXBRIDGE_NATIVE_VLAN"]
        self.unit = self.make()
        self.publish()
        self.assertEqual([e["vlan"] for e in self.unit.table()[0]["mac_table"]], [20])
        self.links[2]["flags"] = []
        self.publish()
        self.assertFalse(self.unit.table()[0]["enable"])
        self.assertEqual(self.unit.table()[0]["mac_table"], [])
        self.assertEqual([e["local_port_idx"] for e in self.unit.lldp()], [3])

    def test_without_vlan_bridges(self):
        self.links = self.links[:4]
        self.fdb = [fdb("lan")]
        self.neighbors = []
        self.publish()
        self.assertEqual(self.unit.lldp(), [])
        self.assertEqual(self.unit.table()[0]["mac_table_count"], 1)

    def test_neighbours_with_a_name_for_a_chassis_or_unsafe_port_text_are_omitted(self):
        self.neighbors.extend([lldp("lan", "name", "Port 2", True), lldp("wan", CHILD, "bad\nlabel")])
        self.publish()
        self.assertEqual(len(self.unit.lldp()), 2)

    def test_not_an_inline_bridge(self):
        for extra in (tagged("other", "unrelated"), tagged("mixed", "wan", 30), nic("virtual")):
            with self.subTest(extra=extra):
                self.links.append(extra)
                with self.assertRaises(ValueError):
                    self.collect()
                self.links.pop()
        self.links[0]["linkinfo"]["info_data"]["vlan_filtering"] = 1
        with self.assertRaises(ValueError):
            self.collect()

    def test_missing_wrong_or_malformed_readings_cannot_start_informing(self):
        self.unit.tick()
        self.assertTrue(self.unit.offline())
        for change in (dict(chassis=CHILD), dict(speed=-1), dict(up="no"), dict(stats={})):
            with self.subTest(change=change):
                sample = self.collect()
                sample["ports"]["wan"].update(change)
                self.publish(sample)
                self.assertTrue(self.unit.offline())
                self.assertIsNone(self.unit.chassis)
        self.interfaces.clear()
        with self.assertRaisesRegex(ValueError, "LLDP chassis"):
            self.collect()

    def test_failed_read_keeps_the_last_whole_sample(self):
        self.publish()
        original = self.unit.table()
        bad = self.collect()
        del bad["ports"]["spare"]
        for sample in (bad, dict(self.collect(), fdb={}), dict(self.collect(), neighbors={}),
                       dict(self.collect(), fdb=[dict(port="missing", mac=CLIENT, vlan=1)])):
            self.publish(sample)
            self.assertIs(self.unit.table(), original)
            self.assertTrue(self.unit.table_stale)
            self.assertEqual(len(self.unit.lldp()), 2)
            self.assertEqual(self.unit.chassis, CHASSIS)

    def test_only_a_bounded_regular_file(self):
        self.path.write_text(" " * (linuxbridge.MAX_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "too large"):
            self.unit.read_state()
        self.path.unlink()
        os.mkfifo(self.path)
        with self.assertRaisesRegex(ValueError, "regular"):
            self.unit.read_state()

    def test_stale_or_partial_sample_then_recovery(self):
        sample = self.collect()
        now = sample["captured"]
        with mock.patch.object(time, "time", return_value=now):
            self.publish(dict(sample, captured=now + 300))
            self.assertTrue(self.unit.offline())
            self.publish(sample)
            self.assertFalse(self.unit.offline())
            self.unit.tick()
            self.assertTrue(self.unit.table_stale)
            old = self.unit.table()
            self.path.write_text("{")
            self.unit.tick()
            self.assertIs(self.unit.table(), old)
            self.assertFalse(self.unit.offline())
        with mock.patch.object(time, "time", return_value=now + 61):
            self.assertIn("no current", self.unit.problem())
            self.publish(sample)
            self.assertTrue(self.unit.offline())
            self.publish(dict(sample, captured=now + 61))
            self.assertFalse(self.unit.offline())
            self.assertIsNone(self.unit.problem())
            self.assertFalse(self.unit.table_stale)

    def test_read_only_even_after_adoption_and_config_pushes(self):
        self.publish()
        original = self.path.read_bytes()
        self.assertEqual(self.unit.features, {"device-ssh"})
        self.assertFalse(self.unit.apply_enabled)
        self.assertTrue(self.unit.read_only)
        self.assertFalse(self.unit.reboot({}))
        with self.assertRaises(AssertionError):
            self.unit.push(None, None)
        for command in backend.COMMANDS:
            self.unit.command({"cmd": command, "port": 1, "mac": CLIENT})
        with mock.patch.object(replay, "Backend", return_value=self.unit), \
                mock.patch.object(self.unit, "push", side_effect=AssertionError) as push, \
                mock.patch.object(dragoman, "MODEL", "USFXG"):
            for seq in ("adoption.jsonl", "config-change.jsonl", "forget.jsonl"):
                r = replay.replay(seq, self)
                self.assertTrue(r.informs)
                for report in r.informs:
                    self.assertEqual(report["service_mac"], CHASSIS)
                    self.assertNotEqual(report["mac"], CHASSIS)
                    self.assertEqual(report["if_table"][0]["speed"], 1000)
                    self.assertEqual(len(report["lldp_table"]), 2)
                    self.assertEqual(len(report["port_table"]), 3)
                if seq == "adoption.jsonl":
                    self.assertTrue(r.state["adopted"])
                    self.assertNotEqual(r.informs[-1]["cfgversion"], "?")
            push.assert_not_called()
        self.assertFalse(os.path.exists(self.unit.record))
        self.assertEqual(self.path.read_bytes(), original)

    def test_settings(self):
        self.assertEqual(settings.validate(ENV), ([], []))
        for key, val in (("PORTS", "lan,lan,wan"), ("PORTS", "lan,../bad,wan"), ("UPLINK", "0"), ("UPLINK", "4"),
                         ("CHASSIS", ENV["DEVICE_MAC"]), ("CHASSIS", "00:00:00:00:00:00"), ("NATIVE_VLAN", "4095"),
                         ("APPLY", "1")):
            with self.subTest(key=key, val=val):
                name = "LINUXBRIDGE_" + key
                errors, _ = settings.validate(ENV | {name: val})
                self.assertIn(name, errors[0])


if __name__ == "__main__":
    unittest.main()

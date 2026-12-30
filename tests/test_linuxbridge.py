"""A simulated Linux bridge. Feed the collector's output to the container, then replay controller replies."""

import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import asyncssh

from tests import replay, util
from tests.test_cmdssh import Loop
import backend
import dragoman
import linuxbridge
import pin
import polled
import settings

spec = importlib.util.spec_from_file_location("collector", Path(util.ROOT) / "tools/linuxbridge-snapshot.py")
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)

CHASSIS = "02:00:00:00:00:ab"
PARENT = "02:00:00:00:00:01"
CHILD = "02:00:00:00:00:02"
CLIENT = "02:00:00:00:00:cc"
ENV = dict(LINUXBRIDGE_HOST="127.0.0.1", LINUXBRIDGE_USER="reader",
           DEVICE_BACKEND="linuxbridge", DEVICE_MAC="02:00:00:00:00:42", LINUXBRIDGE_PORTS="lan,spare,wan",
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


def master(name, kind):
    return dict(ifname=name, linkinfo=dict(info_kind=kind))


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
        self.path = self.root / "reader"
        key = asyncssh.generate_private_key("ssh-ed25519")
        key.write_private_key(self.path)
        self.path.chmod(0o600)
        self.commands, self.answer, self.status = [], b"", 0

        class Server(asyncssh.SSHServer):
            def public_key_auth_supported(self):
                return True

            def validate_public_key(self, username, offered):
                return username == "reader" and offered == key.convert_to_public()

        def forced(proc):
            self.commands.append((proc.command, proc.get_terminal_type()))
            proc.stdout.write(self.answer)
            proc.exit(self.status)

        async def listen():
            return await asyncssh.listen("127.0.0.1", 0, server_factory=Server, process_factory=forced, encoding=None,
                                         server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")])

        loop = Loop()
        self.addCleanup(loop.close)
        server = loop.run(listen())
        self.addCleanup(loop.stop, server)
        self.port = server.get_port()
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
        self.env = dict(ENV, LINUXBRIDGE_KEY_FILE=str(self.path), LINUXBRIDGE_PORT=str(self.port))
        self.unit = self.make()

    def make(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            return linuxbridge.LinuxBridgeBackend(str(self.root), self.env["DEVICE_MAC"])

    def collect(self, cli=("lldpcli",)):
        def command(argv, **kwargs):
            answers = {("ip", "-j", "-d", "-s", "link", "show"): self.links, ("bridge", "-j", "fdb", "show"): self.fdb,
                       (*cli, "-f", "json0", "show", "interfaces"): {"lldp": [{"interface": self.interfaces}]},
                       (*cli, "-f", "json0", "show", "neighbors"): {"lldp": [{"interface": self.neighbors}]}}
            proc = mock.Mock(returncode=0, stdout=io.BytesIO(), stderr=io.BytesIO())
            proc.communicate.return_value = json.dumps(answers[argv]).encode(), b""
            return proc

        with mock.patch.multiple(collector, NET=self.root, UPTIME=self.root / "uptime"), \
                mock.patch.object(collector.subprocess, "Popen", command):
            return collector.snapshot("br0", cli)

    def publish(self, sample=None):
        self.answer = json.dumps(self.collect() if sample is None else sample).encode()
        self.unit.tick()

    def test_gold_se(self):
        # Physical Gold SE. Addresses, counters, uptime and tags replaced, one entry per side and type of link.
        self.answer = util.fixture("linuxbridge-gold-se.json").encode()
        self.env.update(LINUXBRIDGE_PORTS="eth3,eth2,eth1,eth0", LINUXBRIDGE_UPLINK="4",
                        LINUXBRIDGE_CHASSIS="02:00:00:00:00:01")
        unit = self.make()
        unit.tick()
        self.assertFalse(unit.offline())
        self.assertEqual(self.commands, [("dragoman-linuxbridge", None)])
        self.assertEqual([r["speed"] for r in unit.table()], [2500, 0, 0, 1000])
        self.assertEqual([r["mac_table_count"] for r in unit.table()], [2, 0, 0, 0])
        self.assertEqual(unit.table()[0]["rx_bytes"], 4000)
        self.assertEqual([r["vlan"] for r in unit.table()[0]["mac_table"]], [10, 21])
        self.assertEqual([(r["local_port_idx"], r["port_id"]) for r in unit.lldp()],
                         [(4, "02:00:00:00:00:03"), (1, "Port 1")])
        with mock.patch.object(replay, "Backend", return_value=unit), mock.patch.object(dragoman, "MODEL", "USFXG"):
            result = replay.replay("adoption.jsonl", self)
        self.assertTrue(result.state["adopted"])
        for report in result.informs:
            self.assertEqual(report["service_mac"], self.env["LINUXBRIDGE_CHASSIS"])
            self.assertEqual(report["if_table"][0]["speed"], 1000)
            self.assertEqual(len(report["port_table"]), 4)
            self.assertEqual(len(report["lldp_table"]), 2)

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

    def test_only_learned_clients_even_when_the_host_has_several_addresses(self):
        management, physical = "02:00:00:00:00:aa", "02:00:00:00:00:bb"
        self.links[0]["address"], self.links[2]["address"] = management, physical
        self.fdb = [fdb("lan", management.upper()), fdb("red", physical, "tagged"), fdb("lan", CHASSIS),
                    fdb("lan", CHILD, state="static"), dict(fdb("lan", PARENT), flags=["self"]),
                    fdb("lan", self.env["DEVICE_MAC"]), fdb("lan")]
        sample = self.collect()
        self.assertEqual([entry["mac"] for entry in sample["fdb"]], [self.env["DEVICE_MAC"], CLIENT])
        self.publish(sample)
        self.assertEqual(self.unit.table()[0]["mac_table"], [{"mac": CLIENT, "vlan": 10, "static": False}])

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

    def test_a_member_that_does_not_fit_is_named(self):
        links = self.links
        elsewhere = tagged("moved", "lan")
        del elsewhere["link"]  # its lower link is in another network namespace
        service = tagged("outer", "wan")
        service["linkinfo"]["info_data"]["protocol"] = "802.1ad"
        for extra, message in ((tagged("other", "unrelated"), "tagged includes an unrelated port, other"),
                               (dict(nic("virtual"), master="tagged", link="wan"),
                                "tagged includes an unrelated port, virtual"),
                               (elsewhere, "tagged includes an unrelated port, moved"),
                               (tagged("mixed", "wan", 30),
                                "in VLAN bridge tagged, not .*'red': '802.1Q 20'.*'mixed': '802.1Q 30'"),
                               (service, "in VLAN bridge tagged, not .*'outer': '802.1ad 20'"),
                               (nic("virtual"), "expected physical Ethernet ports on the base bridge, not virtual")):
            with self.subTest(extra=extra):
                self.links = [*links, extra]
                with self.assertRaisesRegex(ValueError, message):
                    self.collect()

    def test_vlan_interfaces_in_a_vrf_are_left_out(self):
        whole, links, entries = self.collect(), [*self.links, master("blue", "vrf")], self.fdb
        for names in (["lan"], ["wan"], ["lan", "spare", "wan"]):
            with self.subTest(ports=names):
                self.links, self.fdb = list(links), list(entries)
                for vid, name in enumerate(names, 30):
                    self.links.append(dict(tagged("routed-" + name, name, vid), master="blue"))
                    self.fdb.append(dict(ifname="routed-" + name, mac="01:00:5e:00:00:01",
                                         state="permanent", flags=["self"]))
                self.assertEqual(self.collect(), whole)

    def test_a_tag_in_a_vrf_on_one_port_is_still_read_where_it_is_bridged(self):
        whole = self.collect()
        self.links[6]["master"] = "blue"  # wan.20, while red stays bridged with the same tag
        self.links.append(master("blue", "vrf"))
        self.assertIn({"port": "lan", "mac": CLIENT, "vlan": 20}, whole["fdb"])
        self.assertEqual(self.collect(), whole)

    def test_a_vlan_interface_over_a_port_outside_the_bridge_is_left_out(self):
        whole = self.collect()
        self.links += [master("other", "bond"), dict(tagged("far.30", "unrelated", 30), master="other")]
        self.assertEqual(self.collect(), whole)

    def test_an_unsuitable_master_is_named_with_its_vlan_interface(self):
        rest, aware = self.links, bridge("other")
        aware["linkinfo"]["info_data"]["vlan_filtering"] = 1
        for links, kind in (([master("other", "bond")], "bond"), ([master("other", "team")], "team"),
                            ([master("other", "openvswitch")], "openvswitch"), ([aware], "bridge"),
                            ([master("other", "bridge")], "bridge"), ([dict(ifname="other")], "unknown kind"),
                            ([], "unknown kind")):
            with self.subTest(links=links):
                self.links = [*rest, *links, dict(tagged("lan.30", "lan", 30), master="other")]
                with self.assertRaisesRegex(ValueError, rf"^lan\.30 in other \({kind}\): expected a bridge with vlan"):
                    self.collect()

    def test_a_base_bridge_that_does_not_fit_is_named(self):
        rest, aware = self.links[1:], bridge("br0")
        aware["linkinfo"]["info_data"]["vlan_filtering"] = 1
        for links, kind in (([aware], "bridge"), ([master("br0", "bond")], "bond"),
                            ([dict(ifname="br0", linkinfo=dict(info_slave_kind="bridge"))], "unknown kind"),
                            ([], "unknown kind")):
            with self.subTest(links=links):
                self.links = [*links, *rest]
                with self.assertRaisesRegex(ValueError, rf"^br0 \({kind}\): expected a bridge with vlan_filtering off"):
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

    def test_unknown_link_details_name_the_port_and_keep_the_last_reading(self):
        self.publish()
        original = self.unit.table()
        for field, value in (("speed", "-1"), ("speed", "0"), ("speed", None),
                             ("duplex", "unknown"), ("duplex", None)):
            with self.subTest(field=field, value=value):
                path = self.root / "wan" / field
                previous = path.read_text()
                if value is None:
                    path.unlink()
                else:
                    path.write_text(value)
                try:
                    with self.assertLogs("dragoman.switch", "INFO") as logged:
                        self.publish()
                    self.assertIn(f"wan: unknown {field}", logged.output[0])
                    self.assertIs(self.unit.table(), original)
                    self.assertTrue(self.unit.table_stale)
                finally:
                    path.write_text(previous)
        self.publish()
        self.assertFalse(self.unit.table_stale)

    def flood(self, name, count):
        return [fdb(name, "02:01:%02x:%02x:%02x:%02x" % tuple(i >> s & 255 for s in (24, 16, 8, 0))) for i in range(count)]

    def test_a_port_with_too_many_learned_addresses_loses_only_its_client_list(self):
        self.publish()
        self.fdb += self.flood("lan", 80000)    # without the limit this is over MAX_BYTES and no reading at all
        sample = self.collect()
        self.assertEqual(sample["fdb_cut"], ["lan"])
        self.assertEqual({entry["port"] for entry in sample["fdb"]}, {"wan", "spare"})
        self.assertLess(len(json.dumps(sample)), 4096)
        with self.assertLogs("dragoman.linuxbridge", "INFO") as logged:
            self.publish(sample)
        self.assertRegex(logged.output[0], "WARNING: linuxbridge: the clients on lan are not shown: too many")
        self.assertFalse(self.unit.table_stale)
        lan, _, wan = self.unit.table()
        self.assertEqual((lan["mac_table"], lan["up"], lan["rx_bytes"], wan["rx_bytes"]), ([], True, 1234, 1234))
        self.assertEqual(len(self.unit.lldp()), 2)
        with self.assertNoLogs("dragoman.linuxbridge", "INFO"):    # said once, not at every reading
            self.publish(sample)
        self.fdb = self.fdb[:9]
        with self.assertLogs("dragoman.linuxbridge", "INFO") as logged:
            self.publish()
        self.assertIn("the clients on lan are shown again", logged.output[0])
        self.assertEqual(len(self.unit.table()[0]["mac_table"]), 2)

    def test_the_limit_counts_each_port_with_its_vlan_interfaces_and_spares_the_others(self):
        with mock.patch.object(collector, "FDB_PORT_MAX", 4):
            self.fdb += self.flood("wan", 9)
            sample = self.collect()
            self.assertEqual(sample["fdb_cut"], ["wan"])
            self.assertEqual([entry["port"] for entry in sample["fdb"]], ["lan", "lan", "lan", "spare", "lan"])
            with self.assertNoLogs("dragoman.linuxbridge", "INFO"):    # the uplink shows no clients anyway
                self.publish(sample)
            self.assertEqual(len(self.unit.table()[0]["mac_table"]), 2)
            self.fdb.append(fdb("red", CHILD, "tagged"))    # a fifth on lan, learned on its VLAN interface
            self.assertEqual(self.collect()["fdb_cut"], ["lan", "wan"])

    def test_a_table_too_long_to_print_in_time_costs_every_port_its_client_list_and_nothing_else(self):
        self.publish()
        read = collector.read

        def slow_bridge(*argv):
            if argv[0] == "bridge":
                raise collector.subprocess.TimeoutExpired(argv, 5)
            return read(*argv)

        with mock.patch.object(collector, "read", slow_bridge):
            sample = self.collect()
        self.assertEqual((sample["fdb"], sample["fdb_cut"]), ([], ["lan", "spare", "wan"]))
        with self.assertLogs("dragoman.linuxbridge", "INFO") as logged:
            self.publish(sample)
        self.assertEqual(len(logged.output), 2)    # lan and spare; the uplink shows no clients anyway
        self.assertFalse(self.unit.table_stale)
        lan = self.unit.table()[0]
        self.assertEqual((lan["mac_table"], lan["up"], lan["rx_bytes"]), ([], True, 1234))
        self.assertEqual(len(self.unit.lldp()), 2)

    def test_the_agent_applies_the_limit_to_a_collector_that_has_none(self):
        sample = self.collect()
        del sample["fdb_cut"]
        sample["fdb"] += [{"port": "lan", "mac": entry["mac"], "vlan": None} for entry in self.flood("lan", 1023)]
        with self.assertLogs("dragoman.linuxbridge", "INFO") as logged:
            self.publish(sample)
        self.assertIn("the clients on lan are not shown", logged.output[0])
        self.assertFalse(self.unit.table_stale)
        self.assertEqual(self.unit.table()[0]["mac_table"], [])
        self.assertEqual(len(self.unit.lldp()), 2)

    def test_failed_read_keeps_the_last_whole_sample(self):
        self.publish()
        original = self.unit.table()
        bad = self.collect()
        del bad["ports"]["spare"]
        for sample in (bad, dict(self.collect(), fdb={}), dict(self.collect(), neighbors={}),
                       dict(self.collect(), fdb=[dict(port="missing", mac=CLIENT, vlan=1)]),
                       dict(self.collect(), fdb_cut="lan"), dict(self.collect(), fdb_cut=["missing"])):
            self.publish(sample)
            self.assertIs(self.unit.table(), original)
            self.assertTrue(self.unit.table_stale)
            self.assertEqual(len(self.unit.lldp()), 2)
            self.assertEqual(self.unit.chassis, CHASSIS)

    def test_key_is_private(self):
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "KEY_FILE"):
            self.make()
        self.path.chmod(0o600)
        self.path.write_text("not-a-real-secret")
        with self.assertRaises(ValueError) as err:
            self.make()
        self.assertNotIn("not-a-real-secret", str(err.exception))
        self.assertFalse(self.commands)
        out = io.StringIO()
        with self.assertRaises(SystemExit) as stopped:
            settings.check_or_exit(dict(self.env, STATE_DIR=str(self.root)), out)
        self.assertEqual(stopped.exception.code, settings.EX_CONFIG)
        self.assertIn("LINUXBRIDGE_KEY_FILE", out.getvalue())
        self.assertNotIn("not-a-real-secret", out.getvalue())

    def test_no_fallback_from_a_refused_key(self):
        asyncssh.generate_private_key("ssh-ed25519").write_private_key(self.path)
        unit = self.make()
        with self.assertRaisesRegex(ConnectionError, "PermissionDenied"):
            unit.read_state()
        self.assertFalse(self.commands)

    def test_only_the_two_lldp_reads_use_sudo(self):
        cli = collector.lldp_command("/usr/sbin/lldpcli", True)
        with mock.patch.object(collector, "read", wraps=collector.read) as read:
            self.collect(cli)
        self.assertEqual([c.args for c in read.call_args_list if c.args[0] == "sudo"],
                         [(*cli, "-f", "json0", "show", name) for name in ("interfaces", "neighbors")])

    def test_the_guide_allows_exactly_the_commands_sudo_is_asked_for(self):
        guide = (Path(util.ROOT) / "docs/linuxbridge.md").read_text()
        for table in ("interfaces", "neighbors"):
            sudo, _, _, *command = (*collector.lldp_command("/usr/sbin/lldpcli", True), "-f", "json0", "show", table)
            self.assertEqual((sudo, command[0]), ("sudo", "/usr/bin/timeout"))
            self.assertIn("\n    " + " ".join(command) + "\n", guide)

    def test_sudo_can_stall_before_starting_timeout(self):
        cli = collector.lldp_command("/usr/sbin/lldpcli", True)
        with mock.patch.object(collector.subprocess, "Popen") as start:
            proc = start.return_value
            proc.__enter__.return_value = proc
            proc.stdout, proc.stderr = io.BytesIO(), io.BytesIO()
            proc.communicate.side_effect = collector.subprocess.TimeoutExpired("sudo", 5)
            proc.kill.side_effect = PermissionError
            with self.assertRaises(collector.subprocess.TimeoutExpired):
                collector.lldp(cli, "interfaces")
        proc.communicate.assert_called_once_with(timeout=5)
        proc.wait.assert_not_called()
        self.assertTrue(proc.stdout.closed and proc.stderr.closed)

    @unittest.skipUnless(os.path.exists("/usr/bin/timeout"), "needs coreutils")
    def test_a_hung_lldp_read_is_ended_below_sudo(self):
        # The reader may not signal a root process, so the collector's own limit cannot end what sudo started.
        pid = self.root / "pid"
        for name, script in (("sudo", 'shift 2\n"$@"\nexit $?'), ("lldpcli", f'echo $$ > "{pid}"\nexec sleep 30')):
            (self.root / name).write_text("#!/bin/sh\n" + script + "\n")
            (self.root / name).chmod(0o755)

        def running():
            try:
                os.kill(int(pid.read_text()), 0)
            except ProcessLookupError:
                return False
            return True

        self.addCleanup(lambda: running() and os.kill(int(pid.read_text()), 9))
        with mock.patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}"), \
                mock.patch.object(collector, "ROOT_LIMIT", "0.3"), \
                self.assertRaises(collector.subprocess.SubprocessError):
            collector.lldp(collector.lldp_command(str(self.root / "lldpcli"), True), "interfaces")
        self.assertFalse(running(), "lldpcli still runs after the collector gave up")

    def test_before_the_first_command_the_host_key_must_match(self):
        self.publish()
        self.assertEqual(len(self.commands), 1)
        path = self.root / "pins.json"
        pins = json.loads(path.read_text())
        entry = pins[f"ssh 127.0.0.1:{self.port}"]
        entry["value"] = asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode().strip()
        path.write_text(json.dumps(pins))
        unit = self.make()
        with self.assertLogs("dragoman.pin", "ERROR"), self.assertRaises(pin.PinMismatch):
            unit.read_state()
        self.assertIn("REFUSED", unit.problem())
        self.assertEqual(len(self.commands), 1)
        self.env["LINUXBRIDGE_REPIN"] = "1"
        with self.assertLogs("dragoman.pin", "WARNING"):
            self.make().read_state()
        self.assertEqual(len(self.commands), 2)

    def test_rejects_an_oversized_answer_and_nonzero_exit(self):
        self.answer = b" " * 2048
        with mock.patch.object(linuxbridge, "MAX_BYTES", 1024), self.assertRaisesRegex(ValueError, "too large"):
            self.unit.read_state()
        self.status = 1
        self.publish()
        self.assertTrue(self.unit.offline())

    def test_partial_sample_and_recovery(self):
        self.publish()
        old = self.unit.table()
        self.answer = b"{"
        now = time.time()
        with mock.patch.object(time, "time", return_value=now):
            self.unit.tick()
            self.assertTrue(self.unit.table_stale)
            self.assertIs(self.unit.table(), old)
            self.assertFalse(self.unit.offline())
        with mock.patch.object(time, "time", return_value=now + polled.STALE_MAX + 1):
            self.unit.tick()
            self.assertTrue(self.unit.offline())
            self.publish()
            self.assertFalse(self.unit.offline())
            self.assertFalse(self.unit.table_stale)

    def test_read_only_even_after_adoption_and_config_pushes(self):
        self.publish()
        self.assertFalse(self.unit.offline())
        self.unit.seeder = mock.Mock()
        self.assertEqual(self.unit.features, {"device-ssh"})
        self.assertFalse(self.unit.apply_enabled)
        self.assertTrue(self.unit.read_only)
        self.assertFalse(self.unit.reboot({}))
        with self.assertRaises(AssertionError):
            self.unit.push(None, None)
        for command in backend.COMMANDS:
            self.unit.command({"cmd": command, "port": 1, "mac": CLIENT})
        self.assertEqual(len(self.commands), 1)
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
        self.unit.seeder.seed.assert_not_called()
        self.assertEqual(set(self.commands), {("dragoman-linuxbridge", None)})

    def test_controller_cannot_enable_or_disable_a_bridge_member(self):
        self.links[3]["flags"] = []  # spare is administratively down
        self.publish()
        self.unit.seeder = mock.Mock()
        with self.assertLogs("dragoman.linuxbridge", "INFO") as logged:
            self.assertTrue(self.unit.apply("switch.port.1.status=disabled\nswitch.port.2.status=enabled"))
        self.assertIn("port 1 is enabled", logged.output[0])
        self.assertIn("port 2 is disabled", logged.output[1])
        self.assertEqual([row["enable"] for row in self.unit.table()], [True, False, True])
        self.assertEqual(self.commands, [("dragoman-linuxbridge", None)])
        self.unit.seeder.seed.assert_not_called()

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

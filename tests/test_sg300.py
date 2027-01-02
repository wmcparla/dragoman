"""The Cisco 300 series backend (agent/sg300.py, agent/sg300_cli.py, docs/sg300.md).

The fixtures are the recorded output of a Cisco SG300-10PP on firmware 1.4.11.4, taken over SSH on
2026-12-24 and redacted (the client MAC addresses are masked by tools/sg300-captures.py). The switch is a
small SSH server (tests/emulator/sg300.py) that answers as the switch does, so the whole backend can be
run without a switch.

What the switch really says is in the fixtures, and the tests below say what it says: they are the measured
facts of one switch on one day, not a model of every 300 series switch.
"""
import os
import tempfile
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)

import dragoman
import portcfg
import sg300
import sg300_cli
from tests.emulator.sg300 import Sg300
from tests.emulator.sg300 import ANSWERS as EMULATOR_ANSWERS
from tests.emulator.sg300 import REFUSED as EMULATOR_REFUSED

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "sg300")


def text(name):
    with open(os.path.join(HERE, f"{name}.txt")) as fh:
        return fh.read()


def emulator_answers():
    """The commands the emulator answers, and the capture file each answer comes from."""
    return EMULATOR_ANSWERS


def emulator_refused():
    """The commands this firmware refuses, and the words it refuses them with."""
    return EMULATOR_REFUSED


def recorded_answer(name):
    """The switch's answer as the agent reads it: the capture, without the `$ command` line.

    The capture of a command starts with the line `$ <command>` and holds the switch's answer after it. The
    emulator answers with the answer alone, so the comparison is between the two, prompt aside. Both sides
    are read the way the agent reads them, through `clean()`: a terminal does not show the trailing spaces
    of a line, and the answer starts and ends without blank lines (`agent/sg300.py`, `Cli.run()`).
    """
    body = text(name[:-4] if name.endswith(".txt") else name)
    if body.startswith("$ "):
        body = body.split("\n", 1)[1] if "\n" in body else ""
    return sg300.clean(body).strip("\n")


def backend(state_dir, **env):
    """A backend that reads from the emulator, with the settings a test needs."""
    os.environ.update({"SG300_HOST": "127.0.0.1", "SG300_USER": "reader", "SG300_PW": "secret"})
    os.environ.update({k: str(v) for k, v in env.items()})
    try:
        return sg300.Sg300Backend(state_dir)
    finally:
        for k in env:
            os.environ.pop(k, None)


# --- the parsers -------------------------------------------------------------------------------------------------

class Parsing(unittest.TestCase):
    """One test per parser, against the recorded output of the switch."""

    def test_interfaces_status(self):
        got = sg300_cli.interfaces_status(text("interfaces-status"))
        self.assertEqual(sorted(got), list(range(1, 11)))       # the Po1..Po8 pseudo-ports are not ports
        # gi2 carries the access point and gi7 the uplink to the switch above: those two are up.
        two, seven = got[2], got[7]
        self.assertEqual((two["up"], two["enabled"], two["speed"], two["full"]), (True, True, 1000, True))
        self.assertEqual((two["autoneg"], two["flowctrl"], two["name"]), (True, False, "gi2"))
        self.assertEqual((seven["up"], seven["speed"], seven["full"]), (True, 1000, True))
        # A port that is down says "--" for everything it negotiated.
        one, three = got[1], got[3]
        self.assertEqual((one["up"], one["enabled"], one["speed"], one["full"]), (False, True, 0, False))
        self.assertEqual((one["autoneg"], one["flowctrl"]), (False, False))
        self.assertEqual(three["up"], False)
        self.assertNotIn(0, got)

    def test_interfaces_status_without_ports(self):
        with self.assertRaises(sg300_cli.SwitchError):
            sg300_cli.interfaces_status("nothing here\n")

    def test_interfaces_configuration(self):
        got = sg300_cli.interfaces_configuration(text("interfaces-configuration"))
        self.assertEqual(sorted(got), list(range(1, 11)))
        # Every port is administratively up and set to auto-negotiation at 1000 Mbit/s, duplex full.
        self.assertEqual(got[2], {"admin": True, "speed": 1000, "duplex": True, "autoneg": True})
        self.assertEqual(got[10]["admin"], True)

    def test_descriptions(self):
        # This firmware has no `show interfaces description`: the descriptions are in the running config.
        got = sg300_cli.descriptions(text("running-config"))
        self.assertEqual(got[2], "AP A")
        self.assertEqual(got[3], "SBC")
        self.assertEqual(got[4], "SBC IoT")
        self.assertEqual(got[7], "Uplink to SW3750 Gi1/0/23")
        self.assertNotIn(1, got)                                # a port with no description
        self.assertNotIn(5, got)

    def test_descriptions_on_one_line(self):
        # The descriptions come from the running config's port blocks, whatever they look like.
        got = sg300_cli.descriptions("interface gigabitethernet2\n"
                                     " description \"AP A\"\n"
                                     "!\n"
                                     "interface gigabitethernet3\n"
                                     " description SBC\n"
                                     "!\n")
        self.assertEqual(got, {2: "AP A", 3: "SBC"})

    def test_counters(self):
        got = sg300_cli.counters(text("interfaces-counters-gi2"))
        self.assertEqual(list(got), [2])
        # The switch wraps the octets onto the next line: 206945242310 and 7 are one number.
        self.assertEqual(got[2], {"rx_packets": 3141634923, "rx_multicast": 15625574, "rx_broadcast": 48345938,
                                  "rx_bytes": 2069452423107, "tx_packets": 710189238, "tx_multicast": 72912829,
                                  "tx_broadcast": 23940191, "tx_bytes": 4947771610491, "rx_errors": 39,
                                  "rx_alignment_errors": 0, "rx_single_collisions": 0,
                                  "rx_multiple_collisions": 0, "rx_late_collisions": 0,
                                  "rx_excessive_collisions": 0, "rx_carrier_errors": 0, "rx_oversize": 0,
                                  "rx_mac_errors": 47, "rx_symbol_errors": 0})
        self.assertNotIn("tx_errors", got[2])                   # the switch does not report it: not made up as 0

    def test_counters_without_a_port(self):
        with self.assertRaises(sg300_cli.SwitchError):
            sg300_cli.counters("Port InUcastPkts\n")

    def test_counters_of_all_the_ports(self):
        got = sg300_cli.counters_all(text("interfaces-counters"))
        self.assertEqual(sorted(got), list(range(1, 11)))
        self.assertEqual(got[3], {"rx_packets": 0, "rx_multicast": 0, "rx_broadcast": 0, "rx_bytes": 0,
                                  "tx_packets": 0, "tx_multicast": 0, "tx_broadcast": 0, "tx_bytes": 0})
        self.assertEqual(got[2]["rx_bytes"], 2069452379865)     # the wrapped octets again
        self.assertEqual(got[7]["tx_packets"], 10399291)
        self.assertNotIn(0, got)                                # the PoE channels are not ports

    def test_mac_table(self):
        got = sg300_cli.mac_table(text("mac-address-table"))
        # Only the access point's port and the uplink carry clients on this switch.
        self.assertEqual(sorted(got), [2, 7])
        self.assertEqual(got[2][0], {"mac": "02:00:00:00:00:10", "vlan": 1, "static": False, "age": 0})
        self.assertEqual(got[7][0], {"mac": "02:00:00:00:00:02", "vlan": 1, "static": False, "age": 0})
        self.assertEqual(len(got[7]), 14)
        self.assertEqual({e["vlan"] for e in got[7]}, {1, 20, 30, 40})
        self.assertEqual({e["vlan"] for e in got[2]}, {1, 20})
        self.assertNotIn(0, got)                                # the switch itself is not a port

    def test_lldp_neighbours(self):
        got = sg300_cli.lldp_neighbours(text("lldp-neighbors"), list(range(1, 11)))
        # The access point: its chassis id is its MAC address, and its port id is a short name.
        self.assertEqual([(n["chassis_id"], n["local_port_idx"], n["port_id"]) for n in got],
                         [("02:00:00:00:00:10", 2, "xAbCdE")])
        self.assertEqual(got[0]["is_wired"], True)
        self.assertEqual(got[0]["local_port_name"], "Port 2")

    def test_lldp_neighbours_detail_is_not_on_this_firmware(self):
        # The measured gap: the switch refuses the command, so the parser must not be asked for it.
        self.assertIn("%", text("lldp-neighbors-detail"))
        self.assertEqual(sg300_cli.lldp_neighbours(text("lldp-neighbors-detail"), list(range(1, 11))), [])

    def test_cdp_neighbours(self):
        # The switch above answers CDP: its device id is a name, and the columns are wrapped.
        self.assertEqual(sg300_cli.cdp_rows(text("cdp-neighbors")),
                         [("SW3750.example.home", "gi7", "cisco WS-C3750G-24T", "GigabitEthernet1/0/23")])
        # A neighbour whose device id is not a MAC address is not in the lldp_table: UniFi draws the
        # topology from the chassis MAC, and there is none to give it.
        self.assertEqual(sg300_cli.cdp_neighbours(text("cdp-neighbors"), list(range(1, 11))), [])

    def test_vlans(self):
        got = sg300_cli.vlans(text("vlan"))
        self.assertEqual(sorted(got), [1, 10, 20, 30, 40])
        self.assertEqual(got[20]["name"], "Public")
        self.assertEqual(got[10]["name"], "Private")
        # The tagged and the untagged ports of each VLAN, as the switch's own table says them.
        self.assertEqual(got[20]["tagged"], {1, 2, 4, 5, 6, 7, 8, 9, 10})
        self.assertEqual(got[20]["ports"], set())
        self.assertEqual(got[1]["ports"], set(range(1, 11)))     # VLAN 1 is untagged on every port
        self.assertEqual(got[10]["ports"], set())               # a VLAN no port is in
        self.assertEqual(got[10]["tagged"], set())
        self.assertEqual(got[30]["tagged"], set(range(1, 11)))

    def test_switchport(self):
        got = sg300_cli.switchport(text("interfaces-switchport-gi2"))
        self.assertEqual(got["port"], 2)
        self.assertEqual(got["mode"], "trunk")
        self.assertEqual(got["native"], 1)                      # the native VLAN is untagged
        self.assertEqual(got["untagged"], {1})
        self.assertEqual(got["tagged"], {20, 30, 40})
        self.assertEqual(got["ingress_filtering"], True)
        self.assertEqual(got["gvrp"], "disabled")

    def test_poe(self):
        ports, nominal, consumed = sg300_cli.poe(text("power-inline"))
        self.assertEqual(nominal, 62.0)                         # the switch's own budget
        self.assertEqual(consumed, 4.0)                         # what it draws
        self.assertEqual(sorted(ports), list(range(1, 9)))      # the eight PoE ports, not the ten ports
        # gi2 has the access point on it and is on; the others are searching for a device.
        self.assertEqual(ports[2], {"enabled": True, "powered": True, "priority": "low", "class": "class3",
                                    "device": ""})
        self.assertEqual(ports[1]["powered"], False)
        self.assertEqual(ports[1]["class"], "class4")           # the class it would give
        self.assertEqual(ports[1]["enabled"], True)             # the port may supply power

    def test_poe_port(self):
        got = sg300_cli.poe_port(text("power-inline-gi2"))
        self.assertEqual(got["limit"], "30.0")                  # the port's own power limit
        self.assertEqual(got["counters"]["absent"], 9)
        self.assertEqual(got["counters"]["overload"], 0)
        self.assertIn("valid capacitor/resistor", got["status"])

    def test_uptime(self):
        # "277,16:26:57": 277 days, 16 hours, 26 minutes and 57 seconds.
        self.assertEqual(sg300_cli.uptime(text("system")), 277 * 86400 + 16 * 3600 + 26 * 60 + 57)
        self.assertIsNone(sg300_cli.uptime("nothing"))

    def test_system(self):
        got = sg300_cli.system(text("system"))
        self.assertEqual(got["name"], "switch000007")
        self.assertEqual(got["description"], "SG300-10PP 10-Port Gigabit PoE+ Managed Switch")
        self.assertEqual(got["mac"], "02:00:00:00:00:07")
        self.assertEqual(got["object_id"], "1.3.6.1.4.1.9.6.1.83.10.2")
        self.assertEqual(got["uptime"], 277 * 86400 + 16 * 3600 + 26 * 60 + 57)

    def test_chassis_mac(self):
        """The MAC the switch gives its neighbours is the one `show system` prints, in lower case."""
        self.assertEqual(sg300_cli.chassis_mac(text("system")), "02:00:00:00:00:07")
        self.assertEqual(sg300_cli.chassis_mac("System MAC Address:    02:00:00:00:00:07\n"), "02:00:00:00:00:07")
        # No MAC, or one that is not six bytes, is no chassis MAC: the controller must not be given a made-up one.
        for bad in ("", "nothing here\n", "System MAC Address:                       not-a-mac\n",
                    "System MAC Address:      02:00:00:00:00\n", "System MAC Address:      02:00:00:00:00:07:ff\n"):
            self.assertIsNone(sg300_cli.chassis_mac(bad), bad)

    def test_version(self):
        got = sg300_cli.version(text("version"))
        self.assertEqual(got["version"], "1.4.11.4")
        self.assertEqual(got["boot_version"], "1.3.5.06")
        self.assertEqual(got["hw_version"], "V01")
        self.assertEqual(got["built"], "02-Dec-2019")

    def test_inventory(self):
        got = sg300_cli.inventory(text("inventory"))
        self.assertEqual(got["pid"], "SG300-10PP-K9")
        self.assertEqual(got["vid"], "V01")
        self.assertEqual(got["description"], "SG300-10PP 10-Port Gigabit PoE+ Managed Switch")

    def test_cpu_utilization(self):
        self.assertEqual(sg300_cli.cpu_utilization(text("cpu-utilization")), 53)

    def test_spanning_tree(self):
        got = sg300_cli.spanning_tree(text("spanning-tree"))
        self.assertEqual(got["mode"], "rstp")
        self.assertEqual(got["root_mac"], "02:00:00:00:00:07")
        self.assertEqual(got["root_priority"], 32768)
        self.assertTrue(got["is_root"])
        # gi2 is the access point's port and is an edge port; gi7 is the uplink.
        self.assertEqual(got["ports"][2], {"enabled": True, "state": "forwarding", "role": "designated",
                                           "cost": 20000, "edge": True})
        self.assertEqual(got["ports"][7]["state"], "forwarding")
        self.assertEqual(got["ports"][7]["edge"], False)
        self.assertEqual(got["ports"][1]["state"], "disabled")  # the port is not in the tree
        self.assertNotIn(0, got["ports"])

    def test_errdisable(self):
        # No port is disabled on this switch: the table is empty.
        self.assertEqual(sg300_cli.errdisable(text("errdisable-interfaces")), {})

    def test_storm_control(self):
        got = sg300_cli.storm_control(text("storm-control"))
        self.assertEqual(sorted(got), list(range(1, 11)))
        self.assertEqual(got[2], {"state": "disabled", "enabled": False, "admin_rate": 100000,
                                  "oper_rate": 100000, "included": "BC", "kinds": frozenset({"broadcast"})})

    def test_storm_control_words_that_are_not_known_are_not_read(self):
        # "Included" words other than BC and MC were not seen on the switch: what cannot be read cannot be confirmed.
        got = sg300_cli.storm_control(text("storm-control").replace("gi2      Disabled 100000     100000                BC",
                                                                    "gi2      Enabled  5000       5000                  BC,UUC"))
        self.assertTrue(got[2]["enabled"])
        self.assertIsNone(got[2]["kinds"])
        got = sg300_cli.storm_control(text("storm-control").replace("gi2      Disabled 100000     100000                BC",
                                                                    "gi2      Enabled  5000       5000                  BC,MC"))
        self.assertEqual(got[2]["kinds"], frozenset({"broadcast", "multicast"}))

    def test_spanning_tree_detail(self):
        got = sg300_cli.spanning_tree_detail(text("spanning-tree-detail"))
        self.assertEqual(sorted(got), list(range(1, 11)))
        self.assertEqual(got[2], {"enabled": True, "state": "forwarding", "role": "designated", "cost": 20000,
                                  "portfast": True, "configured": "auto", "bpduguard": False})
        self.assertEqual(got[1]["state"], "disabled")
        self.assertFalse(got[1]["portfast"])

    def test_spanning_tree_detail_words_that_are_not_known_are_not_read(self):
        got = sg300_cli.spanning_tree_detail(
            text("spanning-tree-detail").replace("Port Fast: Yes (configured:Auto)", "Port Fast: Yes (configured:Fast)", 1))
        self.assertIsNone(got[2]["configured"])

    def test_port_security(self):
        got = sg300_cli.port_security(text("port-security"))
        self.assertEqual(sorted(got), list(range(1, 11)))
        self.assertEqual(got[2]["status"], "disabled")
        self.assertEqual(got[2]["learning"], "lock")
        self.assertEqual(got[2]["maximum"], 1)

    def test_port_channels(self):
        got = sg300_cli.port_channels(text("interfaces-port-channel"))
        self.assertEqual(sorted(got), list(range(1, 9)))
        self.assertEqual(got[1], set())                         # no port is in a channel

    def test_running_config(self):
        got = sg300_cli.running_config(text("running-config"))
        self.assertEqual(sorted(got.vlans), [1, 10, 20, 30, 40])
        self.assertEqual(got.vlans[20], "Public")
        self.assertEqual(got.management, [(1, "192.0.2.10")])
        self.assertEqual(got.gateway, "192.0.2.1")
        self.assertEqual(sorted(got.ports), list(range(1, 11)))
        self.assertEqual(got.ports[2]["name"], "AP A")
        self.assertEqual(got.ports[2]["tagged"], {20, 30, 40})
        self.assertEqual(got.ports[3]["tagged"], {30, 40})     # gi3 carries VLAN 30 and 40 only
        self.assertEqual(got.ports[1]["name"], None)
        self.assertEqual(got.ports[2]["shutdown"], False)

    def test_port_spec(self):
        self.assertEqual(sg300_cli.expand_ports("1-3,7"), [1, 2, 3, 7])
        self.assertEqual(sg300_cli.expand_ports("auto"), [])
        for bad in ("0", "3-1", "x", "1-", ""):
            with self.assertRaises(ValueError):
                sg300_cli.expand_ports(bad)


# --- the switch's own configuration ------------------------------------------------------------------------------

class Configuration(unittest.TestCase):
    def setUp(self):
        self.running = sg300_cli.running_config(text("running-config"))
        self.vlan_table = sg300_cli.vlans(text("vlan"))

    def test_ports(self):
        got = sg300.config(list(range(1, 11)), self.running, self.vlan_table)
        p = got.ports
        self.assertEqual(got.vlans, frozenset({1, 10, 20, 30, 40}))
        # The untagged VLAN of a port is not in the running config of this switch: a 300 series switch writes
        # `switchport trunk native vlan N` only when N is not the default. So it is read from the `show vlan`
        # table, whose "UnTagged Ports" column holds gi1-10 for VLAN 1: every port of this switch carries
        # VLAN 1 untagged. The capture of `show interfaces switchport gi2` says the same (native 1, untagged
        # {1}).
        self.assertEqual((p[1].enabled, p[1].name, p[1].native, p[1].tagged),
                         (True, None, 1, frozenset({20, 30, 40})))
        self.assertEqual((p[2].name, p[2].native, p[2].tagged), ("AP A", 1,
                                                                frozenset({20, 30, 40})))
        self.assertEqual(p[3].tagged, frozenset({30, 40}))      # gi3 carries VLAN 30 and 40 only

    def test_the_port_the_switch_does_not_have(self):
        got = sg300.config([1, 2, 99], self.running, self.vlan_table)
        self.assertEqual(got.ports[99].odd, "not found on the switch")

    def test_port_modes(self):
        self.assertEqual(sg300.port_mode(self.running.ports[1]), "trunk")
        self.assertIsNone(sg300.port_mode(None))


# --- the commands to tell the switch -----------------------------------------------------------------------------

class Commands(unittest.TestCase):
    def test_a_trunk(self):
        got = sg300_cli.config_port("gi1", {"mode": "trunk", "native": 1, "tagged": {20, 30, 40},
                                            "untagged": set(), "name": "AP", "shutdown": False})
        self.assertEqual(got, ["interface gi1", "switchport trunk native vlan 1",
                               "switchport trunk allowed vlan add 20,30,40", 'description "AP"',
                               "no shutdown", "exit"])

    def test_a_trunk_that_must_let_a_vlan_go(self):
        got = sg300_cli.config_port("gi1", {"mode": "trunk", "native": 1, "tagged": {20}, "untagged": set(),
                                            "current": {20, 30, 40}, "name": None, "shutdown": False})
        self.assertIn("switchport trunk allowed vlan remove 30,40", got)
        self.assertIn("switchport trunk allowed vlan add 20", got)

    def test_an_access_port(self):
        got = sg300_cli.config_port("gi3", {"mode": "access", "native": 30, "tagged": set(), "untagged": set(),
                                            "name": None, "shutdown": True})
        # The mode and the admin state are set. The VLAN of an access port is not set here: this switch's
        # capture holds no access-mode port (all ten are trunks), so the command it wants is not measured
        # yet. Left to the write-path card, which must capture one first.
        self.assertEqual(got[:2], ["interface gi3", "switchport mode access"])
        self.assertIn("shutdown", got)
        self.assertNotIn("no shutdown", got)

    def test_a_vlan(self):
        self.assertEqual(sg300_cli.config_vlan(50, "Lab"), ["vlan database", "vlan 50", 'name "Lab"', "exit"])

    def test_poe(self):
        self.assertEqual(sg300_cli.config_poe(2, enabled=False), ["interface gi2", "power inline never", "exit"])
        self.assertEqual(sg300_cli.config_poe(2, enabled=True, priority="critical", limit=15400),
                         ["interface gi2", "power inline auto", "power inline priority critical",
                          "power inline limit 15400", "exit"])

    def test_vlan_lists(self):
        self.assertEqual(sg300_cli._vlan_text([20, 30, 40, 41]), "20,30,40-41")
        self.assertEqual(sg300_cli._vlan_text([7]), "7")


# --- the backend against the emulator ------------------------------------------------------------------------------

class OnlyReads(unittest.TestCase):
    """The session sends a list of what a read may be, not a list of what it may not; a command that changes the switch
    goes only when the caller says so."""

    class Proc:
        def __init__(self):
            self.sent = []
            self.stdin = self
            self.stdout = self

        def write(self, text):
            self.sent.append(text)

    def refused(self, command, **kw):
        import asyncio
        proc = self.Proc()
        cli = sg300.Cli(proc)
        with self.assertRaises(sg300.CliError):
            asyncio.run(cli.run(command, **kw))
        self.assertEqual(proc.sent, [], f"{command!r} reached the switch")

    def test_commands_that_change_the_switch_are_not_sent_by_a_read(self):
        for command in ("vlan 99", "shutdown", "reload", "reload in 5", "configure terminal", "interface gi3",
                        "clear counters", "copy running-config startup-config", "write memory", "no shutdown",
                        "description x", "power inline never", "switchport mode trunk", "exit", "end", "login"):
            with self.subTest(command=command):
                self.refused(command)

    def test_a_show_command_with_something_after_it_is_not_sent(self):
        for command in ("show vlan\nreload", "show vlan; reload", "show vlan | reload", "show", "show ",
                        " show vlan", "show vlan\n", "terminal length 0", "terminal datadump now"):
            with self.subTest(command=command):
                self.refused(command)

    def test_a_line_break_is_refused_even_when_writing_is_allowed(self):
        for command in ("description x\nreload", "description x\rreload", "show vlan\nreload"):
            with self.subTest(command=command):
                self.refused(command, allow_write=True)

    def test_what_the_backend_reads_with_is_allowed(self):
        for command in list(sg300.SHOW.values()) + ["terminal datadump", "show interfaces counters gigabitethernet 10"]:
            with self.subTest(command=command):
                self.assertTrue(sg300.READ.fullmatch(command), command)


class Emulated(unittest.TestCase):
    """The backend against the emulator: the switch answers as the recorded one does."""

    def backend(self, switch, **env):
        """A backend that reads from the emulator, with the settings a test needs."""
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"SG300_HOST": "127.0.0.1", "SG300_PORT": str(switch.port), "SG300_USER": "reader",
               "SG300_PW": "secret", **env}
        with mock.patch.dict(os.environ, env):
            return sg300.Sg300Backend(d.name)

    def test_the_cpu_load_is_in_the_inform(self):
        # `show cpu utilization` answers "five seconds: 53%". The figure goes into the inform as
        # system-stats.cpu, so the controller shows the switch's own load and not the agent's guess.
        switch = Sg300()
        b = self.backend(switch)
        rows, system, lldp, _ = b.read_state()
        self.assertEqual(system["cpu"], "53")
        self.assertEqual(system["uptime"], 277 * 86400 + 16 * 3600 + 26 * 60 + 57)
        self.assertIn("show cpu utilization", switch.typed)
        # The rest of the read still works: the ten ports, and the one LLDP neighbour.
        self.assertEqual(len(rows), 10)
        self.assertEqual([n["local_port_idx"] for n in lldp], [2])

    def test_the_real_mac_goes_out_as_service_mac(self):
        """The controller knows the switch by DEVICE_MAC only. A neighbour names the switch by its real MAC (the access
        point's own uplink record, the Catalyst's LLDP entry for the port toward this switch): that MAC goes out as
        service_mac, so the neighbour resolves to this switch and not to an unknown device on the wrong switch."""
        b = self.backend(Sg300())
        self.assertIsNone(b.chassis)                # nothing is known before the first read
        b.read_state()
        self.assertEqual(b.chassis, "02:00:00:00:00:07")
        b.tick()
        state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
        with mock.patch.object(dragoman, "MAC", "02:00:00:00:ee:04"):
            self.assertEqual(dragoman.payload(state, b, "192.0.2.2")["service_mac"], "02:00:00:00:00:07")

    def test_the_real_mac_is_kept_when_a_read_does_not_have_it(self):
        """A read whose `show system` has no MAC (busy switch, garbled answer) leaves the MAC the last read found: the
        neighbours do not stop knowing the switch for a minute."""
        b = self.backend(Sg300(garble={"show system": "System Name:   switch\n"}))
        b.chassis = "02:00:00:00:00:07"
        rows, system, _, _ = b.read_state()
        self.assertEqual(len(rows), 10)
        self.assertEqual(b.chassis, "02:00:00:00:00:07")

    def test_no_real_mac_when_the_switch_does_not_say(self):
        """A switch that never says its MAC sends none: service_mac stays the agent's own."""
        b = self.backend(Sg300(garble={"show system": "System Name:   switch\n"}))
        b.read_state()
        self.assertIsNone(b.chassis)

    def test_a_switch_that_has_no_cpu_command(self):
        # A firmware without `show cpu utilization` costs the figure and nothing else: the read goes on.
        switch = Sg300(garble={"show cpu utilization": "% Unrecognized command"})
        b = self.backend(switch)
        rows, system, _, _ = b.read_state()
        self.assertNotIn("cpu", system)
        self.assertEqual(len(rows), 10)


# --- every captured command, played back --------------------------------------------------------------------------

class Replay(unittest.TestCase):
    """Every command that was captured, asked of the emulator, answered the way the capture holds it.

    The fixtures are the recorded output of one SG300-10PP on 2026-12-24. Each file starts with the
    `$ command` line of the capture, and holds the switch's answer after it. The emulator answers from
    those files, so this test says the emulator does not drift away from the recording: every captured
    read command, asked over SSH the way the backend asks it, comes back with the recorded text.

    The commands the firmware refuses are the measured gaps, and they are refused the same way.
    """

    def backend(self, switch):
        """A backend that reads from the emulator, with the settings a test needs."""
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"SG300_HOST": "127.0.0.1", "SG300_PORT": str(switch.port), "SG300_USER": "reader",
               "SG300_PW": "secret"}
        with mock.patch.dict(os.environ, env):
            return sg300.Sg300Backend(d.name)

    def test_every_captured_command_answers_the_capture(self):
        switch = Sg300()
        b = self.backend(switch)
        # The read commands the emulator knows, minus the ones that change the switch. Every one of them
        # was captured, so every one of them has a file in the fixtures.
        answers = emulator_answers()
        commands = [c for c, f in answers.items() if f and not c.startswith("copy ")]
        self.assertGreaterEqual(len(commands), 30)
        for command in commands:
            with self.subTest(command=command):
                name = answers[command]
                self.assertTrue(os.path.exists(os.path.join(HERE, name)),
                                f"{command} has no capture in the fixtures")
                got = b._get([command])[command]
                self.assertEqual(got, recorded_answer(name))
                # The command really was asked: the emulator saw it.
                self.assertIn(command, switch.typed)

    def test_the_commands_the_firmware_refuses(self):
        # The two measured gaps: the switch refuses them with its own words, and the backend leaves the
        # answer out instead of sending something the switch never said.
        switch = Sg300()
        b = self.backend(switch)
        for command, answer in emulator_refused().items():
            with self.subTest(command=command):
                got = b._get([command])[command]
                self.assertEqual(got, "")
                self.assertIn(command, switch.typed)

    def test_the_read_sends_only_read_commands(self):
        # The read asks the switch for the commands in SHOW and nothing else. `terminal datadump` is the
        # switch's own way of turning the pager off and is sent once at the start of the session; anything
        # that configures is refused by Cli.run() before it is sent.
        switch = Sg300()
        b = self.backend(switch)
        b.read_state()
        for command in switch.typed:
            self.assertTrue(command.startswith("show ") or command == "terminal datadump",
                            f"the read sent {command!r}")


class CaptureTool(unittest.TestCase):
    """tools/sg300-captures.py hides what a capture says about the switch's own MAC address."""

    def tool(self):
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), "..", "tools", "sg300-captures.py")
        spec = importlib.util.spec_from_file_location("sg300_captures", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_host_name_the_switch_makes_from_its_mac_is_masked(self):
        tool = self.tool()
        text = "switchaabbcc#show system\nSystem Name:  switchaabbcc\nSystem MAC Address:  aa:bb:cc:dd:ee:ff\n"
        got = tool.mask_text(text, {})
        self.assertNotIn("aabbcc", got.lower())
        self.assertNotIn("aa:bb:cc", got.lower())
        self.assertIn("switch000007#show system", got)

    def test_a_name_that_only_looks_like_it_is_left_alone(self):
        tool = self.tool()
        self.assertEqual(tool.mask_text("switchxxxxxx(config)#\nswitchover\nswitch12\n", {}), "switchxxxxxx(config)#\nswitchover\nswitch12\n")

    def test_no_fixture_carries_a_host_name_made_from_a_real_mac(self):
        import re
        for name in os.listdir(HERE):
            if name.endswith(".txt"):
                for found in re.findall(r"\bswitch[0-9a-fA-F]{6}\b", text(name[:-4])):
                    self.assertEqual(found, "switch000007", name)


class Garbled(unittest.TestCase):
    """A switch that answers with broken output: the agent does not crash, and it keeps what it had."""

    def backend(self, switch):
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"SG300_HOST": "127.0.0.1", "SG300_PORT": str(switch.port), "SG300_USER": "reader",
               "SG300_PW": "secret"}
        with mock.patch.dict(os.environ, env):
            return sg300.Sg300Backend(d.name)

    def test_a_garbled_answer_keeps_the_last_good_reading(self):
        # The link breaks mid-output: the switch sends half a table. The read fails, the agent does not
        # crash, and the port table it reported last time is still the one it reports: a broken answer
        # never empties the controller's view of the switch.
        switch = Sg300()
        b = self.backend(switch)
        b._read(time.time())
        self.assertEqual(len(b._rows), 10)
        self.assertFalse(b.table_stale)
        self.assertEqual(b._sys.get("cpu"), "53")

        # Now the switch answers with broken output.
        switch.garble = {"show interfaces status": "gi1  1G-Copper  --  --  --  --  Dow"}
        b._read(time.time())
        # The read failed, and the agent says so instead of pretending the switch is empty.
        self.assertTrue(b.table_stale)
        # The last good reading is still there: the ten ports and the CPU figure.
        self.assertEqual(len(b._rows), 10)
        self.assertEqual(b._sys.get("cpu"), "53")

        # The switch answers again: the agent reads it and stops saying the table is stale.
        switch.garble = {}
        b._read(time.time())
        self.assertFalse(b.table_stale)
        self.assertEqual(len(b._rows), 10)

    def test_a_garbled_answer_costs_one_field_and_nothing_else(self):
        # The switch breaks on one command only. The other answers still come in, so the reading keeps
        # everything that was not broken.
        switch = Sg300(garble={"show cpu utilization": "five seconds: 5"})
        b = self.backend(switch)
        b._read(time.time())
        # The broken answer holds no parsable figure, so none is claimed.
        self.assertNotIn("cpu", b._sys)
        # Everything else is there: the ten ports, the uptime.
        self.assertEqual(len(b._rows), 10)
        self.assertEqual(b._sys.get("uptime"), 277 * 86400 + 16 * 3600 + 26 * 60 + 57)

    def test_a_switch_that_answers_nothing_at_all(self):
        # The switch stops answering mid-command: the read fails loudly instead of sending a half-built
        # inform to the controller.
        switch = Sg300(garble={"show interfaces status": ""})
        b = self.backend(switch)
        with self.assertRaises(sg300_cli.SwitchError):
            b.read_state()

    def test_a_switch_that_stops_answering_at_all(self):
        # The session dies mid-command: that is a connection error, not a parse error.
        switch = Sg300()
        b = self.backend(switch)
        switch.close()
        with self.assertRaises(ConnectionError):
            b.read_state()


class NamedVlansTest(unittest.TestCase):
    """The VLANs the controller's config names are the ids in `switch.vlan.<index>.id=<id>`, not the indexes."""

    def named(self, cfg):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"SG300_HOST": "127.0.0.1", "SG300_USER": "u", "SG300_PW": "p"}):
            b = sg300.Sg300Backend(d)
        b._cfg = cfg
        return b._named_vlans()

    def test_the_id_is_taken_and_not_the_index(self):
        # Found on a real SG300-10PP: indexes 2, 3 and 4 held VLANs 20, 30 and 40, and the plan was to delete the
        # VLANs 20, 30 and 40 and to create 2, 3 and 4. The emulator's recordings had index and id alike.
        cfg = "".join(f"switch.vlan.{i}.id={v}\nswitch.vlan.{i}.status=enabled\n"
                      for i, v in ((1, 1), (2, 20), (3, 30), (4, 40)))
        self.assertEqual(self.named(cfg), {1, 20, 30, 40})

    def test_a_disabled_entry_and_an_id_out_of_range_are_left_out(self):
        cfg = ("switch.vlan.1.id=1\nswitch.vlan.2.id=20\nswitch.vlan.2.status=disabled\n"
               "switch.vlan.3.id=5000\nswitch.vlan.4.id=40\n")
        self.assertEqual(self.named(cfg), {1, 40})

    def test_a_config_with_no_vlans_names_none(self):
        self.assertIsNone(self.named("switch.port.1.name=x\n"))


class WritePortsSettingTest(unittest.TestCase):
    base = {"DEVICE_BACKEND": "sg300", "DEVICE_MAC": "02:00:00:00:ee:02", "INFORM_URL": "http://198.18.1.1:8080/inform",
            "SG300_HOST": "192.0.2.10", "SG300_USER": "u", "SG300_PW": "p"}

    def check(self, **env):
        import settings
        return settings.validate({**self.base, **env})

    def test_a_port_that_the_switch_does_not_have_is_an_error(self):
        errors, _ = self.check(SG300_WRITE_PORTS="12")
        self.assertTrue(any("SG300_WRITE_PORTS" in e for e in errors), errors)

    def test_a_port_that_it_has_is_fine(self):
        errors, _ = self.check(SG300_WRITE_PORTS="3")
        self.assertEqual([e for e in errors if "SG300_WRITE_PORTS" in e], [])

    def test_applying_without_write_ports_is_warned_about(self):
        _, warnings = self.check(SG300_APPLY="1")
        self.assertTrue(any("SG300_WRITE_PORTS" in w for w in warnings), warnings)
        _, warnings = self.check(SG300_APPLY="1", SG300_WRITE_PORTS="3")
        self.assertFalse(any("SG300_WRITE_PORTS" in w for w in warnings), warnings)

    def test_applying_with_the_watchdog_off_is_an_error(self):
        # The switch undoes a change that cuts the agent off only when the watchdog is armed.
        errors, _ = self.check(SG300_APPLY="1", SG300_ROLLBACK="0")
        self.assertTrue(any("SG300_ROLLBACK" in e for e in errors), errors)
        errors, _ = self.check(SG300_APPLY="1")
        self.assertFalse(any("SG300_ROLLBACK" in e for e in errors), errors)
        errors, _ = self.check(SG300_ROLLBACK="0")
        self.assertFalse(any("SG300_ROLLBACK" in e for e in errors), errors)

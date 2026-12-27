"""The parsers of the SG350 backend (agent/sg350.py) on the samples in Cisco's reference for firmware 2.1 and on recorded output of the
300 series, whose tables look the same (tests/fixtures/sg350, NOTICE)."""
import os
import re
import unittest

import tests.util
import clishell
import sg350
from clishell import CliError
from portcfg import ALL


def fixture(name):
    with open(os.path.join(tests.util.ROOT, "tests", "fixtures", "sg350", name)) as fh:
        return fh.read()


SAMPLE = dict(re.findall(r"^### (.*)\n((?:(?!### ).*\n)*)", fixture("reference-21.txt"), re.M))


class Reference(unittest.TestCase):
    def test_switchport(self):
        self.assertEqual(sg350.switchports(SAMPLE["show interfaces switchport"]), {"te1/0/1": ("", "access", 1, 1, ALL, True)})

    def test_switchport_in_other_modes(self):
        text = SAMPLE["show interfaces switchport"]
        for a, b, want in (("Mode: access", "Mode: general", "in general mode"), ("Switchport: enable", "Switchport: disable", "a routed port"),
                           ("Mode: access", "Mode: trunk", "")):
            self.assertEqual(sg350.switchports(text.replace(a, b))["te1/0/1"][0], want)
        self.assertEqual(sg350.switchports(text.replace("Access Mode VLAN: 1", "Access Mode VLAN: 7 (Inactive)"))["te1/0/1"][2], 7)
        self.assertIsNone(sg350.switchports(text.replace("Native Mode VLAN: 1", "Native Mode VLAN: none"))["te1/0/1"][3])
        listed = text.replace("VLANs: 1\n2-4094 (Inactive)", "VLANs: 1,5-6\n7,\n9 (Inactive)")
        self.assertEqual(sg350.switchports(listed)["te1/0/1"][4], {1, 5, 6, 7, 9})
        with self.assertRaises(CliError):
            sg350.switchports(text.replace("Trunking VLANs", "Trunks"))

    def test_the_older_switchport_layout_is_not_guessed_at(self):
        with self.assertRaises(CliError):
            sg350.switchports("Port : gi1\nPort Mode: Trunk\n")

    def test_spanning_tree(self):
        t = sg350.tree(SAMPLE["show spanning-tree"])
        self.assertEqual((t["te1/0/1"], t["te1/0/4"]), (("root", "forwarding", 20000, False), ("alternate", "discarding", 20000, False)))
        self.assertEqual((t["te1/0/3"][0], t["te1/0/5"][1]), (None, None))
        text = SAMPLE["show spanning-tree detail"]
        self.assertEqual(sg350.bridge(text), (True, "RSTP", 36864))
        self.assertEqual(sg350.tree_ports(text), {"te1/0/1": (True, "disabled", False), "te1/0/3": (False, "disabled", False)})
        self.assertEqual(sg350.bridge("Spanning tree disabled (BPDU filtering) mode RSTP\nRoot ID Priority N/A\n  Bridge ID Priority 4096\n"),
                         (False, "RSTP", 4096))
        self.assertEqual(sg350.bridge("Spanning tree enabled mode RSTP\nRoot ID Priority 8192\nThis switch is the Root.\n"), (True, "RSTP", 8192))

    def test_an_unknown_word_stops_the_agent(self):
        with self.assertRaises(CliError):
            sg350.tree_ports(SAMPLE["show spanning-tree detail"].replace("(configured:no)", "(configured:maybe)"))

    def test_counters(self):
        self.assertEqual(sg350.counters(SAMPLE["show interfaces counters"])["te1/0/1"],
                         {"rx_bytes": 0, "rx_packets": 0, "rx_multicast": 0, "rx_broadcast": 0, "tx_bytes": 7051, "tx_packets": 36,
                          "tx_multicast": 1, "tx_broadcast": 35})

    def test_port_channels(self):
        with self.assertRaises(ValueError):                 # "1" names no port: which one is not guessed
            sg350.lags(SAMPLE["show interfaces port-channel"])
        self.assertEqual(sg350.lags("Channel  Ports\n-------  -----\nPo1      Active: gi1-2,Inactive: gi5\nPo2\n"), {"gi1": 1, "gi2": 1, "gi5": 1})

    def test_the_rest(self):
        self.assertEqual(sg350.vlans(SAMPLE["show vlan"]), {1, 10, 91})
        self.assertEqual(sg350.system(SAMPLE["show system"], SAMPLE["show cpu utilization"]),
                         ({"uptime": 268066, "cpu": "3"}, {"has_temperature": True, "general_temperature": 42}))
        self.assertEqual(sg350.closed(SAMPLE["show errdisable interfaces"]), {"te1/0/1": "stp-bpdu-guard"})


class Recorded(unittest.TestCase):
    def test_status(self):
        s = sg350.status(fixture("status-300.txt"))
        self.assertEqual(list(s), [f"gi{n}" for n in range(1, 29)])
        self.assertEqual((s["gi1"], s["gi4"], s["gi28"]), (("1G-Copper", True, 100, True), ("1G-Copper", True, 0, False), ("1G-Combo-F", True, 1000, True)))

    def test_descriptions(self):
        d = sg350.descriptions(fixture("description-300.txt"))
        self.assertEqual((len(d), d["fa2"], d["fa5"], d["gi4"]), (28, "Printer", "", "Eltex2124-8 - gi1/0/5"))

    def test_macs(self):
        m = sg350.macs(fixture("mac-300.txt"), {})
        self.assertEqual((sum(map(len, m.values())), len(m["gi2"]), m["gi28"][0]["vlan"]), (12, 3, 300))
        self.assertEqual(sg350.macs("  1   02:00:00:00:00:01   Po1   dynamic\n", {1: "gi3"})["gi3"][0]["mac"], "02:00:00:00:00:01")

    def test_neighbours_in_several_lines(self):
        n = sg350.neighbours(fixture("lldp-300.txt"), [f"gi{i}" for i in range(1, 25)])
        self.assertEqual([(x["local_port_idx"], x["port_id"]) for x in n],
                         [(10, "02:00:00:00:00:01"), (21, "Gi0"), (22, "02:00:00:00:00:03"), (23, "Gi0"), (24, "Gi0")])

    def test_vlans_version_and_address(self):
        self.assertEqual(sg350.vlans(fixture("vlan-300.txt")), {1, 29, 402, 3130, 3131, 3132, 3133})
        self.assertEqual(sg350.version(fixture("version-24.txt")), "2.4.0.94")
        self.assertEqual(sg350.addressed(fixture("ip-300.txt")), {355})


class Words(unittest.TestCase):
    def test_names_of_ports(self):
        for a, b in (("GigabitEthernet1", "gi1"), ("gi1", "gi1"), ("TenGigabitEthernet1/0/1", "te1/0/1"), ("Po1", "po1")):
            self.assertEqual(sg350.short(a), b)
        self.assertEqual(sg350.expand("gi1-3,te1/0/1-2"), ["gi1", "gi2", "gi3", "te1/0/1", "te1/0/2"])
        for bad in ("1-3", "po1", "gi3-1", "vlan1"):
            with self.subTest(bad), self.assertRaises(ValueError):
                sg350.expand(bad)

    def test_a_refusal_and_a_message_of_its_log(self):
        for text, no in (("% bad parameter value\n", True), ("% Unrecognized command", True), ("%LINK-I-Up:  gi1\n", False), ("", False),
                         ("24-Dec-2026 11:27:50 %COPY-N-TRAP: done", False)):
            self.assertEqual(bool(sg350.Cli.refused.search(text)), no, text)

    def test_the_question_before_saving(self):
        for text in ("Overwrite file [startup-config].... (Y/N)[N] ?", "Overwrite file [startup-config] ?[Yes/press any key for no]....", "Go on? (Y/N) [Y]"):
            self.assertTrue(sg350.Writer.question.search(text) and sg350.Writer.may_end.search(text), text)

    def test_the_pager(self):
        text = "gi1\r\nMore: <space>,  Quit: q or CTRL+Z, One line: <return> \r                                  \rgi2\r\n"
        self.assertEqual([x for x in clishell.clean(text, sg350.Cli.pager).split("\n") if x], ["gi1", "gi2"])


if __name__ == "__main__":
    unittest.main()

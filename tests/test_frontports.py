"""Which ports a Catalyst and a Juniper have (agent/frontports.py), and how discover.py asks for them."""
import json
import os
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from unittest import mock

import tests.util
import cisco
import discover
import frontports
import junos

ABSENT, EMPTY, UP = "if-oper-state-not-present", "if-oper-state-lower-layer-down", "if-oper-state-ready"


def lines(prefix, numbers, state=EMPTY):
    return [{"name": f"{prefix}{n}", "oper-status": state} for n in numbers]


# A 3850-24T with the 2x10G module: slots 1 and 2 are gigabit there, 3 and 4 ten gigabit. The names of the other modules' ports are not present.
C3850 = [{"name": "GigabitEthernet0/0", "oper-status": UP}, {"name": "Vlan1", "oper-status": UP}, {"name": "Port-channel1", "oper-status": EMPTY},
         *lines("GigabitEthernet1/0/", range(1, 25)), *lines("GigabitEthernet1/1/", (1, 2)), *lines("GigabitEthernet1/1/", (3, 4), ABSENT),
         *lines("TenGigabitEthernet1/1/", (1, 2), ABSENT), *lines("TenGigabitEthernet1/1/", (3, 4)), *lines("FortyGigabitEthernet1/1/", (1, 2), ABSENT)]


class Catalyst(unittest.TestCase):
    def test_only_the_fitted_module_counts(self):
        spec, left = frontports.catalyst(C3850)
        self.assertEqual((spec, left), ("Gi1/0/1-24,Gi1/1/1-2,Te1/1/3-4", []))
        self.assertEqual(len(cisco.expand_ports(spec)), 28)

    def test_a_recorded_3850(self):
        with open(os.path.join(tests.util.FIXTURES, "telemetry_interfaces.json")) as fh:
            recorded = json.load(fh)["Cisco-IOS-XE-interfaces-oper:interface"]
        self.assertEqual(frontports.catalyst(recorded)[0], "Gi1/0/1,Gi1/0/11,Te1/1/3-4")      # five of its interfaces were kept

    def test_others(self):
        self.assertEqual(frontports.catalyst(lines("TenGigabitEthernet2/0/", range(1, 13)))[0], "Te2/0/1-12")
        spec, left = frontports.catalyst(lines("GigabitEthernet1/0/", (1, 2)) + lines("FortyGigabitEthernet1/1/", (1,), UP) + lines("AppGigabitEthernet1/0/", (1,), UP))
        self.assertEqual((spec, left), ("Gi1/0/1-2", ["FortyGigabitEthernet1/1/1"]))

    def test_unsure(self):
        for answer, word in (([], "no gigabit"), (lines("GigabitEthernet1/0/", (1,)) + lines("GigabitEthernet2/0/", (1,)), "stack"),
                             (lines("GigabitEthernet1/1/", (1,)) + lines("TenGigabitEthernet1/1/", (1,)), "both")):
            with self.assertRaisesRegex(frontports.Unsure, word):
                frontports.catalyst(answer)

    def ask(self, *answers):
        rc, said = mock.Mock(), []
        rc.get.side_effect = answers
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cisco, "Restconf", return_value=rc):
            return discover.front_ports({"DEVICE_BACKEND": "cisco", "CISCO_HOST": "h", "CISCO_USER": "u", "CISCO_PW": "p"}, tmp, said.append), said

    def test_asking_it(self):
        key = "Cisco-IOS-XE-interfaces-oper:interface"
        got, said = self.ask({key: C3850}, {key: [{"name": "a", "phys-address": "02:00:00:00:00:0B"}, {"name": "b", "phys-address": "02:00:00:00:00:0a"}, {"name": "c"}]})
        self.assertEqual((got, said), (("Gi1/0/1-24,Gi1/1/1-2,Te1/1/3-4", "02:00:00:00:00:0a"), []))
        self.assertIsNone(self.ask({key: C3850}, urllib.error.HTTPError("u", 400, "no such leaf", {}, None))[0][1])
        with self.assertRaisesRegex(discover.Stop, "classic IOS"):
            self.ask(urllib.error.HTTPError("u", 404, "Not Found", {}, None))


    def test_the_whole_way_on_recorded_answers(self):
        import cisco_session
        with open(os.path.join(tests.util.FIXTURES, "telemetry_interfaces.json")) as fh:
            recorded = json.load(fh)
        rc, before = mock.Mock(), dict(os.environ)
        rc.get.side_effect = lambda path: recorded if "interfaces-oper" in path else {}
        env = {"DEVICE_BACKEND": "cisco", "CISCO_HOST": "192.0.2.10", "CISCO_USER": "u", "CISCO_PW": "s3cret", "CISCO_APPLY": "1", "CISCO_UPLINK": "3"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cisco, "Restconf", return_value=rc), \
                mock.patch.object(cisco.CiscoBackend, "_show", mock.Mock(side_effect=cisco_session.SessionError("no SSH here"))), \
                mock.patch.object(cisco.CiscoBackend, "_push", mock.Mock(side_effect=AssertionError("something was sent"))):
            seen = discover.complete(env, tmp, lambda text: None)
            self.assertEqual(sorted(n for n in os.listdir(tmp)), ["device.json"])
        self.assertEqual((env["CISCO_PORTS"], env["DEVICE_MODEL"], env["CISCO_APPLY"]), ("Gi1/0/1,Gi1/0/11,Te1/1/3-4", "USFXG", "1"))
        self.assertEqual([(p[0], p[1], p[2] > 0) for p in seen.ports], [(1, "GigabitEthernet1/0/1", False), (2, "GigabitEthernet1/0/11", True),
                                                                      (3, "TenGigabitEthernet1/1/3", True), (4, "TenGigabitEthernet1/1/4", False)])
        self.assertEqual(dict(os.environ), before)


class Juniper(unittest.TestCase):
    def test_an_empty_cage_is_there_too(self):
        names = [f"ge-0/0/{n}" for n in range(12)] + ["xe-0/1/1", "me0", "vlan", "irb", "lo0", "bme0"]
        blocks = {(0, 0): "12x10/100/1000 Base-T", (0, 1): "2x10G SFP/SFP+"}
        self.assertEqual(discover.spec(frontports.juniper(names, blocks)), "ge-0/0/0-11,xe-0/1/0-1")

    def test_a_gigabit_module_in_a_cage_keeps_its_name(self):
        got = frontports.juniper(["ge-0/0/0", "ge-0/1/0"], {(0, 0): "1x10/100/1000 Base-T", (0, 1): "2x10G SFP/SFP+"})
        self.assertEqual(got, ["ge-0/0/0", "ge-0/1/0", "xe-0/1/1"])

    def test_a_stacking_port_without_an_interface_is_left_out(self):
        self.assertEqual(frontports.juniper(["ge-0/0/0"], {(0, 0): "1x10/100/1000 Base-T", (0, 1): "2x40G QSFP"}), ["ge-0/0/0"])
        self.assertEqual(frontports.juniper(["ge-0/0/0", "et-0/1/0"], {(0, 1): "2x40G QSFP"}), ["ge-0/0/0", "et-0/1/0"])

    def test_a_virtual_one(self):
        self.assertEqual(discover.spec(frontports.juniper(["xe-0/0/0", "xe-0/0/1", "gr-0/0/0"], {(0, 0): "48x 10G-SFP+"})), "xe-0/0/0-47")

    def test_unsure(self):
        for names, blocks, word in (([], {}, "no port"), (["ge-0/0/0", "ge-1/0/0"], {}, "virtual chassis"), (["ge-0/0/0"], {(1, 0): "24x"}, "virtual chassis"),
                                    (["xe-0/0/0:0"], {}, "channels")):
            with self.assertRaisesRegex(frontports.Unsure, word):
                frontports.juniper(names, blocks)

    def test_the_answers_are_read(self):
        # As a vQFX on Junos 19.4 answers, with an EX2300-C's block.
        blocks = ET.fromstring('<rpc-reply><fpc-information style="pic-style"><fpc><slot>0</slot><state>Online</state><description>X</description><pic>'
                               "<pic-slot>1</pic-slot><pic-state>Online</pic-state><pic-type>2x10G SFP/SFP+</pic-type></pic></fpc><fpc><slot>1</slot>"
                               "<state>Empty</state></fpc></fpc-information></rpc-reply>")
        interfaces = ET.fromstring("<r><interface-information><physical-interface><name>\nge-0/0/0\n</name></physical-interface></interface-information></r>")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"JUNOS_HOST": "h", "JUNOS_USER": "u", "JUNOS_PW": "p", "JUNOS_PORTS": "ge-0/0/0"}):
            b = junos.JunosBackend(tmp)
            with mock.patch.object(b, "_run", return_value={"interfaces": interfaces, "blocks": blocks}), mock.patch.object(b, "_get", mock.Mock()):
                self.assertEqual(b.front_ports(), ["ge-0/0/0", "xe-0/1/0", "xe-0/1/1"])


class Together(unittest.TestCase):
    ENV = {"DEVICE_BACKEND": "junos", "JUNOS_HOST": "192.0.2.10", "JUNOS_USER": "u", "JUNOS_PW": "p"}

    def complete(self, folder, **env):
        env, seen = {**self.ENV, **env}, []
        with mock.patch.object(discover, "front_ports", lambda e, d, s: seen.append("asked") or ("ge-0/0/0-11,xe-0/1/0-1", None)), \
                mock.patch.object(discover, "look", lambda e, d, own=None: discover.Look([(i, "", 0, 0) for i in range(len(junos.portcfg.expand_ports(e["JUNOS_PORTS"])))],
                                                                                       None, "02:00:00:00:00:01")):
            discover.complete(env, folder, lambda text: None)
        return env, seen

    def test_ports_model_and_mac(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, seen = self.complete(tmp)
            self.assertEqual((first["JUNOS_PORTS"], first["DEVICE_MODEL"], seen), ("ge-0/0/0-11,xe-0/1/0-1", "USXG", ["asked"]))
            self.assertEqual(self.complete(tmp), (first, []))

    def test_named_ports_stay(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, seen = self.complete(tmp, JUNOS_PORTS="ge-0/0/0-3")
            self.assertEqual((env["JUNOS_PORTS"], env["DEVICE_MODEL"], seen), ("ge-0/0/0-3", "USFXG", []))
            self.assertEqual(self.complete(tmp, JUNOS_PORTS="ge-0/0/0-3", DEVICE_MAC="74:83:c2:12:34:56")[1], [])


if __name__ == "__main__":
    unittest.main()

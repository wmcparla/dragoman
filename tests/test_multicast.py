import json
import os
import tempfile
import unittest
from unittest import mock

from tests.util import every_port, fixture
import blocklist
import cisco
import cisco_drift as drift
import cisco_multicast as multicast
import dragoman

PORTS_12 = cisco.expand_ports("Te2/0/1-12")
PORTS_24 = cisco.expand_ports("Gi1/0/1-24,Te1/1/3-4")
LAB = every_port(12) + fixture("system_cfg_multicast_lab.txt")


def lab(text=LAB, blocked=None, own=frozenset()):
    return cisco.render(cisco.parse_cfg(text), PORTS_12, blocked=blocked, own_macs=own)


def udm(extra=""):
    return cisco.render(cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt") + "\n" + extra), PORTS_24)


def running(top):
    return "\n".join(["Building configuration...", "version 16.12", "hostname sw1"] + list(top) + ["end"])


VLANS = "1    default    active\n30   VLAN0030   active\n"


class ParseTest(unittest.TestCase):
    def test_lab_keys(self):
        mc = cisco.parse_cfg(LAB)["multicast"]
        v30 = mc["vlans"][30]
        self.assertEqual((v30["igmp_snooping"], v30["igmp_fastleave"], v30["igmp_querier"]),
                         ("true", "true", "192.0.2.30"))
        self.assertEqual(v30["mroute_port"], {1: 9, 2: 10})
        self.assertEqual(v30["mroute_lag"], {1: 1})
        self.assertNotIn(1, mc["vlans"])   # no keys for a VLAN without snooping
        self.assertEqual(mc["global"], {"forward_unk_mcast_router_ports": "false", "flood_known_protocols": "true"})


class RenderTest(unittest.TestCase):
    def test_lab_config(self):
        desired, notes = lab()
        g = desired["global"]
        # Snooping, fast leave and the querier with its address and timers on VLAN 30; the global querier on,
        # since a VLAN's querier runs only under it.
        for line in ("ip igmp snooping querier", "ip igmp snooping vlan 30", "ip igmp snooping vlan 30 immediate-leave",
                     "ip igmp snooping vlan 30 querier", "ip igmp snooping vlan 30 querier address 192.0.2.30",
                     "ip igmp snooping vlan 30 querier max-response-time 10",
                     "ip igmp snooping vlan 30 querier query-interval 125"):
            self.assertIn(line, g)
        # VLAN 1 has no keys: snooping off, and no querier there while the global one runs.
        self.assertIn("no ip igmp snooping vlan 1", g)
        self.assertIn("no ip igmp snooping vlan 1 querier", g)
        self.assertLess(g.index("no ip igmp snooping vlan 1 immediate-leave"), g.index("no ip igmp snooping vlan 1"))
        self.assertEqual(desired["mrouter"], ["ip igmp snooping vlan 30 mrouter interface Po1",
                                              "ip igmp snooping vlan 30 mrouter interface Te2/0/10",
                                              "ip igmp snooping vlan 30 mrouter interface Te2/0/9"])
        self.assertNotIn("blocked", desired)   # blocked clients not known: drop entries left alone
        text = " | ".join(notes)
        for word in ("flood unknown multicast (vlan 30 false)", "report suppression off (vlan 30)",
                     "router ports is not translated", "flood known protocols"):
            self.assertIn(word, text)

    def test_no_querier_anywhere_turns_the_global_querier_off(self):
        desired, _ = lab(LAB.replace("igmp_querier_status=true", "igmp_querier_status=false"))
        g = desired["global"]
        self.assertIn("no ip igmp snooping querier", g)
        self.assertNotIn("ip igmp snooping querier", g)
        self.assertFalse([l for l in g if l.endswith(" querier") and "vlan" in l])   # no per-VLAN state needed
        for line in ("no ip igmp snooping vlan 30 querier address", "no ip igmp snooping vlan 30 querier max-response-time",
                     "no ip igmp snooping vlan 30 querier query-interval"):
            self.assertIn(line, g)

    def test_querier_without_an_address_is_on_and_noted(self):
        desired, notes = lab(LAB.replace("igmp_querier=192.0.2.30", "igmp_querier="))
        self.assertIn("ip igmp snooping vlan 30 querier", desired["global"])
        self.assertIn("no ip igmp snooping vlan 30 querier address", desired["global"])
        self.assertTrue(any("without an address" in n for n in notes))

    def test_query_interval_from_the_membership_interval(self):
        desired, _ = lab(LAB.replace("igmp_groupmembership=260", "igmp_groupmembership=100")
                         .replace("igmp_maxresponse=10", "igmp_maxresponse=20"))
        self.assertIn("ip igmp snooping vlan 30 querier max-response-time 20", desired["global"])
        self.assertIn("ip igmp snooping vlan 30 querier query-interval 40", desired["global"])
        desired, notes = lab(LAB.replace("igmp_groupmembership=260", "igmp_groupmembership=30"))
        self.assertIn("no ip igmp snooping vlan 30 querier query-interval", desired["global"])
        self.assertTrue(any("no query interval" in n for n in notes))

    def test_router_port_on_an_aggregation_member_is_its_channel(self):
        desired, _ = lab(LAB.replace("igmp_mroute_port.2=10", "igmp_mroute_port.2=12"))
        self.assertEqual(desired["mrouter"], ["ip igmp snooping vlan 30 mrouter interface Po1",
                                              "ip igmp snooping vlan 30 mrouter interface Te2/0/9"])

    def test_router_port_outside_the_map_is_noted(self):
        desired, notes = lab(LAB + "\nswitch.vlan.2.igmp_mroute_port.3=20\nswitch.vlan.2.igmp_mroute_lag.2=5")
        self.assertEqual(len(desired["mrouter"]), 3)
        self.assertTrue(any("port 20, aggregate 5" in n for n in notes))

    def test_udm_fixture(self):
        # Network 11.2 for a USW Pro 24: snooping on VLAN 1 only, no querier.
        desired, _ = udm()
        g = desired["global"]
        self.assertIn("ip igmp snooping vlan 1", g)
        self.assertIn("no ip igmp snooping vlan 1 immediate-leave", g)
        for vid in (20, 25, 30, 40, 50, 70, 80):
            self.assertIn(f"no ip igmp snooping vlan {vid}", g)
        self.assertIn("no ip igmp snooping querier", g)
        self.assertEqual(desired["mrouter"], [])


class CommandsTest(unittest.TestCase):
    def igmp(self, before, after):
        old, new = lab(before)[0], lab(after)[0]
        return [c for c in cisco.commands(new, old) if "igmp" in c]

    def test_snooping_off_removes_what_ios_keeps(self):
        # "no ip igmp snooping vlan N" alone leaves immediate-leave and the querier lines in the running config.
        cmds = self.igmp(LAB, LAB.replace("igmp_snooping=true", "igmp_snooping=false"))
        for line in ("no ip igmp snooping vlan 30 immediate-leave", "no ip igmp snooping vlan 30 querier address",
                     "no ip igmp snooping vlan 30 querier max-response-time", "no ip igmp snooping vlan 30",
                     "no ip igmp snooping querier", "no ip igmp snooping vlan 30 mrouter interface Te2/0/9"):
            self.assertIn(line, cmds)
        self.assertLess(cmds.index("no ip igmp snooping vlan 30 mrouter interface Po1"),
                        cmds.index("no ip igmp snooping vlan 30"))

    def test_and_back_on(self):
        cmds = self.igmp(LAB.replace("igmp_snooping=true", "igmp_snooping=false"), LAB)
        for line in ("ip igmp snooping querier", "ip igmp snooping vlan 30", "ip igmp snooping vlan 30 immediate-leave",
                     "ip igmp snooping vlan 30 querier address 192.0.2.30",
                     "ip igmp snooping vlan 30 mrouter interface Te2/0/10"):
            self.assertIn(line, cmds)
        self.assertGreater(cmds.index("ip igmp snooping vlan 30 mrouter interface Po1"), cmds.index("ip igmp snooping vlan 30"))

    def test_querier_address_change_is_one_line(self):
        self.assertEqual(self.igmp(LAB, LAB.replace("192.0.2.30", "192.0.2.31")),
                         ["ip igmp snooping vlan 30 querier address 192.0.2.31"])

    def test_router_port_removed(self):
        self.assertEqual(self.igmp(LAB, LAB.replace("switch.vlan.2.igmp_mroute_port.2=10\n", "")),
                         ["no ip igmp snooping vlan 30 mrouter interface Te2/0/10"])

    def test_vlan_gone_goes_back_to_ios_defaults(self):
        # IOS keeps a VLAN's IGMP lines after "no vlan N"; a VLAN the controller dropped gets them undone.
        gone = "\n".join(l for l in LAB.splitlines() if not l.startswith("switch.vlan.2."))
        cmds = self.igmp(LAB, gone)
        for line in ("no ip igmp snooping vlan 30 immediate-leave", "no ip igmp snooping vlan 30 querier address",
                     "no ip igmp snooping vlan 30 querier query-interval", "no ip igmp snooping querier"):
            self.assertIn(line, cmds)
        self.assertNotIn("ip igmp snooping vlan 30", cmds)   # snooping was on: the IOS default already

    def test_vlan_gone_against_the_live_config(self):
        # The live path: the record names VLAN 30's IGMP lines, the switch still shows them after `no vlan 30`.
        desired_old = lab()[0]
        gone = "\n".join(l for l in LAB.splitlines() if not l.startswith("switch.vlan.2."))
        desired = lab(gone)[0]
        top = ["ip igmp snooping vlan 30 querier address 192.0.2.30", "ip igmp snooping vlan 30 immediate-leave",
               "no ip igmp snooping vlan 1"]
        base = drift.live_base(desired, running(top), "1 default active\n", desired_old)
        cmds = cisco.commands(desired, base)
        self.assertIn("no ip igmp snooping vlan 30 immediate-leave", cmds)
        self.assertIn("no ip igmp snooping vlan 30 querier address", cmds)


class QuerierSequenceTest(unittest.TestCase):
    def test_turning_a_vlan_querier_back_on_toggles_the_global_querier(self):
        # IOS refuses "ip igmp snooping vlan N querier" on a VLAN with no forwarding port; the global querier off
        # and on clears every VLAN's "no ... querier", so the VLANs that do not query get theirs again.
        desired, _ = lab()
        sent = ["ip igmp snooping vlan 30 querier", "ip igmp snooping vlan 30 immediate-leave"]
        self.assertEqual(multicast.querier_sequence(sent, desired["global"]),
                         ["ip igmp snooping vlan 30 immediate-leave", "no ip igmp snooping querier",
                          "ip igmp snooping querier", "no ip igmp snooping vlan 1 querier"])
        self.assertEqual(multicast.querier_sequence(["no ip igmp snooping vlan 1 querier"], desired["global"]),
                         ["no ip igmp snooping vlan 1 querier"])

    def test_repair_of_a_vlan_whose_querier_was_turned_off_by_hand(self):
        desired, _ = lab()
        top = ["lldp run", "ip igmp snooping querier", "no ip igmp snooping vlan 1 querier", "no ip igmp snooping vlan 30 querier",
               "no ip igmp snooping vlan 1", "ip igmp snooping vlan 30 immediate-leave",
               "ip igmp snooping vlan 30 querier address 192.0.2.30", "ip igmp snooping vlan 30 querier max-response-time 10",
               "ip igmp snooping vlan 30 querier query-interval 125"]
        found = drift.diff({"global": desired["global"]}, running(top), VLANS)
        self.assertEqual(found["global"], ["missing: ip igmp snooping vlan 30 querier"])
        cmds = cisco.commands({"global": desired["global"]}, drift.repair_base({"global": desired["global"]}, found))
        self.assertEqual(cmds, ["no ip igmp snooping querier", "ip igmp snooping querier",
                                "no ip igmp snooping vlan 1 querier"])


class DriftTest(unittest.TestCase):
    def test_running_lab_config_is_clean(self):
        desired, _ = lab()
        top = ["ip igmp snooping querier", "no ip igmp snooping vlan 1 querier", "no ip igmp snooping vlan 1",
               "ip igmp snooping vlan 30 querier address 192.0.2.30     ",   # IOS pads the address
               "ip igmp snooping vlan 30 querier query-interval 125", "ip igmp snooping vlan 30 querier max-response-time 10",
               "ip igmp snooping vlan 30 immediate-leave", "ip igmp snooping vlan 30 mrouter interface Te2/0/9",
               "ip igmp snooping vlan 30 mrouter interface Te2/0/10", "ip igmp snooping vlan 30 mrouter interface Po1"]
        found = drift.diff(desired, running(top), VLANS)   # the interface blocks are not in this running config
        self.assertNotIn("mrouter", found)
        self.assertEqual([d for d in found.get("global", []) if "igmp" in d], [])

    def test_querier_inherited_by_a_vlan_that_should_not_query(self):
        # With the global querier on, VLAN 1 queries unless IOS shows "no ... vlan 1 querier".
        desired, _ = lab()
        found = drift.diff({"global": desired["global"]}, running(["ip igmp snooping querier", "no ip igmp snooping vlan 1"]),
                           VLANS)
        self.assertIn("missing: no ip igmp snooping vlan 1 querier", found["global"])

    def test_snooping_turned_back_on_by_hand_is_found(self):
        desired, _ = lab()
        found = drift.diff({"global": desired["global"]}, running(["ip igmp snooping querier"]), VLANS)
        self.assertIn("missing: no ip igmp snooping vlan 1", found["global"])

    def test_igmp_leftovers_on_the_switch(self):
        desired, _ = lab(LAB.replace("igmp_snooping=true", "igmp_snooping=false"))
        top = ["ip igmp snooping vlan 30 querier address 192.0.2.30      ", "no ip igmp snooping vlan 30",
               "ip igmp snooping vlan 30 immediate-leave", "no ip igmp snooping vlan 1"]
        found = drift.diff({"global": desired["global"]}, running(top), VLANS)
        self.assertIn("unwanted: ip igmp snooping vlan 30 immediate-leave", found["global"])
        self.assertIn("unwanted: ip igmp snooping vlan 30 querier address 192.0.2.30", found["global"])

    def test_router_port_on_a_channel_the_controller_dropped_is_removed(self):
        # IOS keeps "mrouter interface Po1" after "no interface Port-channel1": the record names the channel as the
        # agent's, so the line is removed first (seen on the 12XS before this was handled).
        old, _ = lab()
        new, _ = lab(LAB.replace("igmp_snooping=true", "igmp_snooping=false").replace("opmode=aggregate", "opmode=switch"))
        top = ["ip igmp snooping vlan 30 mrouter interface Po1", "interface Port-channel1"]
        base = drift.live_base(new, running(top), VLANS, old)
        cmds = cisco.commands(new, base)
        self.assertIn("no ip igmp snooping vlan 30 mrouter interface Po1", cmds)
        self.assertLess(cmds.index("no ip igmp snooping vlan 30 mrouter interface Po1"), cmds.index("no interface Port-channel1"))

    def test_router_ports_are_a_set(self):
        desired, _ = lab()
        top = ["ip igmp snooping vlan 30 mrouter interface Te2/0/9", "ip igmp snooping vlan 30 mrouter interface Te2/0/3",
               "ip igmp snooping vlan 30 mrouter interface Gi0/0",   # not a mapped port: not the agent's
               "ip igmp snooping vlan 1 mrouter interface Po9"]      # not one of the agent's channels
        found = drift.diff(desired, running(top), VLANS)
        self.assertEqual(sorted(found["mrouter"]), ["missing: ip igmp snooping vlan 30 mrouter interface Po1",
                                                    "missing: ip igmp snooping vlan 30 mrouter interface Te2/0/10",
                                                    "unwanted: ip igmp snooping vlan 30 mrouter interface Te2/0/3"])
        # The repair removes the hand-made one and adds the missing ones, nothing else.
        sections = drift.parse_running(running(top))[1]
        cmds = cisco.commands(desired, drift.repair_base(desired, {"mrouter": found["mrouter"]}, sections))
        self.assertEqual(cmds, ["no ip igmp snooping vlan 30 mrouter interface Te2/0/3",
                                "ip igmp snooping vlan 30 mrouter interface Po1",
                                "ip igmp snooping vlan 30 mrouter interface Te2/0/10"])


MAC1, MAC2 = "02:00:00:00:b1:01", "02:00:00:00:b1:02"


class BlockedTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(blocklist.parse(f"{MAC2}\n{MAC1}"), ([MAC1, MAC2], []))
        self.assertEqual(blocklist.parse(""), ([], []))
        self.assertEqual(blocklist.parse("0200.0000.B101, 02-00-00-00-b1-02"), ([MAC1, MAC2], []))
        self.assertEqual(blocklist.parse("01:00:5e:00:00:01 ff:ff:ff:ff:ff:ff 00:00:00:00:00:00 junk")[0], [])

    def test_drop_in_every_vlan_of_the_config(self):
        desired, _ = lab(blocked=[MAC1])
        self.assertEqual(desired["blocked"], ["mac address-table static 0200.0000.b101 vlan 1 drop",
                                              "mac address-table static 0200.0000.b101 vlan 30 drop"])
        desired, _ = lab(blocked=[])
        self.assertEqual(desired["blocked"], [])

    def test_the_switch_itself_is_never_dropped(self):
        desired, notes = lab(blocked=[MAC1, MAC2], own=frozenset({"0200.0000.b102"}))
        self.assertFalse([l for l in desired["blocked"] if "b102" in l])
        self.assertTrue(any(MAC2 in n for n in notes))

    def test_unblock_removes_the_entries_and_hand_made_ones_in_managed_vlans(self):
        desired, _ = lab(blocked=[MAC2])
        top = ["mac address-table static 0200.0000.b101 vlan 1 drop", "mac address-table static 0200.0000.b101 vlan 30 drop",
               "mac address-table static 0200.0000.0042 vlan 999 drop",          # a VLAN outside the config
               "mac address-table static 0200.0000.0043 vlan 1 interface Te2/0/3"]   # not a drop entry
        found = drift.diff({"blocked": desired["blocked"], "global": desired["global"]}, running(top), VLANS)
        self.assertEqual(sorted(found["blocked"]), [
            "missing: mac address-table static 0200.0000.b102 vlan 1 drop",
            "missing: mac address-table static 0200.0000.b102 vlan 30 drop",
            "unwanted: mac address-table static 0200.0000.b101 vlan 1 drop",
            "unwanted: mac address-table static 0200.0000.b101 vlan 30 drop"])
        base = drift.repair_base(desired, {"blocked": found["blocked"]}, drift.parse_running(running(top))[1])
        cmds = cisco.commands(desired, base)
        self.assertEqual(cmds, ["no mac address-table static 0200.0000.b101 vlan 1 drop",
                                "no mac address-table static 0200.0000.b101 vlan 30 drop",
                                "mac address-table static 0200.0000.b102 vlan 1 drop",
                                "mac address-table static 0200.0000.b102 vlan 30 drop"])

    def test_drops_go_before_the_vlan_does_and_come_after_it_is_made(self):
        old, _ = lab(blocked=[MAC1])
        new, _ = lab("\n".join(l for l in LAB.splitlines() if not l.startswith("switch.vlan.2.")), blocked=[MAC1])
        cmds = cisco.commands(new, old)
        self.assertLess(cmds.index("no mac address-table static 0200.0000.b101 vlan 30 drop"), cmds.index("no vlan 30"))
        cmds = cisco.commands(old, new)
        self.assertGreater(cmds.index("mac address-table static 0200.0000.b101 vlan 30 drop"), cmds.index("vlan 30"))

    def test_drop_entries_never_hold_the_first_push(self):
        import cisco_seed
        for kind in ("missing", "unwanted"):
            d = drift.Diff("x", kind, line="mac address-table static 0200.0000.b101 vlan 1 drop")
            self.assertTrue(cisco_seed.harmless(d, {1}))
        self.assertFalse(cisco_seed.harmless(drift.Diff("x", "unwanted", line="ip igmp snooping vlan 1 mrouter "
                                                        "interface Te2/0/9"), {1}))

    def test_the_list_survives_a_restart_and_follows_the_commands(self):
        with tempfile.TemporaryDirectory() as d:
            b = blocklist.Blocklist(d)
            self.assertFalse(b.known)
            self.assertTrue(b.replace(MAC1))
            self.assertFalse(b.replace(MAC1))
            self.assertTrue(b.block(MAC2))
            self.assertTrue(b.block(MAC1, on=False))
            self.assertFalse(b.block("01:00:5e:00:00:01"))
            again = blocklist.Blocklist(d)
            self.assertEqual((again.known, again.macs), (True, [MAC2]))
            self.assertEqual(oct(os.stat(b.path).st_mode & 0o777), "0o600")


class BackendTest(unittest.TestCase):
    ENV = {"CISCO_HOST": "192.0.2.1", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/0/1-12",
           "CISCO_APPLY": "1", "FIRST_PUSH": "apply"}

    def backend(self, d):
        with mock.patch.dict(os.environ, self.ENV):
            b = cisco.CiscoBackend(d)
        b._own = frozenset({"0011.2233.4455"})
        b._cfg = LAB
        pushed = []
        b._reconcile = lambda desired, *a, **k: pushed.append(desired) or True
        return b, pushed

    def test_setparam_list_and_commands_push_at_once(self):
        with tempfile.TemporaryDirectory() as d:
            b, pushed = self.backend(d)
            b.blocked_sta(MAC1)
            self.assertEqual(pushed[-1]["blocked"][0], "mac address-table static 0200.0000.b101 vlan 1 drop")
            b.blocked_sta(MAC1)                          # unchanged: nothing pushed
            self.assertEqual(len(pushed), 1)
            b.command({"cmd": "unblock-sta", "mac": MAC1})
            self.assertEqual(pushed[-1]["blocked"], [])
            b.command({"cmd": "block-sta", "mac": MAC2})
            self.assertIn("mac address-table static 0200.0000.b102 vlan 30 drop", pushed[-1]["blocked"])
            b.blocked_sta(MAC2, apply=False)             # a config comes with it: that push takes the list
            self.assertEqual(len(pushed), 3)

    def test_agent_hands_the_list_over_before_the_config(self):
        calls = []

        class Backend:
            offers = frozenset()

            def keep(self, text):
                return text

            def blocked_sta(self, text, apply=True):
                calls.append(("blocked", text, apply))

            def apply(self, text):
                calls.append(("apply",))
                return True

        with tempfile.TemporaryDirectory() as d, mock.patch.object(dragoman, "STATE_DIR", d), \
                mock.patch.object(dragoman, "STATE_FILE", os.path.join(d, "state.json")):
            os.makedirs(os.path.join(d, "cfg"))
            state = {"authkey": "0" * 32, "cfgversion": "a", "adopted": True, "inform_url": "http://192.0.2.1/inform"}
            dragoman.handle({"_type": "setparam", "cfgversion": "b", "blocked_sta": MAC1,
                               "system_cfg": "switch.vlan.1.id=1"}, state, Backend())
            self.assertEqual(calls, [("blocked", MAC1, False), ("apply",)])
            calls.clear()
            dragoman.handle({"_type": "setparam", "cfgversion": "b", "blocked_sta": ""}, state, Backend())
            self.assertEqual(calls, [("blocked", "", True)])
            with open(os.path.join(d, "messages.jsonl")) as fh:
                self.assertEqual(json.loads(fh.readline())["reply"]["blocked_sta"], MAC1)


if __name__ == "__main__":
    unittest.main()

"""The Dell N-Series backend (agent/dellos6.py) on a simulated N2048P (tests/dellos6_sim.py): what the switch ends up with counts."""
import copy
import os
import re
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import cliwrite
import dellos6
import dellos6_plan as plan
from tests.dellos6_sim import Dell
from tests.test_portcfg import cfg

NETS = [(1, "untagged"), (10, "exclude"), (20, "exclude")]
SAME = {1: {"@1": "exclude", "@2": "untagged", "name": "Cam (front)"}, 17: {"@2": "tagged", "@3": "tagged", "name": "Uplink"}}


STORM = {"stormctrl.status": "enabled", "stormctrl.type": "level", "stormctrl.bcast": "5"}      # as fresh() has it


def config(ports=None, nets=NETS, snooping=True):
    """UniFi's config for the switch as it is: IGMP snooping is on in every VLAN by default there."""
    return cfg({i: {**STORM, **SAME.get(i, {}), **(ports or {}).get(i, {})} for i in range(1, 51)}, nets) + "".join(
        f"\nswitch.vlan.{n}.igmp_snooping=true" for n in range(1, len(nets) + 1) if snooping)


class Dell6(unittest.TestCase):
    def setUp(self):
        self.sw = Dell()
        self.addCleanup(self.sw.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        for patch in (mock.patch.object(cliwrite, "READ_BACK", (0, 0)), mock.patch.object(cliwrite.clishell, "SSH_TIMEOUT", 5),
                      mock.patch.object(dellos6, "CYCLE", 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def backend(self, **env):
        env = {"DELLOS6_HOST": "127.0.0.1", "DELLOS6_PORT": str(self.sw.port), "DELLOS6_USER": "agent", "DELLOS6_PW": "secret",
               "DELLOS6_UPLINK": "17", "DELLOS6_APPLY": "1", "DELLOS6_PROTECT": "50", **env}
        with mock.patch.dict(os.environ, env):
            return dellos6.DellOs6Backend(self.dir)

    def ready(self, **env):
        b = self.backend(**env)
        self.assertTrue(b.apply(config()))
        self.assertFalse(b.first.held)
        self.assertEqual(self.sw.typed, [])
        return b

    def refused(self, b, text, why):
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIsNot(b.apply(text), True)
        self.assertIn(why, "\n".join(logs.output))
        self.assertEqual(self.sw.typed, [])

    def port(self, name):
        return self.sw.run["ports"][name]

    def test_shows_the_ports(self):
        b = self.backend(DELLOS6_POE="1")
        b.tick()
        rows = b.table()
        self.assertEqual(len(rows), 50)
        self.assertEqual([r["port_idx"] for r in rows if r["up"]], [1, 17, 50])
        self.assertEqual((rows[0]["name"], b.poe_budget(), b.poe_status()[17]["poe_mode"]), ("Cam (front)", 850, "off"))
        self.assertEqual(self.sw.typed, [])

    def test_shows_clients_counters_and_neighbours(self):
        b = self.backend()
        b.tick()
        one, up = b.table()[0], b.table()[16]
        self.assertEqual([(m["mac"], m["vlan"]) for m in one["mac_table"]], [("02:00:00:00:0a:02", 10)])
        self.assertEqual((one["rx_packets"], one["tx_packets"], one["rx_multicast"], one["tx_broadcast"]), (1000, 500, 60, 30))
        self.assertEqual((one["stp_state"], up["stp_role"], up["stp_pathcost"]), ("forwarding", "root", 20000))
        self.assertEqual((b.system()["uptime"], b.lldp()[0]["local_port_idx"]), (90061, 17))

    def test_a_folded_list_of_vlans_is_read_whole(self):
        for fold in ("\n", "\n   "):
            self.sw.fold = fold
            self.assertEqual(self.backend().read_config().ports[17].tagged, {10, 20})
        self.port("Gi1/0/17")["allowed"] = "1,10,"
        with self.assertRaisesRegex(Exception, "has no end"):
            self.backend().read_config()

    def test_members_of_a_group_in_a_range(self):
        self.assertEqual(dellos6.lags("Po1      Active: Te1/0/1-2, Gi1/0/5  Static\n         Gi1/0/7\nPo2      No Configured Ports\n"),
                         {"Po1": ["Te1/0/1", "Te1/0/2", "Gi1/0/5", "Gi1/0/7"]})

    def test_what_a_change_is_worked_out_from_has_to_be_read(self):
        for command in dellos6.CONFIG:
            with self.subTest(command):
                self.sw.strike = {command: "refuse"}
                with self.assertRaises(Exception):
                    self.backend().read_config()

    def test_unifis_defaults_are_held(self):
        self.refused(self.backend(), cfg({}, NETS), "HOLDING")

    def test_a_dry_run_sends_nothing(self):
        b = self.backend(DELLOS6_APPLY="0")
        with self.assertLogs("dragoman", "INFO") as logs:
            b.apply(config({5: {"@1": "exclude", "@3": "untagged"}}))
        self.assertIn("would send switchport access vlan 20", "\n".join(logs.output))
        self.assertEqual(self.sw.typed, [])

    def test_access_vlan_name_and_off(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(config({5: {"@1": "exclude", "@3": "untagged", "name": "Desk"}, 6: {"status": "disabled"}})))
        self.assertEqual((self.port("Gi1/0/5")["access"], self.port("Gi1/0/5")["name"], self.port("Gi1/0/6")["on"]), (20, "Desk", False))
        self.assertEqual(self.sw.saves, 1)
        self.assertEqual(self.sw.flash, self.sw.run)
        for p in set(was["ports"]) - {"Gi1/0/5", "Gi1/0/6"}:
            self.assertEqual(self.port(p), was["ports"][p])
        self.assertTrue(b.apply(config({5: {"name": "Desk"}})))
        self.assertEqual((self.port("Gi1/0/5")["access"], self.port("Gi1/0/6")["on"]), (1, True))

    def test_access_becomes_a_trunk_with_only_its_vlans(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"@2": "tagged"}})))
        self.assertEqual((self.port("Gi1/0/5")["mode"], self.port("Gi1/0/5")["allowed"]), ("trunk", "1,10"))
        self.assertLess(self.sw.typed.index("switchport trunk allowed vlan 1,10"), self.sw.typed.index("switchport mode trunk"))

    def test_a_new_vlan(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"@1": "exclude", "@4": "untagged"}}, [*NETS, (30, "exclude")])))
        self.assertIn(30, self.sw.run["vlans"])
        self.assertEqual(self.port("Gi1/0/5")["access"], 30)

    def test_the_uplink_and_protected_ports_are_left(self):
        for change, why in (({17: {"@3": "exclude"}}, "would lose the tagged VLANs [20]"), ({17: {"status": "disabled"}}, "would be disabled"),
                            ({17: {"@1": "exclude", "@2": "untagged"}}, "untagged VLAN would change"), ({50: {"name": "x"}}, "DELLOS6_PROTECT")):
            with self.subTest(why):
                self.refused(self.ready(), config(change), why)

    def test_a_port_in_a_group_or_general_mode_is_left(self):
        b = self.ready()
        self.sw.lag = {1: "Active: Gi1/0/5"}        # by hand, so without LACP
        self.port("Gi1/0/6")["mode"] = "general"
        self.assertEqual((b.read_config().ports[5].odd, b.read_config().ports[6].odd), ("in Po1 without LACP", "in general mode"))
        self.refused(b, config({5: {"status": "disabled"}}), "in Po1 without LACP, which the agent does not change")

    def test_a_protected_port_with_an_odd_name_gets_no_command(self):
        b = self.ready()
        self.port("Te1/0/2")["name"] = "Host;  box"
        b.apply(config({5: {"@1": "exclude", "@3": "untagged"}, 50: {"name": b.read_config().ports[50].name}}))
        self.assertEqual(self.port("Gi1/0/5")["access"], 20)
        self.assertNotIn("interface Te1/0/2", self.sw.typed)

    def without(self, text, *ports):
        """UniFi's config from a model that does not have these ports."""
        return "\n".join(x for x in text.split("\n") if not re.match(rf"switch\.(?:vlan\.\d+\.)?port\.(?:{'|'.join(map(str, ports))})\.", x))

    def test_a_port_unifi_has_no_settings_for_is_left(self):
        lag, b = {"opmode": "aggregate", "lag": "1"}, self.ready(DELLOS6_STP="1")
        self.assertTrue(b.apply(self.trees({47: lag, 48: lag})))
        self.port("Gi1/0/46")["lines"] += ["switchport voice vlan 10", "no lldp med", "spanning-tree portfast"]
        self.sw.run["whole"].append("switchport voice vlan")
        silent = (46, 47, 48)
        was = copy.deepcopy([self.sw.run["ports"][p] for p in ("Gi1/0/46", "Gi1/0/47", "Gi1/0/48", "Po1")])
        with tempfile.TemporaryDirectory() as self.dir:
            b = self.backend(DELLOS6_STP="1")
            self.assertTrue(b.apply(self.without(self.trees(), *silent)))
            self.assertFalse(b.first.held)
            b.block_client(self.A, True)
            two = {**lag, "@1": "exclude", "@3": "untagged"}
            self.assertTrue(b.apply(self.without(self.trees({3: two, 4: two, 6: {"stp.edge": "enabled", "stp.bpdu_guard": "enabled"}}), *silent)))
        self.assertEqual([self.sw.run["ports"][p] for p in ("Gi1/0/46", "Gi1/0/47", "Gi1/0/48", "Po1")], was)
        self.assertEqual([sorted(p for p in self.sw.run["ports"] if any(x.startswith(f"channel-group {g} ") for x in self.lines(p))) for g in (1, 2)], [["Gi1/0/47", "Gi1/0/48"], ["Gi1/0/3", "Gi1/0/4"]])
        self.assertIn("UNIFI-BLOCKED", " ".join(self.lines("Gi1/0/6")))

    def test_bpdu_guard_stays_off_for_an_edge_port_unifi_has_no_settings_for(self):
        off, b = {1: {"stp.bpdu_guard": "disabled"}}, self.ready(DELLOS6_STP="1")
        self.assertTrue(b.apply(self.trees(off)))
        self.port("Gi1/0/46")["lines"].append("spanning-tree portfast")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(self.without(self.trees({6: {"stp.edge": "enabled", "stp.bpdu_guard": "enabled"}, **off}), 46)))
        self.assertIn("it could shut ports [46]", "\n".join(logs.output))
        self.assertIn("spanning-tree portfast", self.lines("Gi1/0/6"))

    def test_a_new_vlan_that_a_trunk_lists_already(self):
        b = self.ready()
        self.port("Gi1/0/5").update(mode="trunk", allowed="1,10,30")
        self.refused(b, config({5: {"@2": "tagged"}, 6: {"@1": "exclude", "@4": "untagged"}}, [*NETS, (30, "exclude")]), "already lists the new VLANs [30]")
        self.assertTrue(b.apply(config({5: {"@2": "tagged", "@3": "tagged"}, 6: {"@1": "exclude", "@4": "untagged"}}, [*NETS, (30, "exclude")])))
        self.assertEqual((self.port("Gi1/0/5")["allowed"], self.port("Gi1/0/6")["access"]), ("1,10,20", 30))

    def test_a_new_vlan_and_a_trunk_that_carries_all(self):
        self.port("Gi1/0/17")["allowed"] = "all"
        self.refused(self.ready(), config({5: {"@1": "exclude", "@4": "untagged"}}, [*NETS, (30, "exclude")]), "carries every VLAN")

    def test_a_refused_command_is_taken_back(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.sw.strike["shutdown"] = "refuse"
        self.assertIs(b.apply(config({5: {"@1": "exclude", "@3": "untagged"}, 6: {"status": "disabled"}})), False)
        self.assertEqual((self.sw.run, self.sw.saves), (was, 0))

    def test_a_new_name_is_taken_back_too(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.sw.strike["switchport access vlan 20"] = "ignore"
        self.assertIs(b.apply(config({5: {"@1": "exclude", "@3": "untagged", "name": "Desk"}})), False)
        self.assertEqual((self.sw.run, self.sw.saves), (was, 0))

    def test_a_name_that_cannot_be_typed_back_stays(self):
        for name in ("Rack | 2", "Desk!", 'The "lab"', "Printer?", "a\\b"):
            with self.subTest(name):
                self.port("Gi1/0/5")["name"] = name
                b, was = self.ready(), copy.deepcopy(self.sw.run)
                self.sw.strike["switchport access vlan 20"] = "ignore"
                change = config({5: {"@1": "exclude", "@3": "untagged", "name": "Desk 5"}})
                with self.assertLogs("dragoman", "INFO") as logs:
                    self.assertIs(b.apply(change), False)
                self.assertIn("port 5: its description is NOT changed", "\n".join(logs.output))
                self.assertEqual(self.sw.run, was)
                self.sw.strike.clear()
                self.assertTrue(self.backend().apply(config({5: {"name": "Desk 5"}, 6: {"status": "disabled"}})))
                self.assertEqual((self.port("Gi1/0/5")["name"], self.port("Gi1/0/6")["on"]), (name, False))
                self.port("Gi1/0/6")["on"] = True
                self.sw.typed.clear()
                with self.assertLogs("dragoman", "INFO") as logs:
                    self.backend().apply(config({5: {"name": name}}))
                self.assertNotIn("description is NOT changed", "\n".join(logs.output))
                self.assertEqual(self.port("Gi1/0/5")["name"], name)

    def test_a_save_that_fails_is_not_called_saved(self):
        b = self.ready()
        self.sw.full = True
        with self.assertLogs("dragoman", "INFO") as logs:
            b.apply(config({5: {"name": "Desk"}}))
        self.assertIn("did not save", "\n".join(logs.output))
        self.assertEqual(self.sw.saves, 0)

    def test_saving_that_wants_enter_too(self):
        b = self.ready()
        self.sw.enter = True
        with mock.patch.object(dellos6, "KEY_WAIT", 0.3):
            self.assertTrue(b.apply(config({5: {"name": "Desk"}})))
        self.assertEqual(self.sw.saves, 1)

    def test_an_ignored_command_is_taken_back(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.sw.strike["switchport access vlan 20"] = "ignore"
        self.assertIs(b.apply(config({5: {"@1": "exclude", "@3": "untagged", "status": "disabled"}})), False)
        self.assertEqual((self.sw.run, self.sw.saves), (was, 0))

    def test_a_lockout_is_never_saved(self):
        b, was = self.ready(), copy.deepcopy(self.sw.flash)
        self.sw.strike["switchport access vlan 20"] = "drop"
        self.assertIsNone(b.apply(config({5: {"@1": "exclude", "@3": "untagged"}})))
        self.assertEqual((self.sw.flash, self.sw.saves), (was, 0))
        self.sw.restart()       # turned off and on; the agent restarts too, and does not lock itself out again
        self.sw.strike.clear()
        self.sw.typed.clear()
        b = self.backend()
        self.assertFalse(b.unsettled())
        self.assertEqual((self.sw.run, self.sw.typed), (was, []))

    def test_a_power_cycle_that_was_cut_off_gives_the_power_back(self):
        b = self.backend(DELLOS6_POE="1")
        self.port("Gi1/0/1")["poe"] = "never"
        b._write_note(power="Gi1/0/1")
        b = self.backend(DELLOS6_POE="1")
        self.assertFalse(b.unsettled())
        self.assertEqual(self.port("Gi1/0/1")["poe"], "auto")

    def test_poe(self):
        b = self.backend(DELLOS6_POE="1")
        same = {1: {"poe": "auto"}, 17: {"poe": "off"}}
        self.assertTrue(b.apply(config(same)))
        self.assertTrue(b.apply(config({**same, 5: {"poe": "off"}})))
        self.assertEqual(self.port("Gi1/0/5")["poe"], "never")
        self.sw.typed.clear()
        b.power_cycle(1)
        self.assertEqual([c for c in self.sw.typed if c.startswith("power")], ["power inline never", "power inline auto"])
        self.sw.typed.clear()
        b.power_cycle(17)
        b.power_cycle(50)
        self.assertEqual(self.sw.typed, [])

    def lines(self, name):
        return sorted(self.port(name)["lines"])

    def there_and_back(self, change, check, **env):
        """`change` is made, saved and read back; UniFi's old settings bring the switch back to what it was."""
        b, was = self.ready(**env), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(config(change)))
        check(b)
        self.assertEqual(self.sw.flash, self.sw.run)
        self.assertTrue(b.apply(config()))
        for run in (was, self.sw.run):
            for s in run["ports"].values():
                s["lines"].sort()
        self.assertEqual(self.sw.run, was)
        return b

    def test_unifis_defaults_do_not_take_the_storm_control_away(self):
        self.refused(self.backend(), cfg(SAME, NETS), "HOLDING")

    def test_speed(self):
        self.there_and_back({5: {"autoneg": "disabled", "speed": "100"}, 6: {"autoneg": "disabled", "speed": "1000"}}, lambda b: (
            self.assertIn("speed auto 100", self.lines("Gi1/0/5")), self.assertIn("speed auto 1000", self.lines("Gi1/0/6"))))

    def test_a_speed_the_port_does_not_have(self):
        b = self.ready()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config({5: {"autoneg": "disabled", "speed": "10000"}, 6: {"autoneg": "disabled", "speed": "100", "duplex": "disabled"}})))
        self.assertIn("port 5: speed 10000 Mbit/s full duplex is not one", "\n".join(logs.output))
        self.assertIn("port 6: speed 100 Mbit/s half duplex is not one", "\n".join(logs.output))
        self.assertEqual(self.sw.typed, [])

    def test_the_uplink_keeps_its_speed_and_limits(self):
        b = self.ready()
        b.apply(config({17: {"autoneg": "disabled", "speed": "10", "egress_rate_limit_kbps": "100", "stormctrl.bcast": "0"}}))
        self.assertEqual(self.sw.typed, [])

    def test_isolation(self):
        self.there_and_back({5: {"isolation": "enabled"}, 6: {"isolation": "enabled"}},
                            lambda b: self.assertIn("switchport protected 0", self.lines("Gi1/0/5")))

    def test_a_group_of_its_own_is_put_back(self):
        self.port("Gi1/0/5")["lines"].append("switchport protected 2")
        b = self.backend()
        self.assertTrue(b.apply(config({5: {"isolation": "enabled"}})))
        self.sw.strike["shutdown"] = "ignore"
        self.assertIs(b.apply(config({5: {"status": "disabled"}})), False)
        self.assertIn("switchport protected 2", self.lines("Gi1/0/5"))

    def test_storm_control(self):
        self.there_and_back({5: {"stormctrl.bcast": "10", "stormctrl.mcast": "20"}, 6: {"stormctrl.type": "rate", "stormctrl.bcast": "300"},
                             7: {"stormctrl.status": "disabled"}}, lambda b: (
            self.assertEqual(b.read_config().ports[5].storm, {"broadcast level 10", "multicast level 20"}),
            self.assertEqual(b.read_config().ports[6].storm, {"broadcast rate 300"}), self.assertEqual(self.lines("Gi1/0/7"), [])))

    def test_egress_limit(self):
        self.there_and_back({5: {"egress_rate_limit_kbps": "50000"}, 6: {"egress_rate_limit_kbps": "10"}}, lambda b: (
            self.assertIn("traffic-shape 50000 kbps", self.lines("Gi1/0/5")), self.assertIn("traffic-shape 64 kbps", self.lines("Gi1/0/6"))))

    def test_link_aggregation(self):
        lag = {"opmode": "aggregate", "lag": "3", "@1": "exclude", "@3": "untagged"}
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(config({5: lag, 6: lag})))
        self.assertIn("channel-group 1 mode active", self.lines("Gi1/0/5"))
        self.assertEqual((self.port("Po1")["access"], self.port("Gi1/0/5")["access"]), (20, 20))
        self.assertLess(self.sw.typed.index("interface port-channel 1"), self.sw.typed.index("channel-group 1 mode active"))
        self.assertTrue(b.apply(config({5: {**lag, "@1": "untagged", "@3": "exclude"}, 6: {**lag, "@1": "untagged", "@3": "exclude"}})))
        self.assertEqual(self.port("Po1")["access"], 1)
        self.assertTrue(b.apply(config({6: {"@1": "exclude", "@2": "untagged"}})))
        self.assertEqual((self.lines("Gi1/0/5"), self.port("Gi1/0/6")["access"]), (was["ports"]["Gi1/0/5"]["lines"], 10))

    def test_a_group_that_is_refused_is_taken_back(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.sw.strike["channel-group 1 mode active"] = "refuse"
        lag = {"opmode": "aggregate", "lag": "1", "@1": "exclude", "@3": "untagged"}
        self.assertIs(b.apply(config({5: lag, 6: lag})), False)
        self.assertEqual((self.sw.run, self.sw.saves), (was, 0))

    def test_groups_that_cannot_be_made(self):
        lag = {"opmode": "aggregate", "lag": "1"}
        self.refused(self.ready(), config({16: lag, 17: {**lag, "@2": "exclude", "@3": "exclude"}}), "is the uplink and its link aggregation would change")
        self.refused(self.ready(), config({5: lag, 49: lag}), "ports of one kind")

    def test_mirror(self):
        self.there_and_back({5: {"opmode": "mirror", "mirror_port": "1"}}, lambda b: (
            self.assertEqual(sorted(self.sw.run["mirror"]), ["1 destination interface Gi1/0/5", "1 mode", "1 source interface Gi1/0/1"]),
            self.assertEqual(b.read_config().ports[5].mirror, 1)))

    def test_a_mirror_that_stops_halfway_is_taken_back(self):
        b = self.ready()
        self.sw.strike["monitor session 1 source interface Gi1/0/1"] = "refuse"
        self.assertIs(b.apply(config({5: {"opmode": "mirror", "mirror_port": "1"}})), False)
        self.assertEqual((self.sw.run["mirror"], self.sw.saves), ([], 0))

    def test_a_mirror_that_is_taken_off_halfway_is_no_success(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"opmode": "mirror", "mirror_port": "1"}})))
        was, saves = sorted(self.sw.run["mirror"]), self.sw.saves
        self.sw.strike["no monitor session 1 source interface Gi1/0/1"] = "refuse"
        self.assertIsNot(b.apply(config()), True)
        self.assertEqual((sorted(self.sw.run["mirror"]), self.sw.saves), (was, saves))

    def test_mirrors_that_cannot_be_made(self):
        self.refused(self.ready(), config({17: {"opmode": "mirror", "mirror_port": "1"}}), "cannot be the end of a mirror")
        self.refused(self.ready(), config({5: {"opmode": "mirror", "mirror_port": "1"}, 6: {"opmode": "mirror", "mirror_port": "1"}}), "sets one mirror")
        self.sw.run["mirror"] = ["1 source vlan 10", "1 mode"]
        self.refused(self.ready(), config({5: {"opmode": "mirror", "mirror_port": "1"}}), "set by hand")

    def test_clear_counters(self):
        b = self.ready()
        b.clear_counters(5)
        b.clear_counters(None)
        self.assertEqual(self.sw.typed, ["clear counters Gi1/0/5", "clear counters"])
        self.sw.typed.clear()
        self.backend(DELLOS6_APPLY="0").clear_counters(5)
        self.assertEqual(self.sw.typed, [])

    # --- protection ------------------------------------------------------------------------------------------------------
    A, B = "02:00:00:00:0a:01", "02:00:00:00:0a:02"
    WEB = {"name": "No web", "action": "deny", "type": "tcp", "src.ip": "any", "dst.ip": "192.0.2.0/24", "src.port_range": "1-65535", "dst.port": "80"}

    def rules(self, *rules):
        return "".join(f"\nswitch.acl.ip.{n}.{k}={v}" for n, r in enumerate(rules, 1) for k, v in r.items())

    def end(self, was, b, text=None):
        """UniFi's old settings bring back what was there, and no port was ever closed on the way."""
        self.assertTrue(b.apply(text or config()))
        self.assertEqual(({**self.sw.run, "ports": {p: {**s, "lines": sorted(s["lines"])} for p, s in self.sw.run["ports"].items()}}, self.sw.shut_out),
                         ({**was, "ports": {p: {**s, "lines": sorted(s["lines"])} for p, s in was["ports"].items()}}, []))
        self.assertEqual(self.sw.flash, self.sw.run)

    def test_loop_protection(self):
        def check(b):
            self.assertIn("keepalive", self.lines("Gi1/0/5"))
            self.assertEqual(self.sw.run["whole"], ["keepalive"])
        self.there_and_back({5: {"keepalive": "enabled"}, 6: {"keepalive": "enabled"}}, check)
        self.sw.typed.clear()
        self.backend().apply(config({17: {"keepalive": "enabled"}}))
        self.assertEqual(self.sw.typed, [])

    def test_loop_protection_set_by_hand_stays(self):
        self.sw.run["whole"] = ["keepalive"]
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"keepalive": "enabled"}})))
        self.assertEqual(self.sw.run["whole"], ["keepalive"])

    def test_port_security(self):
        only = {"port-security": "enabled", "port-security.mac.1": self.A}
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(config({5: {**only, "@2": "tagged"}})))
        self.assertEqual([x for x in self.lines("Gi1/0/5") if "security" in x], [
            "switchport port-security", "switchport port-security dynamic 0", "switchport port-security mac-address 0200.0000.0a01 vlan 1",
            "switchport port-security mac-address 0200.0000.0a01 vlan 10"])
        self.assertEqual(self.sw.typed[-3:-1], ["switchport port-security", "exit"])      # for the whole switch: last of all
        self.assertTrue(b.apply(config({5: {**only, "port-security.mac.2": self.B}})))
        self.assertIn("switchport port-security mac-address 0200.0000.0a02 vlan 1", self.lines("Gi1/0/5"))
        self.assertTrue(b.apply(config()))
        self.assertEqual((self.sw.run["whole"], [x for x in self.lines("Gi1/0/5") if "security" in x]), ([], []))
        self.assertEqual(self.lines("Gi1/0/5"), was["ports"]["Gi1/0/5"]["lines"])

    def test_port_security_that_would_close_the_wrong_port(self):
        only = {"port-security": "enabled", "port-security.mac.1": self.A}
        self.refused(self.ready(), config({17: only}), "port 17 is the uplink and is not closed")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(self.ready().apply(config({5: {"port-security": "enabled"}})))
        self.assertIn("with no address: NOT set", "\n".join(logs.output))
        self.assertEqual(self.sw.typed, [])

    def test_dhcp_snooping(self):
        b = self.ready()
        self.assertTrue(b.apply(config() + "\nswitch.dhcp_snoop.status=enabled"))
        self.assertEqual(self.sw.run["whole"], ["ip dhcp snooping vlan 1,10,20", "ip dhcp snooping"])
        self.assertLess(self.sw.typed.index("ip dhcp snooping trust"), self.sw.typed.index("ip dhcp snooping"))
        self.assertEqual([p for p in self.sw.run["ports"] if "ip dhcp snooping trust" in self.lines(p)], ["Gi1/0/17"])
        self.assertTrue(b.apply(config()))
        self.assertEqual(self.sw.run["whole"], [])

    def test_blocked_clients(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        b.block_client(self.A, True)
        self.assertEqual(self.sw.run["lists"], {"UNIFI-BLOCKED": ["deny 0200.0000.0a01 0000.0000.0000 any"], "UNIFI-REST": ["permit any any"]})
        on = [p for p in self.sw.run["ports"] if any("access-group" in x for x in self.lines(p))]
        self.assertEqual(on, [f"Gi1/0/{n}" for n in range(1, 49) if n != 17] + ["Te1/0/1"])        # not the uplink, nor DELLOS6_PROTECT
        b.blocked_sta(f"{self.A}\n{self.B}")
        self.assertEqual(len(self.sw.run["lists"]["UNIFI-BLOCKED"]), 2)
        b.blocked_sta("")
        self.assertEqual(self.sw.run["lists"], {})
        self.end(was, b)

    def test_acl_rules(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(config() + self.rules(self.WEB, {**self.WEB, "action": "permit", "dst.port": "443", "src.ip": "192.0.2.7/32"})))
        self.assertEqual(self.sw.run["lists"]["UNIFI-IP"], [
            f"permit tcp any 127.0.0.1 0.0.0.0 eq {self.sw.port}", "deny tcp any 192.0.2.0 0.0.0.255 eq 80",
            "permit tcp 192.0.2.7 0.0.0.0 192.0.2.0 0.0.0.255 eq 443"])
        self.assertTrue(b.apply(config() + self.rules({**self.WEB, "dst.port": "22"})))
        self.assertEqual(len(self.sw.run["lists"]["UNIFI-IP"]), 2)
        b.block_client(self.A, True)
        self.assertEqual(set(self.sw.run["lists"]), {"UNIFI-IP", "UNIFI-BLOCKED", "UNIFI-REST"})
        b.block_client(self.A, False)
        self.end(was, b)

    def test_acl_rules_that_fail_are_taken_back(self):
        for command in ("ip access-list UNIFI-IP", "deny tcp any 192.0.2.0 0.0.0.255 eq 80", "ip access-group UNIFI-IP in 20", "mac access-group UNIFI-REST in 30"):
            for how in ("refuse", "ignore") if command.startswith(("deny", "ip access-g", "mac")) else ("refuse",):
                with self.subTest(command, how=how):
                    b, was = self.ready(), copy.deepcopy(self.sw.run)
                    self.sw.strike = {command: how}
                    self.assertIs(b.apply(config() + self.rules(self.WEB)), False)
                    self.sw.strike = {}
                    self.assertEqual((self.sw.run, self.sw.saves), (was, 0))
                    self.sw.typed.clear()

    def test_acl_rules_the_switch_cannot_have(self):
        for rules, why in (([{**self.WEB, "dst.port": str(n)} for n in range(1, 75)], "more than the 69 that fit"), ([{**self.WEB, "type": "icmp"}], "cannot be set")):
            b = self.ready()
            with self.assertLogs("dragoman", "INFO") as logs:
                b.apply(config() + self.rules(*rules))
            self.assertIn(why, "\n".join(logs.output))
            self.assertEqual(self.sw.typed, [])

    def test_a_port_with_an_access_list_of_its_own_is_left(self):
        self.port("Gi1/0/5")["lines"].append("ip access-group MINE in 1")
        b = self.ready()
        b.block_client(self.A, True)
        self.assertEqual([x for x in self.lines("Gi1/0/5") if "access-group" in x], ["ip access-group MINE in 1"])
        self.assertIn("mac access-group UNIFI-BLOCKED in 10", self.lines("Gi1/0/6"))

    def test_a_port_joins_a_group_and_leaves_it_with_rules_on(self):
        b, was, lag = self.ready(), copy.deepcopy(self.sw.run), {"opmode": "aggregate", "lag": "1"}
        b.block_client(self.A, True)
        self.assertTrue(b.apply(config({5: lag, 6: lag})))
        self.assertEqual((sum("access-group" in x for x in self.lines("Gi1/0/5")), sum("access-group" in x for x in self.lines("Po1"))), (0, 2))
        b.block_client(self.A, False)
        self.end(was, b)

    def test_port_recovery(self):
        b = self.ready()
        b.port_recovery(5)
        self.assertEqual(self.sw.typed, ["configure", "interface Gi1/0/5", "no shutdown", "exit", "exit"])
        self.sw.typed.clear()
        self.backend(DELLOS6_APPLY="0").port_recovery(5)
        self.assertEqual(self.sw.typed, [])

    # --- voice, QoS, jumbo frames, 802.1X ------------------------------------------------------------------------------------
    LOGIN = {"dot1x.status": "enabled", "dot1x.dynvlan": "disabled", "radius.auth.1.ip": "192.0.2.5", "radius.auth.1.port": "1812", "radius.auth.1.secret": "Fake-s3cret"}

    def whole(self, **more):
        return "".join(f"\nswitch.{k}={v}" for k, v in more.items())

    def test_voice_vlan(self):
        def check(b):
            s = self.port("Gi1/0/5")
            self.assertEqual((s["mode"], s["access"], self.sw.run["whole"]), ("access", 1, ["switchport voice vlan"]))
            self.assertIn("switchport voice vlan 20", s["lines"])
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(config({5: {"@3": "tagged"}}) + "\nswitch.vlan.3.port.5.voice=enabled"))
        check(b)
        self.end(was, b)

    def test_a_trunk_becomes_a_port_for_a_phone_and_a_trunk_again(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"@3": "tagged"}})))
        self.assertEqual(self.port("Gi1/0/5")["mode"], "trunk")
        self.assertTrue(b.apply(config({5: {"@3": "tagged"}}) + "\nswitch.vlan.3.port.5.voice=enabled"))
        self.assertEqual((self.port("Gi1/0/5")["mode"], "switchport voice vlan 20" in self.lines("Gi1/0/5")), ("access", True))
        self.assertTrue(b.apply(config({5: {"@3": "tagged"}})))
        self.assertEqual((self.port("Gi1/0/5")["mode"], self.port("Gi1/0/5")["allowed"], self.sw.run["whole"]), ("trunk", "1,20", []))

    def test_a_voice_vlan_the_switch_cannot_have_is_only_tagged(self):
        for ports, slot, why in (({5: {"@2": "tagged", "@3": "tagged"}}, 3, "not its only tagged VLAN"), ({5: {"@2": "tagged"}}, 2, "the untagged VLAN of a port")):
            with self.assertLogs("dragoman", "INFO") as logs:
                self.assertTrue(self.backend().apply(config()))
                self.assertTrue(self.backend().apply(config(ports) + f"\nswitch.vlan.{slot}.port.5.voice=enabled"))
            self.assertIn(why, "\n".join(logs.output))
            self.assertFalse([x for x in self.lines("Gi1/0/5") if "voice" in x])

    def test_lldp_med_and_jumbo_frames(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(config({5: {"lldpmed.opmode": "disabled"}, 6: {"lldpmed.opmode": "enabled"}}) + self.whole(jumboframes="enabled")))
        self.assertEqual((self.sw.run["whole"], "no lldp med" in self.lines("Gi1/0/5")), (["system jumbo mtu 9216"], True))
        self.end(was, b)

    def test_jumbo_frames_set_by_hand_are_held(self):
        self.sw.run["whole"] = ["system jumbo mtu 9000"]
        self.refused(self.backend(), config(), "HOLDING")

    QOS = {"qos.status": "true", "qos.65.id": "65", "qos.65.mode": "custom", "qos.65.policy.1.match.dscp": "46", "qos.65.policy.1.mark.queue": "7",
           "qos.65.policy.2.match.protocol": "17", "qos.65.policy.2.match.dstl4port": "5353", "qos.65.policy.2.mark.queue": "4",
           "qos.65.policy.2.mark.dscp": "34"}

    def test_qos(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(config({5: {"qos": "65"}, 6: {"qos": "65"}}) + self.whole(**self.QOS)))
        self.assertEqual(self.sw.run["blocks"], {
            "class-map UNIFI-Q65-1": ["match ip dscp 46"], "class-map UNIFI-Q65-2": ["match dstl4port 5353", "match protocol udp"],
            "policy-map UNIFI-Q65": ["class UNIFI-Q65-1", "class UNIFI-Q65-2"], "class UNIFI-Q65-1": ["assign-queue 6"],
            "class UNIFI-Q65-2": ["assign-queue 4", "mark ip-dscp 34"]})
        self.assertIn("service-policy in UNIFI-Q65", self.lines("Gi1/0/6"))
        self.assertTrue(b.apply(config({5: {"qos": "65"}}) + self.whole(**{**self.QOS, "qos.65.policy.1.mark.queue": "2"})))
        self.assertEqual(self.sw.run["blocks"]["class UNIFI-Q65-1"], ["assign-queue 2"])
        self.assertNotIn("service-policy in UNIFI-Q65", self.lines("Gi1/0/6"))
        self.end(was, b)

    def test_qos_that_fails_is_taken_back(self):
        for command in ("match dstl4port 5353", "class UNIFI-Q65-2", "service-policy in UNIFI-Q65"):
            with self.subTest(command):
                b, was = self.ready(), copy.deepcopy(self.sw.run)
                self.sw.strike = {command: "refuse"}
                self.assertIs(b.apply(config({5: {"qos": "65"}}) + self.whole(**self.QOS)), False)
                self.sw.strike = {}
                self.assertEqual((self.sw.run, self.sw.saves), (was, 0))
                self.sw.typed.clear()

    def test_802_1x_asks_only_where_unifi_says_so(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        modes = {5: {"dot1x.mode": "auto"}, 6: {"dot1x.mode": "multi_host"}, 7: {"dot1x.mode": "mac_based"}, 8: {"dot1x.mode": "force_unauthorized"},
                 17: {"dot1x.mode": "auto"}, 50: {"dot1x.mode": "auto"}}
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config(modes) + self.whole(**self.LOGIN)))
        self.assertEqual(self.sw.asking, {"Gi1/0/5", "Gi1/0/6", "Gi1/0/7", "Gi1/0/8"})
        self.assertEqual([x for x in self.lines("Gi1/0/7") if x == "mab" or "auth" in x], ["authentication host-mode multi-auth", "mab"])
        self.assertEqual(self.sw.run["blocks"], {"radius server auth 192.0.2.5": ["auth-port 1812", 'key 0 "Fake-s3cret"']})
        with open(b._journal) as fh:
            self.assertNotIn("Fake-s3cret", fh.read() + "\n".join(logs.output) + repr({k: v for k, v in b.__dict__.items() if k not in ("_cfg", "_keys", "writer")}))
        self.sw.typed.clear()
        self.assertTrue(b.apply(config({5: {"dot1x.mode": "auto"}}) + self.whole(**self.LOGIN)))        # 6 to 8 are open again
        self.assertNotIn("dot1x system-auth-control", self.sw.typed)
        self.assertIn("authentication port-control force-authorized", self.lines("Gi1/0/7"))
        self.sw.typed.clear()
        self.assertTrue(b.apply(config()))
        self.assertEqual(self.sw.typed[1:3], ["no dot1x system-auth-control", "no authentication enable"])      # before any port
        self.end(was, b)

    def test_802_1x_with_another_key(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"dot1x.mode": "auto"}}) + self.whole(**self.LOGIN)))
        self.sw.typed.clear()
        self.assertTrue(b.apply(config({5: {"dot1x.mode": "auto"}}) + self.whole(**{**self.LOGIN, "radius.auth.1.secret": "0ther"})))
        self.assertIn('key 0 "0ther"', self.sw.run["blocks"]["radius server auth 192.0.2.5"])
        self.assertTrue(b.apply(config({5: {"dot1x.mode": "auto"}}) + self.whole(**{**self.LOGIN, "radius.auth.1.secret": "0ther"})))

    def test_802_1x_never_starts_while_the_uplink_would_ask(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        self.sw.strike = {"authentication port-control force-authorized": "ignore"}
        self.assertIs(b.apply(config({5: {"dot1x.mode": "auto"}}) + self.whole(**self.LOGIN)), False)
        self.assertIsNone(self.sw.asking)
        self.assertEqual((self.sw.run, self.sw.saves), (was, 0))

    def test_802_1x_that_fails_is_taken_back(self):
        for command in ('key 0 "Fake-s3cret"', "authentication host-mode multi-host", "authentication enable", "dot1x system-auth-control"):
            with self.subTest(command):
                b, was = self.ready(), copy.deepcopy(self.sw.run)
                self.sw.strike = {command: "refuse"}
                with self.assertLogs("dragoman", "INFO") as logs:
                    self.assertIs(b.apply(config({5: {"dot1x.mode": "auto"}}) + self.whole(**self.LOGIN)), False)
                self.assertNotIn("Fake-s3cret", "\n".join(logs.output))
                self.sw.strike = {}
                self.assertEqual((self.sw.run, self.sw.saves), (was, 0))
                self.sw.typed.clear()

    def test_every_host_mode_set_by_hand_comes_back(self):
        lines = self.lines("Gi1/0/5")
        for mode in ("multi-auth", "multi-domain", "multi-domain-multi-host", "multi-host", "single-host"):
            with self.subTest(mode):
                self.port("Gi1/0/5")["lines"] = [*lines, f"authentication host-mode {mode}"]
                b, was = self.ready(), copy.deepcopy(self.sw.run)
                self.sw.strike = {"authentication enable": "refuse"}
                other = "multi_host" if mode == "multi-host" else "auto"
                self.assertIs(b.apply(config({5: {"dot1x.mode": other}}) + self.whole(**self.LOGIN)), False)
                self.sw.strike = {}
                self.assertEqual(self.sw.run, was)
                self.assertTrue(b.apply(config({6: {"name": "Desk"}})))
                self.port("Gi1/0/6")["name"] = was["ports"]["Gi1/0/6"]["name"]
                self.sw.typed.clear()

    def test_802_1x_without_a_server(self):
        b = self.ready()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config({5: {"dot1x.mode": "auto"}}) + self.whole(**{"dot1x.status": "enabled"})))
        self.assertIn("needs a RADIUS server", "\n".join(logs.output))
        self.assertEqual(self.sw.typed, [])

    def test_a_radius_server_set_by_hand_is_left(self):
        self.sw.run["blocks"]["radius server auth 192.0.2.9"] = ["auth-port 1812"]
        self.ready()
        self.assertEqual(self.sw.typed, [])

    # --- found in the second review --------------------------------------------------------------------------------------------
    def rest(self):
        """The ports that have one of the lists without the one that allows the rest: they pass nothing."""
        on = {p: [x.split()[2] for x in s["lines"] if "access-group" in x] for p, s in self.sw.run["ports"].items()}
        return [p for p, x in on.items() if x and "UNIFI-REST" not in x]

    def test_an_unblock_that_is_cut_off_is_taken_back_without_closing_a_port(self):
        b = self.ready()
        b.block_client(self.A, True)
        was, n = copy.deepcopy(self.sw.run), [0]

        def cut():
            n[0] += 1
            if n[0] == 11:
                self.sw.strike = {"no mac access-group UNIFI-BLOCKED in": "cut"}
            return self.sw._do("no mac access-group UNIFI-BLOCKED in", ["#", "config", f"config-if-Gi1/0/{n[0]}"])
        self.sw.strike = {"no mac access-group UNIFI-BLOCKED in": cut}
        with mock.patch.object(b, "_undo", side_effect=ConnectionError("gone")):
            b.block_client(self.A, False)
        self.assertTrue(n[0] >= 11 and "goal" in b._note)
        self.sw.strike = {}
        self.assertFalse(b.unsettled())
        self.assertEqual(self.sw.run["lists"], was["lists"])        # each rule once
        self.assertEqual((self.rest(), self.sw.shut_out), ([], []))
        self.assertEqual({p: sorted(s["lines"]) for p, s in self.sw.run["ports"].items()}, {p: sorted(s["lines"]) for p, s in was["ports"].items()})

    def test_a_rule_that_is_refused_leaves_the_rules_before_it_on(self):
        b = self.ready()
        b.block_client(self.A, True)
        was = {p: sorted(s["lines"]) for p, s in self.sw.run["ports"].items()}
        self.sw.strike = {"deny 0200.0000.0a02 0000.0000.0000 any": "refuse"}
        b.block_client(self.B, True)
        self.assertEqual({p: sorted(s["lines"]) for p, s in self.sw.run["ports"].items()}, was)
        self.assertEqual((self.sw.run["lists"]["UNIFI-BLOCKED"], self.sw.shut_out), (["deny 0200.0000.0a01 0000.0000.0000 any"], []))

    def test_a_qos_profile_that_is_refused_leaves_the_one_before_it_on(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"qos": "65"}}) + self.whole(**self.QOS)))
        was = copy.deepcopy(self.sw.run)
        self.sw.strike = {"assign-queue 2": "refuse"}
        self.assertIs(b.apply(config({5: {"qos": "65"}}) + self.whole(**{**self.QOS, "qos.65.policy.1.mark.queue": "2"})), False)
        self.assertEqual((self.sw.run["blocks"], self.lines("Gi1/0/5")), (was["blocks"], sorted(was["ports"]["Gi1/0/5"]["lines"])))

    def test_a_refusal_while_a_change_is_taken_back_closes_no_port(self):
        b = self.ready()
        b.block_client(self.A, True)
        for refused in ("mac access-group UNIFI-REST in 30", "no mac access-group UNIFI-BLOCKED in"):
            with self.subTest(refused):
                self.sw.strike = {"deny 0200.0000.0a02 0000.0000.0000 any": "refuse", refused: "refuse"}
                b.block_client(self.B, True)
                self.assertEqual((self.rest(), self.sw.shut_out), ([], []))
                self.sw.strike = {}
                b.unsettled()
                self.assertEqual((self.rest(), "goal" in b._note), ([], False))
                b.block_client(self.B, False)

    def test_a_port_is_not_closed_without_its_clients(self):
        b, only = self.ready(), {"port-security": "enabled", "port-security.mac.1": self.A}
        self.assertTrue(b.apply(config({5: only})))
        self.sw.strike = {"switchport port-security mac-address 0200.0000.0a01 vlan 1": "refuse", 'description "x"': "refuse"}
        b.apply(config({6: {"name": "x"}}))
        lines = self.lines("Gi1/0/5")
        self.assertFalse("switchport port-security" in lines and not any("mac-address" in x for x in lines), lines)

    def test_the_uplink_is_trusted_wherever_it_is(self):
        b = self.ready()
        snoop = "\nswitch.dhcp_snoop.status=enabled"
        self.sw.strike = {"ip dhcp snooping trust": "ignore"}
        self.assertIs(b.apply(config() + snoop), False)
        self.assertEqual((self.sw.run["whole"], self.sw.saves), ([], 0))
        self.sw.strike = {}
        self.assertTrue(b.apply(config({5: {"name": "again"}}) + snoop))
        self.port("Gi1/0/17")["lines"].remove("ip dhcp snooping trust")
        self.assertTrue(b.apply(config({5: {"name": "again"}}) + snoop))
        self.assertIn("ip dhcp snooping trust", self.lines("Gi1/0/17"))

    def test_what_sleeps_on_a_port_is_not_woken(self):
        self.port("Gi1/0/17")["lines"] += ["switchport port-security", "keepalive"]
        b = self.backend()
        b.withhold({"port-security", "loop-protection"})
        self.assertTrue(b.apply(config()))
        self.assertTrue(b.apply(config({5: {"name": "Desk"}})))
        self.assertEqual(self.sw.run["whole"], [])

    def test_a_group_with_a_protected_port_gets_no_list(self):
        self.port("Te1/0/1")["lines"].append("channel-group 2 mode active")
        self.port("Te1/0/2")["lines"].append("channel-group 2 mode active")
        lag = {"opmode": "aggregate", "lag": "1"}
        b = self.backend()
        self.assertTrue(b.apply(config({49: lag, 50: lag})))
        b.block_client(self.A, True)
        self.assertFalse([x for x in self.lines("Po2") + self.lines("Te1/0/1") if "access-group" in x])
        self.assertIn("mac access-group UNIFI-BLOCKED in 10", self.lines("Gi1/0/5"))

    def test_blocked_clients_before_unifi_has_said_who_they_are(self):
        b = self.ready()
        b.blocked_sta("\n".join(f"02:00:00:00:0a:{n:02x}" for n in range(1, 13)))
        was = copy.deepcopy(self.sw.run)
        os.remove(b.blocklist.path)
        self.assertTrue(self.backend().apply(config({5: {"name": "Desk"}})))
        self.assertEqual(self.sw.run["lists"], was["lists"])

    def test_a_block_does_not_send_a_failed_config_again(self):
        b = self.ready()
        self.sw.strike = {'description "x"': "refuse"}
        self.assertIs(b.apply(config({5: {"name": "x"}})), False)
        self.sw.typed.clear()
        b.block_client(self.A, True)
        self.assertEqual(self.sw.typed, [])
        self.sw.strike = {}
        self.assertTrue(b.apply(config()))
        self.assertEqual(len(self.sw.run["lists"]), 2)

    def test_what_a_port_that_is_off_has_is_held_too(self):
        self.port("Gi1/0/5").update(on=False)
        self.port("Gi1/0/5")["lines"] += ["switchport protected 0", "speed auto 100"]
        self.refused(self.backend(), config({5: {"status": "disabled"}}), "HOLDING")

    def test_a_port_that_learns_its_clients_is_left(self):
        self.port("Gi1/0/5")["lines"].append("switchport port-security")
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"name": "Desk"}, 6: {"name": "Lamp"}})))
        self.assertIn("switchport port-security", self.lines("Gi1/0/5"))
        self.assertEqual(self.port("Gi1/0/6")["name"], "Lamp")

    def test_a_port_with_an_ipv6_list_is_left(self):
        self.port("Gi1/0/5")["lines"].append("ipv6 traffic-filter MINE in 1")
        self.ready().block_client(self.A, True)
        self.assertFalse([x for x in self.lines("Gi1/0/5") if "access-group" in x])

    def test_rules_in_other_words(self):
        for listed, meant in (("1010 permit tcp 0.0.0.0 255.255.255.255 host 192.0.2.7 eq http", "permit tcp any 192.0.2.7 0.0.0.0 eq 80"),
                              ("deny udp any 192.0.2.1 0.0.0.0 range ftp 80", "deny udp any 192.0.2.1 0.0.0.0 range 21 80"),
                              ("permit ip 192.0.2.7 0.0.0.0 host 255.255.255.255", "permit ip 192.0.2.7 0.0.0.0 255.255.255.255 0.0.0.0")):
            self.assertEqual(dellos6.rule(listed), meant)

    # --- spanning tree, restart -------------------------------------------------------------------------------------------------
    TREE = {"stp.status": "enabled", "stp.priority": "4096"}

    def trees(self, ports=None, **more):
        """UniFi's config with the spanning tree of the switch in it."""
        mine = {1: {"stp.edge": "enabled", "stp.bpdu_guard": "enabled"}}
        ports = {**mine, **{i: {**mine.get(i, {}), **p} for i, p in (ports or {}).items()}}
        return config(ports) + self.whole(**{**self.TREE, **more})

    def tree_ready(self, **env):
        self.sw.run["whole"] = ["spanning-tree priority 4096", "spanning-tree bpdu-protection"]
        self.port("Gi1/0/1")["lines"].append("spanning-tree portfast")
        b = self.backend(DELLOS6_STP="1", **env)
        self.assertTrue(b.apply(self.trees()))
        self.assertEqual((self.sw.typed, b.first.held), ([], False))
        return b

    def test_spanning_tree_is_left_unless_asked_for(self):
        self.sw.run["whole"] = ["spanning-tree priority 4096", "spanning-tree bpdu-protection"]
        self.port("Gi1/0/1")["lines"].append("spanning-tree portfast")
        b = self.ready()
        self.assertFalse(b.features & {"stp", "stp-auto-edge", "stp-bpdu-guard"})
        self.assertTrue(b.apply(self.trees({5: {"stp.edge": "enabled", "stp.port_mode": "disabled"}}, **{"stp.priority": "32768"})))
        self.assertEqual(self.sw.typed, [])
        self.assertTrue(b.read_state()[0][0]["stp_edge_port"])

    def test_unifis_spanning_tree_is_held(self):
        self.sw.run["whole"] = ["spanning-tree priority 4096", "spanning-tree bpdu-protection"]
        self.refused(self.backend(DELLOS6_STP="1"), config() + self.whole(**{"stp.status": "enabled", "stp.priority": "32768"}), "HOLDING")

    def test_edges_and_priority(self):
        b, was = self.tree_ready(), copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(self.trees({5: {"stp.edge": "enabled", "stp.bpdu_guard": "enabled"}, 6: {"stp.edge": "disabled"}, 7: {"stp.port_mode": "disabled"}},
                                           **{"stp.priority": "8192"})))
        self.assertIn("spanning-tree portfast", self.lines("Gi1/0/5"))
        self.assertIn("no spanning-tree auto-portfast", self.lines("Gi1/0/6"))
        self.assertIn("spanning-tree disable", self.lines("Gi1/0/7"))
        self.assertIn("spanning-tree priority 8192", self.sw.run["whole"])
        self.assertTrue(b.apply(self.trees()))
        for run in (was, self.sw.run):
            run["whole"].sort()
            for s in run["ports"].values():
                s["lines"].sort()
        self.assertEqual(self.sw.run, was)

    def test_unifi_takes_a_port_off_auto_by_itself(self):
        """Seen on Network 11.1.69: `stp.edge=disabled` for ports with many addresses behind them, a minute after `auto`."""
        self.sw.run["whole"] = ["spanning-tree priority 4096", "spanning-tree bpdu-protection"]
        self.port("Gi1/0/1")["lines"].append("spanning-tree portfast")
        b = self.backend(DELLOS6_STP="1", DELLOS6_PROTECT="6,50")
        other = {5: {"stp.edge": "disabled"}, 6: {"stp.edge": "disabled"}}
        self.assertTrue(b.apply(self.trees(other)))
        self.assertEqual((b.first.held, self.sw.typed), (False, []))
        self.assertTrue(b.apply(self.trees({**other, 7: {"name": "Desk"}})))
        self.assertIn("no spanning-tree auto-portfast", self.lines("Gi1/0/5"))
        self.assertNotIn("no spanning-tree auto-portfast", self.lines("Gi1/0/6"))

    def test_bpdu_guard_is_for_every_edge_port(self):
        b = self.tree_ready()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(self.trees({5: {"stp.edge": "enabled"}, 6: {"stp.bpdu_guard": "enabled"}})))
        self.assertIn("for every edge port at once and for no other, whatever UniFi says of ports [5, 6]", "\n".join(logs.output))
        self.assertIn("spanning-tree bpdu-protection", self.sw.run["whole"])
        self.assertTrue(b.apply(self.trees({1: {"stp.bpdu_guard": "disabled"}})))
        self.assertNotIn("spanning-tree bpdu-protection", self.sw.run["whole"])

    def test_the_uplink_keeps_its_spanning_tree(self):
        b = self.tree_ready()
        self.assertTrue(b.apply(self.trees({17: {"stp.edge": "enabled", "stp.port_mode": "disabled"}}, **{"stp.status": "disabled"})))
        self.assertEqual(self.sw.typed, [])

    def test_a_group_has_one_spanning_tree(self):
        b, lag = self.tree_ready(), {"opmode": "aggregate", "lag": "1", "stp.edge": "disabled"}
        self.assertTrue(b.apply(self.trees({5: lag, 6: lag})))
        self.assertIn("no spanning-tree auto-portfast", self.lines("Po1"))
        self.assertTrue(b.apply(self.trees()))
        self.assertFalse([x for x in self.lines("Gi1/0/5") if "tree" in x])

    def test_a_group_with_a_protected_port_keeps_its_edge(self):
        lag = {"opmode": "aggregate", "lag": "1"}
        both = {5: lag, 6: lag}
        self.assertTrue(self.tree_ready().apply(self.trees(both)))
        b = self.backend(DELLOS6_STP="1", DELLOS6_PROTECT="6,50")
        self.sw.typed.clear()
        other = {i: {**lag, "stp.edge": "disabled"} for i in both}
        self.assertTrue(b.apply(self.trees(other)))
        self.assertEqual(self.sw.typed, [])
        self.assertTrue(b.apply(self.trees({**other, 7: {"name": "Desk"}})))

    def test_an_uplink_that_is_not_on_the_switch(self):
        lag = {"opmode": "aggregate", "lag": "1"}
        self.assertTrue(self.tree_ready().apply(self.trees({5: lag, 6: lag})))
        self.sw.typed.clear()
        b = self.backend(DELLOS6_STP="1", DELLOS6_PORTS="Gi1/0/1-16,Gi1/0/99,Gi1/0/18-48,Te1/0/1-2")
        self.refused(b, self.trees({5: lag, 6: lag, 7: {"name": "Desk"}}, **{"dhcp_snoop.status": "enabled"}), "port 17 (Gi1/0/99) is not on the switch")

    def test_without_an_uplink_a_group_is_compared_too(self):
        lag = {"opmode": "aggregate", "lag": "1"}
        self.assertTrue(self.tree_ready().apply(self.trees({5: lag, 6: lag})))
        with tempfile.TemporaryDirectory() as self.dir:
            b = self.backend(DELLOS6_STP="1", DELLOS6_APPLY="0", DELLOS6_UPLINK="", DELLOS6_PROTECT="")
            b.apply(self.trees({i: {**lag, "stp.edge": "enabled", "stp.bpdu_guard": "enabled"} for i in (5, 6)}))
            self.assertTrue(b.first.held)

    def test_another_kind_of_spanning_tree_is_left(self):
        self.sw.run["whole"] = ["spanning-tree mode rapid-pvst"]
        b = self.backend(DELLOS6_STP="1")
        self.assertTrue(b.apply(self.trees({5: {"stp.edge": "disabled"}})))
        self.assertEqual(self.sw.typed, [])

    def test_a_restart_is_asked_for_and_loses_what_is_not_saved(self):
        b = self.ready()
        self.assertFalse(b.reboot({}))
        self.assertEqual(self.sw.typed, [])
        b = self.backend(DELLOS6_ALLOW_REBOOT="1")
        for unsaved, keys in ((False, "y"), (True, "ny")):
            self.port("Gi1/0/5")["name"] = "not saved" if unsaved else ""
            self.assertTrue(b.reboot({}))
            self.assertEqual((self.sw.keys, self.port("Gi1/0/5")["name"], self.sw.saves), (keys, "", 0))
        self.sw.strike = {"reload": "refuse"}
        with self.assertRaises(dellos6.CliError):
            b.reboot({})

    # --- found in the third review ---------------------------------------------------------------------------------------------
    def login(self, ports=None, **more):
        return config({5: {"dot1x.mode": "auto"}, **(ports or {})}) + self.whole(**{**self.LOGIN, **more})

    def voice(self, ports, on, vlan=3):
        return config(ports) + "".join(f"\nswitch.vlan.{vlan}.port.{i}.voice=enabled" for i in on)

    def test_a_radius_server_set_by_hand_is_never_taken_over(self):
        self.sw.run["blocks"]["radius server auth 192.0.2.5"] = ["auth-port 1645"]
        b = self.ready()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(self.login()))
        self.assertIn("set by hand (192.0.2.5)", "\n".join(logs.output))
        self.assertEqual(self.sw.typed, [])
        self.sw.run["blocks"].clear()
        self.assertTrue(b.apply(self.login({6: {"name": "a"}})))
        self.assertTrue(b.apply(config({6: {"name": "a"}})))
        self.assertEqual(self.sw.run["blocks"], {})
        self.assertTrue(b.apply(config()))
        self.sw.run["blocks"]["radius server auth 192.0.2.5"] = ["auth-port 1645"]      # now somebody else's
        self.assertTrue(b.apply(config({6: {"name": "b"}})))
        self.assertIn("radius server auth 192.0.2.5", self.sw.run["blocks"])

    def test_a_login_line_set_by_hand_is_kept(self):
        self.sw.run["whole"] = [plan.AUTHZ]
        self.assertTrue(self.ready().apply(self.login()))
        self.assertEqual((self.sw.typed, self.sw.run["whole"]), ([], [plan.AUTHZ]))

    def test_802_1x_comes_back_with_its_key_or_not_at_all(self):
        for restarted, stays in ((False, True), (True, True), (False, False), (True, False)):
            with self.subTest(restarted=restarted, stays=stays):
                self.sw.strike = {}
                b = self.ready()
                self.assertTrue(b.apply(self.login()))
                was = copy.deepcopy(self.sw.run)
                b = self.backend() if restarted else b
                self.sw.strike = {"no lldp med": "ignore", **({"no radius server 192.0.2.5": "ignore"} if stays else {})}
                b.apply(config({6: {"lldpmed.opmode": "disabled"}}))
                on = "dot1x system-auth-control" in self.sw.run["whole"]
                self.assertFalse(on and 'key 0 "Fake-s3cret"' not in self.sw.run["blocks"].get("radius server auth 192.0.2.5", ()))
                self.assertEqual(sorted(self.sw.run["whole"]), [] if restarted and not stays else sorted(was["whole"]))
                self.assertNotIn("goal", b._note)
                self.sw.strike = {}
                self.assertTrue(b.apply(config({7: {"name": f"x{restarted}{stays}"}})))
                self.assertTrue(b.apply(config()))
                self.sw.typed.clear()

    def test_the_uplink_is_asked_about_before_either_switch_goes_on(self):
        for before in ("authentication enable", "dot1x system-auth-control"):
            self.sw.strike = {before: "ignore"}
            b = self.ready()
            with mock.patch.object(self.sw, "_show", wraps=self.sw._show) as shown:
                b.apply(self.login({6: {"name": before[:5]}}))
            self.assertGreaterEqual(sum("show authentication interface" in str(c) for c in shown.call_args_list), 2)
            self.sw.strike = {}
            b.unsettled()
            self.assertTrue(b.apply(config()))
            self.sw.typed.clear()

    def test_ports_are_not_told_to_ask_while_802_1x_cannot_go_off(self):
        b = self.ready()
        self.assertTrue(b.apply(self.login()))
        self.sw.strike = {"no dot1x system-auth-control": "refuse"}
        b.apply(config())
        self.assertIn("authentication port-control force-authorized", self.lines("Gi1/0/17"))
        self.assertIn("dot1x system-auth-control", self.sw.run["whole"])

    def test_another_key_is_reason_to_try_again(self):
        b = self.ready()
        self.sw.strike = {"authentication host-mode multi-host": "refuse"}
        self.assertIs(b.apply(self.login()), False)
        self.sw.strike = {}
        self.assertIs(b.apply(self.login()), False)
        self.assertTrue(b.apply(self.login(**{"radius.auth.1.secret": "0ther"})))

    def test_a_voice_vlan_on_a_port_that_is_not_the_agents_stays(self):
        self.sw.run["whole"] = ["switchport voice vlan"]
        self.port("Te1/0/2")["lines"].append("switchport voice vlan 20")
        self.port("Gi1/0/48")["lines"].append("switchport voice vlan 20")
        b = self.backend(DELLOS6_PORTS="Gi1/0/1-47,Te1/0/2", DELLOS6_PROTECT="48")
        mapped = {48: {**STORM, "@3": "tagged"}}
        def conf(names=()):
            return cfg({i: {**STORM, **SAME.get(i, {}), **mapped.get(i, {}), **dict(names).get(i, {})} for i in range(1, 49)}, NETS) + "".join(f"\nswitch.vlan.{n}.igmp_snooping=true" for n in (1, 2, 3))
        self.assertTrue(b.apply(conf()))
        self.assertFalse(b.first.held)
        self.assertTrue(b.apply(conf({7: {"name": "Desk"}})))
        self.assertEqual(self.port("Gi1/0/7")["name"], "Desk")
        self.assertIn("switchport voice vlan 20", self.lines("Te1/0/2"))
        self.assertIn("switchport voice vlan", self.sw.run["whole"])

    def test_one_voice_vlan_of_unifi_does_not_end_the_hold_for_another(self):
        self.sw.run["whole"] = ["switchport voice vlan"]
        self.port("Gi1/0/5")["lines"].append("switchport voice vlan 20")
        self.refused(self.backend(), self.voice({5: {"@3": "tagged"}, 6: {"@3": "tagged"}}, [6]), "HOLDING")

    def test_a_voice_vlan_and_an_untagged_one_change_places(self):
        b = self.ready()
        untagged = {"@1": "exclude", "@3": "untagged"}
        self.assertTrue(b.apply(self.voice({5: {"@3": "tagged"}}, [5])))
        self.assertTrue(b.apply(config({3: untagged})))
        self.assertEqual(self.port("Gi1/0/3")["access"], 20)
        self.assertTrue(b.apply(self.voice({5: {"@3": "tagged"}}, [5])))
        self.assertIn("switchport voice vlan 20", self.lines("Gi1/0/5"))

    def test_a_port_with_a_phone_joins_a_group(self):
        b, lag = self.ready(), {"opmode": "aggregate", "lag": "1"}
        self.assertTrue(b.apply(self.voice({5: {"@3": "tagged"}}, [5])))
        self.assertTrue(b.apply(config({5: lag, 6: lag})))
        self.assertFalse([x for x in self.lines("Gi1/0/5") if "voice" in x])

    def test_a_voice_vlan_stays_when_the_feature_is_off(self):
        self.sw.run["whole"] = ["switchport voice vlan"]
        self.port("Gi1/0/5")["lines"].append("switchport voice vlan 20")
        b = self.backend()
        b.withhold({"lldp-med"})
        self.assertTrue(b.apply(config()))
        self.assertTrue(b.apply(config({5: {"@1": "exclude", "@2": "untagged"}})))
        self.assertEqual((self.port("Gi1/0/5")["access"], self.sw.run["whole"]), (10, ["switchport voice vlan"]))
        self.assertIn("switchport voice vlan 20", self.lines("Gi1/0/5"))

    def test_qos_stays_off_the_group_of_the_uplink(self):
        for p in ("Gi1/0/17", "Gi1/0/18"):
            self.port(p)["lines"].append("channel-group 1 mode active")
        self.port("Po1").update(mode="trunk", allowed="1,10,20")
        lag = {"opmode": "aggregate", "lag": "1", "@2": "tagged", "@3": "tagged"}
        b, ports = self.backend(), {17: lag, 18: lag}
        self.assertTrue(b.apply(config(ports)))
        self.assertTrue(b.apply(config({**ports, 18: {**lag, "qos": "65"}}) + self.whole(**self.QOS)))
        self.assertEqual(self.sw.typed, [])

    def test_a_protocol_with_a_name(self):
        self.assertEqual((dellos6.qos_line("match protocol 2"), dellos6.qos_line("match protocol igmp")), ("match protocol igmp",) * 2)

    # --- found in review ----------------------------------------------------------------------------------------------------
    # --- found in the fourth review --------------------------------------------------------------------------------------------
    def test_a_port_that_did_not_open_is_closed_again_as_it_was(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"port-security": "enabled", "port-security.mac.1": self.A}})))
        was = sorted(self.lines("Gi1/0/5"))
        self.sw.strike = {"no switchport port-security": "ignore"}
        self.assertIsNot(b.apply(config()), True)
        self.sw.strike = {}
        b.apply(config({6: {"name": "x"}}))
        self.assertNotIn("goal", b._note)
        self.assertIn(sorted(self.lines("Gi1/0/5")), (was, sorted(self.lines("Gi1/0/6"))))
        self.assertTrue(b.apply(config({6: {"name": "y"}})))
        self.assertNotIn("switchport port-security", self.lines("Gi1/0/5"))

    def test_an_edge_port_without_guard_when_guard_is_on_for_none(self):
        b = self.tree_ready()
        none = {1: {"stp.edge": "auto", "stp.bpdu_guard": "disabled"}}
        self.assertTrue(b.apply(self.trees(none)))
        self.assertIn("spanning-tree bpdu-protection", self.sw.run["whole"])
        self.assertTrue(b.apply(self.trees({**none, 5: {"stp.edge": "enabled"}})))
        self.assertIn("spanning-tree portfast", self.lines("Gi1/0/5"))
        self.assertNotIn("spanning-tree bpdu-protection", self.sw.run["whole"])

    def test_a_group_without_spanning_tree_of_ports_with_other_edges(self):
        b, lag = self.tree_ready(), {"opmode": "aggregate", "lag": "1", "stp.port_mode": "disabled"}
        self.assertTrue(b.apply(self.trees({5: {"stp.edge": "disabled"}})))
        self.assertTrue(b.apply(self.trees({5: lag, 6: lag})))
        self.assertIn("spanning-tree disable", self.lines("Po1"))

    def test_nothing_is_woken_on_a_port_that_is_left_alone(self):
        for name, line, change in (("Gi1/0/17", "keepalive", {"keepalive": "enabled"}), ("Te1/0/2", "keepalive", {"keepalive": "enabled"}),
                                   ("Gi1/0/17", "switchport port-security", {"port-security": "enabled", "port-security.mac.1": self.A}),
                                   ("Po3", "switchport port-security", {"port-security": "enabled", "port-security.mac.1": self.A})):
            with self.subTest(name=name, line=line):
                b = self.ready()
                self.port(name)["lines"].append(line)
                self.refused(b, config({5: change}), "would go on for the whole switch")
                self.port(name)["lines"].remove(line)

    def test_a_connection_that_just_goes_is_a_restart(self):
        async def gone(self, *_):
            raise dellos6.asyncssh.ConnectionLost("gone")
        b, until = self.backend(DELLOS6_ALLOW_REBOOT="1"), dellos6.Writer._until
        b.apply(config())

        async def once(me, found):
            if "y" in self.sw.__dict__.get("keys", ""):
                await gone(me)
            return await until(me, found)
        with mock.patch.object(dellos6.Writer, "_until", once):
            self.assertTrue(b.reboot({}))

    def test_a_block_that_failed_does_not_stop_a_repair(self):
        b = self.ready()
        self.sw.strike = {"mac access-group UNIFI-REST in 30": "refuse"}
        b.block_client(self.A, True)
        self.sw.strike = {}
        b.block_client(self.A, False)
        self.port("Gi1/0/5")["access"] = 10
        self.assertTrue(b.apply(config()))
        self.assertEqual(self.port("Gi1/0/5")["access"], 1)

    def test_a_voice_vlan_that_the_ports_of_a_group_had(self):
        b, untagged = self.ready(), {"@1": "exclude", "@3": "untagged"}
        self.assertTrue(b.apply(config({7: untagged, 8: untagged})))
        lag = {"opmode": "aggregate", "lag": "1"}
        self.assertTrue(b.apply(self.voice({7: lag, 8: lag, 5: {"@3": "tagged"}}, [5])))
        self.assertIn("switchport voice vlan 20", self.lines("Gi1/0/5"))

    # --- IGMP snooping -----------------------------------------------------------------------------------------------------------
    QUERIER = ["ip igmp snooping querier", "ip igmp snooping querier vlan 1", "ip igmp snooping querier vlan 1 address 192.0.2.252"]

    def igmp(self, *vlans, ports=None, **more):
        """UniFi's config with snooping on these of its VLANs (1 to 3 are 1, 10 and 20); `more`: what it says of the first."""
        on = "".join(f"\nswitch.vlan.{v}.igmp_snooping=true\nswitch.vlan.{v}.igmp_fastleave=false\nswitch.vlan.{v}.igmp_querier=\nswitch.vlan.{v}.igmp_querier_status=false" for v in vlans)
        return config(ports, snooping=False) + on + "".join(f"\nswitch.vlan.{vlans[0]}.{k}={v}" for k, v in more.items())

    def test_snooping_and_querier_are_held_until_unifi_has_them(self):
        self.sw.run["whole"] = list(self.QUERIER)
        b = self.backend()
        self.refused(b, config({5: {"name": "Desk"}}, snooping=False), "HOLDING")
        self.refused(b, self.igmp(1), "HOLDING")
        self.refused(b, self.igmp(1, 2, 3), "HOLDING")
        self.assertTrue(b.apply(self.igmp(1, 2, 3, igmp_querier_status="true")))       # UniFi gives no address: the switch keeps its own
        self.assertEqual((self.sw.typed, b.first.held), ([], False))
        self.assertTrue(b.apply(self.igmp(1, 2, 3, igmp_querier_status="true", ports={5: {"name": "Desk"}})))
        self.assertEqual(self.sw.run["whole"], self.QUERIER)

    def test_igmp_there_and_back(self):
        self.sw.run["whole"], full = list(self.QUERIER), {"igmp_querier_status": "true"}
        b = self.backend()
        b.apply(self.igmp(1, 2, 3, **full))
        was = copy.deepcopy(self.sw.run)
        self.assertTrue(b.apply(self.igmp(1, 3, igmp_fastleave="true", igmp_querier="192.0.2.9", **{"igmp_mroute_port.1": "9"}, **full)))
        self.assertEqual(sorted(self.sw.run["whole"]), sorted([
            "ip igmp snooping querier", "ip igmp snooping querier vlan 1", "ip igmp snooping querier vlan 1 address 192.0.2.9", "no ip igmp snooping vlan 10",
            "ip igmp snooping vlan 1 immediate-leave", "ip igmp snooping vlan 1 mrouter interface Gi1/0/9"]))
        self.assertTrue(b.apply(self.igmp(1, 2, 3, igmp_querier="192.0.2.252", **full)))
        self.assertEqual(sorted(self.sw.run["whole"]), sorted(was["whole"]))

    def test_igmp_that_fails_is_taken_back(self):
        self.sw.run["whole"], full = list(self.QUERIER), {"igmp_querier_status": "true"}
        for command in ("no ip igmp snooping vlan 10", "ip igmp snooping vlan 1 immediate-leave", "ip igmp snooping querier vlan 1 address 192.0.2.9"):
            for how in ("refuse", "ignore", "cut"):
                with self.subTest(command, how=how):
                    b = self.backend()
                    self.assertTrue(b.apply(self.igmp(1, 2, 3, **full)))
                    self.sw.strike = {command: how}
                    self.assertIsNot(b.apply(self.igmp(1, 3, igmp_fastleave="true", igmp_querier="192.0.2.9", **full)), True)
                    self.sw.strike = {}
                    self.assertEqual(sorted(self.sw.run["whole"]), sorted(self.QUERIER))
                    os.remove(b._journal)

    def test_a_new_vlan_is_without_snooping_when_unifi_says_so(self):
        b = self.backend()
        self.assertTrue(b.apply(self.igmp(1, 2, 3)))
        self.assertTrue(b.apply(self.igmp(1, 2, 3).replace(config(snooping=False), config(None, [*NETS, (30, "exclude")], False))))
        self.assertEqual((self.sw.run["whole"], 30 in self.sw.run["vlans"]), (["no ip igmp snooping vlan 30"], True))

    def test_snooping_that_is_off_for_the_whole_switch_is_left(self):
        self.sw.run["whole"] = ["no ip igmp snooping"]
        b = self.ready()
        self.assertTrue(b.apply(self.igmp(1, 2)))
        self.assertEqual(self.sw.typed, [])

    # --- ACL rules by MAC ----------------------------------------------------------------------------------------------------------
    def by_mac(self, *rules):
        return "".join(f"\nswitch.acl.mac.{n}.{k}={v}" for n, r in enumerate(rules, start=1) for k, v in {
            "name": "x", "action": "deny", "vlan": "1", "src.mac": "02:00:00:00:13:00", "src.mask": "ff:ff:ff:ff:ff:00", "dst.mac": "any",
            "dst.mask": "00:00:00:00:00:00", **r}.items())

    def test_mac_rules(self):
        b = self.ready()
        trunk = {6: {"@2": "tagged"}}
        self.assertTrue(b.apply(config(trunk) + self.by_mac({}, {"vlan": "10"}, {"action": "permit"})))
        rule = "deny 0200.0000.1300 0000.0000.00ff any"
        self.assertEqual(self.sw.run["lists"], {"UNIFI-REST": ["permit any any"], "UNIFI-MAC": [f"{rule} vlan eq 1", f"{rule} vlan eq 10"],
                                                "UNIFI-MAC-1": [rule], "UNIFI-MAC-10": [rule]})
        for port, name in (("Gi1/0/1", "UNIFI-MAC-10"), ("Gi1/0/5", "UNIFI-MAC-1"), ("Gi1/0/6", "UNIFI-MAC")):
            self.assertEqual({x for x in self.lines(port) if "access-group" in x}, {"mac access-group UNIFI-REST in 30", f"mac access-group {name} in 15"})
        self.assertFalse([x for x in self.lines("Gi1/0/17") + self.lines("Te1/0/2") if "access-group" in x])
        b.block_client(self.A, True)
        self.assertTrue(b.apply(config({5: {"@1": "exclude", "@2": "untagged"}}) + self.by_mac({}, {"vlan": "10"}) + self.rules(self.WEB)))
        self.assertEqual({x.split()[2] for x in self.lines("Gi1/0/5") if "access-group" in x}, {"UNIFI-REST", "UNIFI-IP", "UNIFI-MAC-10", "UNIFI-BLOCKED"})
        self.assertEqual(self.sw.shut_out, [])
        b.block_client(self.A, False)
        self.assertTrue(b.apply(config()))
        self.assertEqual((self.sw.run["lists"], [x for s in self.sw.run["ports"].values() for x in s["lines"] if "access-group" in x]), ({}, []))

    def test_mac_rules_that_fail_are_taken_back(self):
        for command in ("mac access-list extended UNIFI-MAC-1", "deny 0200.0000.1300 0000.0000.00ff any", "mac access-group UNIFI-MAC-1 in 15"):
            for how in ("refuse", "cut"):
                with self.subTest(command, how=how):
                    b, was = self.ready(), copy.deepcopy(self.sw.run)
                    self.sw.strike = {command: how}
                    self.assertIsNot(b.apply(config() + self.by_mac({})), True)
                    self.sw.strike = {}
                    self.assertEqual((self.sw.run, self.sw.saves, self.sw.shut_out), (was, 0, []))
                    self.sw.typed.clear()
                    os.remove(b._journal)

    # --- routing, DHCP ---------------------------------------------------------------------------------------------------------------
    def routed(self, *without, nets=(30, 40), **more):
        """What UniFi sends for networks the switch routes: the way to the gateway is VLAN 40, 30 has a DHCP server."""
        kv = {"routing_enabled": "true", "routing_interface.1.id": "1", "routing_interface.1.vlan": "40", "routing_interface.1.ip": "198.18.253.2",
              "routing_interface.1.mask": "255.255.255.0", "routing_interface.1.route.1.prefix": "0.0.0.0", "routing_interface.1.route.1.mask": "0.0.0.0",
              "routing_interface.1.route.1.gateway": "198.18.253.1", "routing_interface.2.id": "2", "routing_interface.2.type": "vlan", "routing_interface.2.vlan": "30",
              "routing_interface.2.purpose": "corporate", "routing_interface.2.ip": "198.18.13.1", "routing_interface.2.mask": "255.255.255.0",
              "routing_interface.2.opmode": "dhcp_server", "routing_interface.2.dhcp_server.ipstart": "198.18.13.1", "routing_interface.2.dhcp_server.ipend": "198.18.13.199",
              "routing_interface.2.dhcp_server.leasetime": "172800", "routing_interface.2.dhcp_server.dns.1": "198.18.13.53", "routing_interface.2.dhcp_server.dns.2": "198.18.13.54",
              "routing_interface.2.route.1.prefix": "203.0.113.128", "routing_interface.2.route.1.mask": "255.255.255.128", "routing_interface.2.route.1.gateway": "Null0",
              "routing_interface.2.route.2.prefix": "198.51.100.0", "routing_interface.2.route.2.mask": "255.255.255.0", "routing_interface.2.route.2.interface": "2"}
        kv = {k: v for k, v in {**kv, **{k.replace("__", "."): v for k, v in more.items()}}.items() if k not in without}
        n = len(NETS)
        carry = "".join(f"\nswitch.vlan.{i}.port.17.mode=tagged" for i in range(n + 1, n + 1 + len(nets)))
        return config(None, [*NETS, *((v, "exclude") for v in nets)]) + carry + self.whole(**kv)

    def test_routing(self):
        b, was = self.ready(), copy.deepcopy(self.sw.run)
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(self.routed()))
        self.assertIn("gives out one DNS server, 198.18.13.53", "\n".join(logs.output))
        self.assertEqual({n: sorted(x) for n, x in self.sw.run["blocks"].items()}, {
            "interface vlan 30": ["ip address 198.18.13.1 255.255.255.0"], "interface vlan 40": ["ip address 198.18.253.2 255.255.255.0"],
            "ip dhcp pool UNIFI-30": ["default-router 198.18.13.1", "dns-server 198.18.13.53", "lease 2", "network 198.18.13.0 255.255.255.0"]})
        self.assertEqual(sorted(self.sw.run["whole"]), sorted([
            "ip routing", "service dhcp", "ip route 0.0.0.0 0.0.0.0 198.18.253.1", "ip route 203.0.113.128 255.255.255.128 Null0", "ip route 198.51.100.0 255.255.255.0 vlan 30",
            "ip dhcp excluded-address 198.18.13.200 198.18.13.254", "ip dhcp excluded-address 198.18.13.1"]))
        self.sw.typed.clear()
        self.assertTrue(self.backend().apply(self.routed()))
        self.assertEqual(self.sw.typed, [])
        self.assertTrue(b.apply(self.routed("routing_interface.2.dhcp_server.leasetime", **{
            "routing_interface.2.opmode": "dhcp_relay", "routing_interface.2.dhcp_relay.1.ip": "192.0.2.5", "routing_interface.2.ip": "198.18.13.2"})))
        self.assertEqual(sorted(self.sw.run["blocks"]["interface vlan 30"]), ["ip address 198.18.13.2 255.255.255.0", "ip helper-address 192.0.2.5"])
        self.assertNotIn("service dhcp", self.sw.run["whole"])
        self.assertTrue(b.apply(self.routed("routing_enabled")))
        self.assertEqual((self.sw.run["blocks"], self.sw.run["whole"]), (was["blocks"], was["whole"]))

    def test_routing_that_fails_is_taken_back(self):
        for command in ("interface vlan 30", "ip address 198.18.13.1 255.255.255.0", "ip routing", "ip route 0.0.0.0 0.0.0.0 198.18.253.1", "ip dhcp pool UNIFI-30",
                        "network 198.18.13.0 255.255.255.0", "service dhcp"):
            for how in ("refuse", "cut"):
                with self.subTest(command, how=how):
                    b = self.ready()
                    self.sw.strike = {command: how}
                    self.assertIsNot(b.apply(self.routed()), True)
                    self.sw.strike = {}
                    self.assertEqual((self.sw.run["blocks"], self.sw.run["whole"], self.sw.run["vlans"], self.sw.saves), ({}, [], {1, 10, 20}, 0))
                    self.sw.typed.clear()
                    os.remove(b._journal)

    def test_what_is_routed_by_hand_is_left(self):
        self.sw.run["vlans"] |= {30, 40}
        self.sw.run["blocks"]["interface vlan 30"] = ["ip address 192.0.2.1 255.255.255.0"]
        self.sw.run["whole"] = ["ip routing", "ip route 0.0.0.0 0.0.0.0 192.0.2.254"]
        self.port("Gi1/0/17")["allowed"] = "1,10,20,30,40"
        was, b = copy.deepcopy(self.sw.run), self.backend()
        self.assertTrue(b.apply(self.routed("routing_enabled")))
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(self.routed()))
        said = "\n".join(logs.output)
        self.assertIn("interface vlan 30 is set by hand", said)
        self.assertIn("a route to 0.0.0.0 0.0.0.0 set by hand", said)
        self.assertEqual(sorted(self.sw.run["blocks"]), ["interface vlan 30", "interface vlan 40"])
        self.assertTrue(b.apply(self.routed("routing_enabled")))
        self.assertEqual((self.sw.run["blocks"], self.sw.run["whole"]), (was["blocks"], was["whole"]))

    def test_what_the_switch_cannot_route(self):
        b = self.ready()
        for change, why in (({"routing_interface.1.vlan": "50"}, "the switch has no VLAN 50"), ({"routing_interface.1.vlan": "1"}, "the address of the switch itself is in VLAN 1")):
            with self.assertLogs("dragoman", "INFO") as logs:
                b.apply(self.routed(**change))
            self.assertIn(f"nothing is routed: {why}", "\n".join(logs.output))
            self.assertEqual(self.sw.run["blocks"], {})
        with self.assertLogs("dragoman", "INFO") as logs:
            b.apply(self.routed(**{"routing_interface.2.purpose": "guest"}))
        self.assertIn("Isolate Network is on", "\n".join(logs.output))
        self.assertEqual(sorted(self.sw.run["blocks"]), ["interface vlan 40"])

    # --- found in the fifth review ---------------------------------------------------------------------------------------------
    def test_a_restart_before_a_new_vlan_was_saved(self):
        """An undo needs the VLANs that settings of the whole switch are for."""
        for text in (config(None, [*NETS, (30, "exclude")]), self.routed()):
            with self.subTest(routed="routing" in text):
                b = self.backend(DELLOS6_SAVE="0")
                self.assertTrue(b.apply(config()))
                self.assertTrue(b.apply(text))

                def gone():
                    self.sw.restart()
                    raise OSError("gone")
                self.sw.strike = {"ip igmp snooping vlan 1 immediate-leave": gone}
                more = text + "\nswitch.vlan.1.igmp_fastleave=true"
                self.assertIsNot(b.apply(more), True)
                self.sw.strike = {}
                b = self.backend(DELLOS6_SAVE="0")
                b.apply(more)
                self.assertNotIn("goal", b._note)
                self.assertTrue(b.apply(text + "\nswitch.vlan.2.igmp_fastleave=true"))
                self.sw.restart()
                os.remove(b._journal)

    def test_routing_goes_with_its_networks(self):
        b = self.ready()
        self.assertTrue(b.apply(self.routed()))
        self.assertTrue(b.apply(config() + self.whole(routing_enabled="false")))
        self.assertEqual((self.sw.run["blocks"], self.sw.run["whole"]), ({}, []))
        self.assertTrue(b.apply(config({5: {"name": "Desk"}})))
        self.assertEqual(self.port("Gi1/0/17")["allowed"], "1,10,20,30,40")

    def test_a_new_vlan_keeps_snooping_that_is_not_the_agents(self):
        b = self.backend()
        b.withhold({"igmp-snooping", "igmp-snooping-advanced"})
        self.assertTrue(b.apply(config(snooping=False)))
        self.assertTrue(b.apply(config(None, [*NETS, (30, "exclude")], False)))
        self.assertEqual((self.sw.run["whole"], 30 in self.sw.run["vlans"]), ([], True))

    def test_a_vlan_that_was_not_made_leaves_nothing(self):
        b, text = self.ready(), config(None, [*NETS, (30, "exclude")])
        self.sw.strike = {"vlan 30": "cut"}
        self.assertIsNot(b.apply(text), True)
        self.sw.strike = {}
        self.assertEqual(self.sw.run["whole"], [])

    def test_one_word_that_is_not_listed_is_taken_back_with_the_rest(self):
        b, show = self.ready(), self.sw._show
        with mock.patch.object(self.sw, "_show", lambda cmd: (show(cmd) or "").replace("255.255.255.0 Vl30", "255.255.255.0 a-new-word") or None):
            self.assertIsNot(b.apply(self.routed()), True)
        self.assertEqual((self.sw.run["whole"], self.sw.run["blocks"]), ([], {}))

    def test_a_router_port_on_a_group(self):
        lag = {i: {"opmode": "aggregate", "lag": "1"} for i in (7, 8)}
        b, more = self.ready(), "\nswitch.vlan.2.igmp_mroute_lag.1=1"
        self.assertTrue(b.apply(self.igmp(1, 2, 3, ports=lag) + more))
        self.assertEqual(self.sw.run["whole"], ["ip igmp snooping vlan 10 mrouter interface Po1"])
        self.sw.typed.clear()
        self.assertTrue(self.backend().apply(self.igmp(1, 2, 3, ports=lag) + more))
        self.assertEqual(self.sw.typed, [])

    def test_a_querier_that_is_off_for_the_whole_switch(self):
        self.sw.run["whole"] = self.QUERIER[1:]
        b = self.backend()
        b.apply(self.igmp(1, 2, 3, igmp_querier_status="true"))
        self.assertTrue(b.apply(self.igmp(1, 2, 3, igmp_querier_status="true", ports={5: {"name": "Desk"}})))
        self.assertIn("ip igmp snooping querier", self.sw.run["whole"])

    def test_a_line_added_to_a_block_of_the_agents_is_named(self):
        b = self.ready()
        self.assertTrue(b.apply(self.routed()))
        self.sw.run["blocks"]["ip dhcp pool UNIFI-30"].append("domain-name home.example")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(self.routed(**{"routing_interface.2.dhcp_server.leasetime": "7200"})))
        self.assertIn("domain-name home.example\" was added by hand", "\n".join(logs.output))

    def test_addresses_are_excluded_before_the_pool_is_there(self):
        b = self.ready()
        self.assertTrue(b.apply(self.routed()))
        self.assertLess(self.sw.typed.index("ip dhcp excluded-address 198.18.13.1"), self.sw.typed.index("ip dhcp pool UNIFI-30"))

    def test_a_feature_that_is_offered_again_is_held(self):
        b = self.backend()
        b.withhold({"storm-control", "storm-control-percent"})
        text = cfg(SAME, NETS) + "".join(f"\nswitch.vlan.{n}.igmp_snooping=true" for n in (1, 2, 3))
        self.assertTrue(b.apply(text))
        self.assertFalse(b.first.held)
        self.refused(self.backend(), text, "HOLDING")

    def test_storm_control_of_a_port_that_is_off_is_held_too(self):
        self.port("Gi1/0/5")["on"] = False
        self.refused(self.backend(), config({5: {"status": "disabled", "stormctrl.status": "disabled"}}), "HOLDING")

    def test_a_setting_the_switch_does_not_list_is_taken_back(self):
        for hidden, change in (("traffic-shape", {"egress_rate_limit_kbps": "1000"}), ("switchport protected", {"isolation": "enabled"}),
                               ("speed", {"autoneg": "disabled", "speed": "100"}), ("keepalive", {"keepalive": "enabled"})):
            with self.subTest(hidden):
                self.sw.hidden = ""
                b, was = self.ready(), copy.deepcopy(self.sw.run)
                self.sw.hidden = hidden
                self.assertIs(b.apply(config({5: change})), False)
                self.assertEqual(self.sw.run, was)
                self.sw.typed.clear()

    def test_a_leftover_of_a_mirror_goes_first(self):
        self.sw.run["mirror"] = ["1 source interface Gi1/0/2"]
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"opmode": "mirror", "mirror_port": "1"}})))
        self.assertEqual(sorted(self.sw.run["mirror"]), ["1 destination interface Gi1/0/5", "1 mode", "1 source interface Gi1/0/1"])

    def test_speeds_set_by_hand_come_back(self):
        self.port("Gi1/0/5")["lines"].append("speed auto 100 1000")
        b = self.ready()
        self.sw.strike["shutdown"] = "ignore"
        self.assertIs(b.apply(config({5: {"autoneg": "disabled", "speed": "100"}, 6: {"status": "disabled"}})), False)
        self.assertIn("speed auto 100 1000", self.lines("Gi1/0/5"))

    def test_a_plain_speed_auto_comes_back(self):
        """An SFP+ port of an N1124T-ON lists `speed auto`, and reads as without a speed once it is held to 10000 (#292)."""
        self.port("Te1/0/1")["lines"].append("speed auto")
        b = self.ready()
        self.sw.hidden = "speed 10000"
        self.assertIs(b.apply(config({49: {"autoneg": "disabled", "speed": "10000"}})), False)
        self.assertIn("speed 10000", self.sw.typed)
        self.assertIn("speed auto", self.lines("Te1/0/1"))
        self.assertNotIn("goal", b._note)

    def sfp(self, b, **change):
        return b.apply(config({49: change} if change else None))

    def test_sfp_ports_at_the_default_stay_there(self):
        """UniFi's default is to negotiate, that of an N1124T-ON is 10000 without it, which it does not list (#292)."""
        self.sw.fixed = True
        b = self.ready()
        self.assertEqual(b.read_config().ports[49].speed, (10000, True))
        self.assertTrue(b.apply(config({49: {"name": "Host"}, 5: {"name": "Desk"}})))
        self.assertFalse([x for x in self.sw.typed if "speed" in x])

    def test_the_speeds_of_an_sfp_port(self):
        self.sw.fixed = True
        b = self.ready()
        slow, fast = {"autoneg": "disabled", "speed": "1000"}, {"autoneg": "disabled", "speed": "10000"}
        for change, line in ((slow, "speed 1000"), (fast, "speed 10000"), (slow, "speed 1000"), ({}, "speed 10000")):
            with self.subTest(change):
                self.assertTrue(self.sfp(b, **change))
                self.assertIn(line, self.lines("Te1/0/1"))
                self.assertEqual(self.sw.flash, self.sw.run)
        self.assertNotIn("speed auto", self.sw.typed)

    def test_auto_is_the_default_after_a_restart_too(self):
        """The link of an N1124T-ON's SFP+ port did not renegotiate with `speed auto` (#292)."""
        self.sw.fixed = True
        self.assertTrue(self.sfp(self.ready(), autoneg="disabled", speed="1000"))
        self.assertTrue(self.sfp(self.backend()))
        self.assertIn("speed 10000", self.lines("Te1/0/1"))

    def test_an_sfp_port_never_seen_at_its_default_negotiates(self):
        self.sw.fixed = True
        self.port("Te1/0/1")["lines"].append("speed 1000")
        b = self.backend()
        self.assertTrue(self.sfp(b, autoneg="disabled", speed="1000"))
        self.assertTrue(self.sfp(b))
        self.assertIn("speed auto", self.lines("Te1/0/1"))

    def test_speed_auto_set_by_hand_stays(self):
        self.sw.fixed = True
        self.port("Te1/0/1")["lines"].append("speed auto")
        self.assertTrue(self.sfp(self.ready()))
        self.assertFalse([x for x in self.sw.typed if "speed" in x])

    def test_auto_after_ten_gigabit_that_was_there_already(self):
        self.sw.fixed = True
        b = self.ready()
        self.assertTrue(self.sfp(b, autoneg="disabled", speed="10000"))
        self.assertTrue(self.sfp(b))
        self.assertEqual(self.sw.typed, [])

    def test_an_sfp_uplink_keeps_the_default(self):
        self.sw.fixed = True
        b = self.backend(DELLOS6_UPLINK="49")
        b.apply(config({49: {"autoneg": "disabled", "speed": "10000"}}))
        b.apply(config())
        self.assertFalse([x for x in self.sw.typed if "speed" in x])

    def test_an_sfp_speed_is_taken_back_to_the_default(self):
        self.sw.fixed = True
        b = self.ready()
        self.sw.hidden = "speed 1000$"
        self.sw.strike["shutdown"] = "ignore"
        self.assertIs(b.apply(config({49: {"autoneg": "disabled", "speed": "1000"}, 6: {"status": "disabled"}})), False)
        self.assertNotIn("speed 1000", self.lines("Te1/0/1"))
        self.assertNotIn("goal", b._note)

    def test_a_journal_from_before_the_default_was_known(self):
        self.sw.fixed = True
        b = self.ready()
        now = {**b._now, "Te1/0/1": b._now["Te1/0/1"]._replace(speed="")}
        self.port("Te1/0/1")["access"] = 10
        b._write_note(before=plan.dump(now), goal=plan.dump({**now, "Te1/0/1": now["Te1/0/1"]._replace(access=10, enabled=False)}), made=[], vlans=[1, 10, 20], config="x")
        self.assertFalse(b.unsettled())
        self.assertEqual(self.port("Te1/0/1")["access"], 1)
        self.assertNotIn("goal", b._note)

    def test_a_port_channel_that_was_shut_comes_on(self):
        self.port("Po1")["on"] = False
        lag = {"opmode": "aggregate", "lag": "1"}
        self.assertTrue(self.ready().apply(config({5: lag, 6: lag})))
        self.assertTrue(self.port("Po1")["on"])

    def test_the_uplink_is_never_isolated(self):
        self.ready().apply(config({17: {"isolation": "enabled"}, 5: {"isolation": "enabled"}}))
        self.assertEqual([p for p in self.sw.run["ports"] if "switchport protected 0" in self.lines(p)], ["Gi1/0/5"])

    def test_a_feature_that_is_switched_off_stays_as_it_is(self):
        b = self.backend()
        b.withhold({"storm-control", "storm-control-percent", "port-speed", "igmp-snooping", "igmp-snooping-advanced"})
        self.port("Gi1/0/5")["lines"].append("speed 100")
        self.assertTrue(b.apply(cfg(SAME, NETS)))
        self.assertEqual(self.sw.typed, [])

    def test_the_running_config_keeps_only_port_lines(self):
        with self.assertLogs("dragoman", "DEBUG") as logs:
            b = self.ready()
            b.apply(config({5: {"name": "Desk"}}))
        with open(b._journal) as fh:
            self.assertNotIn("0123456789abcdef", fh.read() + repr(b.__dict__) + "\n".join(logs.output))

    def test_only_these_commands_can_be_sent(self):
        for bad in ("no ip igmp snooping", "ip igmp snooping", "no ipv6 mld snooping", "no spanning-tree", "interface vlan 1", "no interface vlan 1", "ip address dhcp", "no ip dhcp pool OTHER", 'description "a" "b"', "erase startup-config",
                    "username x password y", "no interface port-channel 1", "no monitor session 1", "monitor session 1 source vlan 1", "storm-control broadcast action shutdown", "interface Gi1/0/5\nshutdown", "switchport mode general"):
            self.assertIsNone(dellos6.Writer.allowed.fullmatch(bad), bad)

    def test_a_journal_comes_back_the_same(self):
        s = {"Gi1/0/5": plan.State("trunk", native=10, allowed=frozenset({1, 10})), "Gi1/0/6": plan.State()}
        self.assertEqual(plan.load(plan.dump(s)), s)

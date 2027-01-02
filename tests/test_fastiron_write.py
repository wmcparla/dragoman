"""Writing with the FastIron backend (agent/fastiron.py, agent/fastiron_plan.py, agent/cliwrite.py) to a simulated ICX that
keeps its settings (tests/fastiron_sim.py): what it ends up with counts, not which commands it was sent."""
import asyncio
import copy
import itertools
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import capabilities
import cliwrite
import fastiron
import fastiron_plan as plan
import lifecycle
import settings
from tests.fastiron_sim import OUT, Icx, vlan
from tests.test_portcfg import cfg

NETS = [(1, "untagged"), (20, "exclude"), (30, "exclude")]
IN20 = {"pvid": 20, "@1": "exclude", "@2": "untagged"}
CHANGE = {5: {**IN20, "@3": "tagged", "name": "Bob's desk!"}, 7: {"status": "disabled"}}
SPEED = {"autoneg": "disabled", "speed": 100, "duplex": "disabled"}
LIMITS = {"stormctrl.status": "enabled", "stormctrl.type": "rate", "stormctrl.bcast": 300, "stormctrl.ucast": 1200,
          "egress_rate_limit_kbps": 8000}


PLAIN = {"on": True, "name": "", "plain": None, "tag": set(), "lines": set(), "poe": ""}     # a port after a factory reset


def config(ports=None, nets=NETS, **more):
    return cfg(ports, nets, **more)


class SwitchTest(unittest.TestCase):
    model = "ICX7250-24P"

    def setUp(self):
        self.sw = Icx(model=self.model)
        self.addCleanup(self.sw.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        for patch in (mock.patch.object(cliwrite, "READ_BACK", (0, 0)), mock.patch.object(cliwrite.clishell, "SSH_TIMEOUT", 5)):
            patch.start()
            self.addCleanup(patch.stop)

    def backend(self, **env):
        env = {"FASTIRON_HOST": "127.0.0.1", "FASTIRON_PORT": str(self.sw.port), "FASTIRON_USER": "reader",
               "FASTIRON_PW": "secret", "FASTIRON_UPLINK": "13", "FASTIRON_APPLY": "1", **env}
        with mock.patch.dict(os.environ, env):
            return fastiron.FastIronBackend(self.dir)

    def ready(self, **env):
        """A backend past its first push, which matched."""
        b = self.backend(**env)
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertFalse(b.first.held)
        self.assertEqual(self.sw.typed, [])
        return b

    def refused(self, b, text, why):
        before = len(self.sw.typed)
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(b.apply(text), False)
        self.assertIn(why, "\n".join(logs.output))
        self.assertEqual(self.sw.typed[before:], [])


class Compact(SwitchTest):
    model = "ICX7150-C12P"

    def test_traffic_limits_are_read_back_undone_and_withheld(self):
        b = self.ready(FASTIRON_UPLINK="16", FASTIRON_PROTECT="6")
        self.assertTrue({"storm-control", "egress-rate-limit"} <= b.features)
        self.refused(b, config({16: LIMITS}), "uplink")
        self.refused(b, config({6: LIMITS}), "FASTIRON_PROTECT")
        self.assertTrue(b.apply(config({5: LIMITS})))
        before = {"broadcast limit 300", "unknown-unicast limit 1200", "rate-limit output shaping 8000"}
        self.assertEqual(self.sw.run["ports"]["1/1/5"]["lines"], before)
        self.sw.strike["rate-limit output shaping 4000"] = "refuse"
        self.assertIs(b.apply(config({5: {**LIMITS, "stormctrl.bcast": 700, "egress_rate_limit_kbps": 4000}})), False)
        self.assertEqual(self.sw.run, self.sw.flash)
        b.withhold(["storm-control", "egress-rate-limit"])
        self.assertTrue(b.apply(config({5: {"name": "Desk", "stormctrl.status": "disabled", "egress_rate_limit_kbps": 0}})))
        self.assertFalse({"storm-control", "egress-rate-limit"} & b.features)
        self.assertEqual(self.sw.run["ports"]["1/1/5"]["lines"], before)

    def test_refused_version_keeps_last_capabilities_but_does_not_authorize_writes(self):
        b = self.backend(FASTIRON_UPLINK="16")
        mask = capabilities.SW_STORM_CONTROL | capabilities.SW_EGRESS_RATE_LIMIT

        def offered():
            b.read_state()
            return b.capabilities()["switch_caps"]["feature_caps"] & mask

        self.sw.strike["show version"] = "refuse"
        self.assertEqual(offered(), 0)
        self.sw.strike.clear()
        self.assertEqual(offered(), mask)
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.sw.strike["show version"] = "refuse"
        self.assertEqual(offered(), mask)
        self.refused(b, config({5: LIMITS}), "unknown version")
        self.sw.strike.clear()
        self.sw.release = "09.0.10"
        self.assertEqual(offered(), 0)

    def test_retained_manual_rates_are_explained(self):
        self.sw.run["ports"]["1/1/5"]["lines"].update({"broadcast limit 300", "rate-limit output shaping 8000"})
        self.sw.run["ports"]["1/1/6"]["lines"].add("multicast limit 100 kbps")
        b = self.backend(FASTIRON_UPLINK="16")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config({5: {"name": "Port 5"}, 6: {"name": "Port 6"}}, NETS[:1])))
        said = "\n".join(logs.output)
        self.assertIn("port 5: keeps broadcast rate 300 packets/s", said)
        self.assertIn("port 5: keeps the egress limit of 8000 kbit/s", said)
        self.assertIn("port 6: keeps storm control set on the switch", said)
        self.assertEqual(self.sw.typed, [])

    def test_unsupported_shaper_keeps_the_limit_and_another_port_can_change(self):
        self.sw.run["ports"]["1/1/5"]["lines"].add("rate-limit output shaping 8000")
        self.sw.strike["show interfaces"] = lambda: self.sw._show("show interfaces").replace(
            "GigabitEthernet1/1/5 is", "2.5GigabitEthernet1/1/5 is")
        b = self.ready(FASTIRON_UPLINK="16")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config({5: {"egress_rate_limit_kbps": 4000}, 6: {"name": "Desk"}}, NETS[:1])))
        self.assertIn("cannot shape traffic on 2.5GigabitEthernet", "\n".join(logs.output))
        self.assertEqual(self.sw.run["ports"]["1/1/5"]["lines"], {"rate-limit output shaping 8000"})
        self.assertEqual(self.sw.run["ports"]["1/1/6"]["name"], "Desk")

    def test_traffic_limits_hold_an_upgrade_and_are_not_offered_read_only(self):
        b = self.ready(FASTIRON_UPLINK="16")
        b._write_note(offers=sorted(b.offers - {"storm-control", "egress-rate-limit"}))
        b = self.backend(FASTIRON_UPLINK="16")
        self.assertIs(b.apply(config({5: LIMITS}, NETS[:1])), lifecycle.HELD)
        self.assertEqual(self.sw.typed, [])
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        reader = self.backend(FASTIRON_UPLINK="16", FASTIRON_READ_ONLY="1")
        reader.tick()
        self.assertFalse({"storm-control", "egress-rate-limit"} & reader.features)

    def test_limit_omission_after_restart_resets_only_what_we_changed(self):
        manual = self.sw.run["ports"]["1/1/6"]["lines"]
        manual.update({"broadcast limit 300", "rate-limit output shaping 8000"})
        b = self.ready(FASTIRON_UPLINK="16")
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(config({5: LIMITS}))
        b = self.backend(FASTIRON_UPLINK="16")
        self.assertTrue(b.apply(config({5: {"name": "Port 5"}, 6: {"name": "Port 6"}})))
        self.assertEqual(self.sw.run["ports"]["1/1/5"]["lines"], set())
        self.assertEqual(self.sw.run["ports"]["1/1/6"]["lines"], {"broadcast limit 300", "rate-limit output shaping 8000"})

    def test_manual_policies_in_other_units_are_left_alone(self):
        lines = {"broadcast limit 100 kbps", "rate-limit output shaping 8000 priority 7"}
        self.sw.run["ports"]["1/1/6"]["lines"].update(lines)
        b = self.ready(FASTIRON_UPLINK="16")
        self.assertTrue(b.apply(config({5: LIMITS, 6: {"name": "Desk"}})))
        self.assertEqual(self.sw.run["ports"]["1/1/6"]["lines"], lines)
        self.refused(b, config({6: LIMITS}), "storm control the agent cannot restore")
        self.refused(b, config({6: {"egress_rate_limit_kbps": 8000}}), "egress policy the agent cannot restore")

    def test_copper_uplink_slots_need_full_duplex_even_when_remapped(self):
        b = self.ready(FASTIRON_PORTS="1/1/1,1/2/1-2,1/1/5", FASTIRON_UPLINK="1")
        for i in (2, 3):
            for speed in (10, 100):
                self.refused(b, config({i: {**SPEED, "speed": speed}}), "cannot force")
        self.assertTrue(b.apply(config({2: {**SPEED, "duplex": "enabled"}, 4: SPEED})))
        self.assertEqual(self.sw.run["ports"]["1/2/1"]["lines"], {"speed-duplex 100-full"})
        self.assertEqual(self.sw.run["ports"]["1/1/5"]["lines"], {"speed-duplex 100-half"})

    def test_mixed_ports_power_and_sensors(self):
        b = self.backend(FASTIRON_UPLINK="16", FASTIRON_POE="1")
        b.tick()
        self.assertEqual(b.ports, [f"1/1/{n}" for n in range(1, 13)] + ["1/2/1", "1/2/2", "1/3/1", "1/3/2"])
        rows = b.table()
        self.assertEqual([(r["media"], r["speed"]) for r in rows[12:]], [("GE", 0)] * 2 + [("SFP+", 10000)] * 2)
        self.assertTrue(rows[15]["is_uplink"])
        self.assertEqual((b.chassis, b.lldp()[0]["local_port_idx"], b.lldp()[0]["chassis_id"]),
                         ("02:00:00:00:0a:bc", 16, "02:00:00:00:0D:EF"))
        self.assertEqual((set(b.poe_ports()), b.poe_budget()), (set(range(1, 13)), 124))
        self.assertEqual((rows[4]["speed"], b.poe_status()[5]["poe_power"], b.poe_status()[1]["poe_good"]), (100, "2.50", False))
        self.assertEqual((b.system()["cpu"], b.system()["mem_used"]), ("5", 543772672))
        self.assertEqual((b.environment()["has_fan"], b.environment()["general_temperature"]), (False, 69))

    def test_module_without_a_link_and_replacement_on_a_remapped_port(self):
        self.sw.up.remove("1/3/2")
        self.sw.strike["show optic 1/3/1"] = lambda: "1/3/1  24.5 C  3.31 volts  -3.4 dBm  -5.6 dBm  7.0 mA\n"
        b = self.backend(FASTIRON_READ_ONLY="1", FASTIRON_PORTS="1/3/2,1/2/1,1/3/1", FASTIRON_UPLINK="3")
        cable, copper, _ = b.read_state()[0]
        self.assertEqual((cable["up"], cable["sfp_found"], cable["sfp_compliance"]), (False, True, "10GE Passive Twinax 1m"))
        self.assertNotIn("sfp_found", copper)
        self.assertNotIn("sfp_temperature", cable)
        optic = b.read_state()[0][2]
        self.assertEqual((optic["sfp_temperature"], optic["sfp_rxpower"]), (24.5, -5.6))
        self.assertEqual([optic[k] for k in ("sfp_vendor", "sfp_rev", "sfp_part", "sfp_serial")],
                         ["Lab Optics", "A1", "LAB-SR", "LAB001"])
        del self.sw.modules["1/3/2"]
        empty = b.read_state()[0][0]
        self.assertFalse(empty["sfp_found"])
        self.assertNotIn("sfp_serial", empty)
        self.sw.modules["1/3/2"] = ("10GE SR 300m", "LAB-SR", "LAB003")
        self.assertEqual(b.read_state()[0][0]["sfp_serial"], "LAB003")
        self.sw.strike["show media ethernet 1/3/2"] = "refuse"
        self.assertEqual(b.read_state()[0][0]["sfp_serial"], "LAB003")   # cached until the next refresh
        later = fastiron.time.monotonic() + fastiron.MODULE_REFRESH
        with mock.patch.object(fastiron, "time") as clock:
            clock.monotonic.return_value = later
            b.read_state()  # the other cage was due first
            row = b.read_state()[0][0]
        self.assertTrue(row["sfp_found"])
        self.assertNotIn("sfp_serial", row)
        self.assertEqual(self.sw.typed, [])

    def test_slow_optic_does_not_hold_fresh_ports(self):
        b = self.backend(FASTIRON_UPLINK="16")
        self.assertEqual(b.read_state()[0][14]["sfp_serial"], "LAB001")
        self.assertEqual(b.read_state()[0][15]["sfp_serial"], "LAB002")
        self.sw.up.remove("1/3/1")
        self.sw.modules["1/3/1"] = ("10GE LR", "LAB-LR", "LAB003")

        async def late():
            await asyncio.sleep(1)
            return "1/3/1  24.5 C  3.31 volts  -3.4 dBm  -5.6 dBm  7.0 mA\n"

        self.sw.strike["show optic 1/3/1"] = late
        later = fastiron.time.monotonic() + fastiron.MODULE_REFRESH
        with mock.patch.object(fastiron, "time") as clock, mock.patch.object(fastiron, "MODULE_TIMEOUT", 0.5):
            clock.monotonic.return_value = later  # both due together
            with self.assertLogs("dragoman.fastiron", "INFO") as logs:
                b.tick()
            self.assertIn("module details unavailable", "\n".join(logs.output))
            row, other = b.table()[14:]
            self.assertEqual((row["up"], row["sfp_compliance"]), (False, "10GE LR"))
            self.assertNotIn("sfp_serial", row)
            self.assertEqual(other["sfp_serial"], "LAB002")
            self.sw.modules["1/3/2"] = ("10GE Passive Twinax  1m", "LAB-DAC", "LAB004")
            self.assertEqual(b.read_state()[0][15]["sfp_serial"], "LAB004")

    def test_lost_module_login_keeps_fresh_links_not_old_serials(self):
        b = self.backend(FASTIRON_UPLINK="15")
        b.read_state()
        self.assertEqual(b.read_state()[0][15]["sfp_serial"], "LAB002")
        self.sw.up.remove("1/3/2")
        self.sw.modules["1/3/2"] = ("10GE SR 300m", "LAB-SR", "LAB003")
        self.sw.strike["show media ethernet 1/3/2"] = "cut"
        row = b.read_state()[0][15]
        self.assertEqual((row["up"], row["sfp_compliance"]), (False, "10GE SR 300m"))
        self.assertNotIn("sfp_serial", row)

    def test_vlan_across_all_three_slots_and_power_off_without_saving(self):
        b = self.ready(FASTIRON_UPLINK="16", FASTIRON_POE="1", FASTIRON_SAVE="0")
        b.tick()
        changes = {i: {"@2": "tagged"} for i in range(12, 16)}
        changes[5] = {"poe": "shutdown"}
        self.assertTrue(b.apply(config(changes, NETS[:2], model=16)))
        live = b.read_config()
        self.assertEqual({i for i, p in live.ports.items() if 20 in p.tagged}, {12, 13, 14, 15})
        b._read_t = 0
        b.tick()
        self.assertEqual(b.poe_status()[5]["poe_mode"], "off")
        self.sw.restart()
        self.assertEqual((self.sw.run, self.sw.saves), (self.sw.flash, 0))
        restored = b.read_config()
        self.assertTrue(restored.ports[5].poe)
        self.assertNotIn(20, restored.vlans)


class Writing(SwitchTest):
    def test_module_reads_reach_the_last_cage_and_drop_removed_modules(self):
        b = self.backend(FASTIRON_PORTS="1/2/1-6", FASTIRON_UPLINK="1")
        ports = list(b.ports)
        self.sw.strike["show media"] = lambda: "".join(f"Port {p}: Type : 10GE SR (SFP+)\n" for p in ports)
        for p in ports:
            self.sw.strike[f"show media ethernet {p}"] = lambda p=p: f"Port {p}: Type : 10GE SR (SFP+)\n Part# : LAB Serial#: {p}\n"
        with mock.patch.object(fastiron, "MODULE_REFRESH", 0):
            for count in range(1, len(ports) + 1):
                rows = b.read_state()[0]
                self.assertTrue(all(r["sfp_found"] for r in rows))
                self.assertEqual([r["sfp_serial"] for r in rows if "sfp_serial" in r], ports[:count])
        ports.pop()
        self.assertNotIn("sfp_serial", b.read_state()[0][-1])

    def test_ports_the_model_does_not_have(self):
        """32 ports posing as a model with 26 (#57): the controller has no line about 27 to 32, and they got every network tagged."""
        nets = [(1, "untagged"), (20, "tagged"), (30, "tagged")]
        ports = {13: {}, **{i: {"@2": "exclude", "@3": "exclude"} for i in range(1, 27) if i != 13}}
        self.sw.run["ports"]["1/2/4"].update(name="lab", on=False)
        for env in ({}, {"FASTIRON_PROTECT": "1-12,14-32"}):
            with self.subTest(**env):
                b = self.backend(**env)
                before = {p: copy.deepcopy(self.port(p)) for p in self.sw.run["ports"] if p.startswith("1/2/")}
                b.first.release()
                with self.assertLogs("dragoman", "INFO") as logs:
                    self.assertTrue(b.apply(config(ports, nets, model=26)))
                self.assertIn("UniFi has no settings for ports 27-32", "\n".join(logs.output))
                self.assertEqual({p: self.port(p) for p in before}, before)
                self.assertEqual(self.port("1/1/13")["tag"], {20, 30})      # the rest is applied

    def port(self, name):
        return self.sw.run["ports"][name]

    def test_a_name_with_the_pagers_words(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"name": "--More-- x"}}, NETS[:1])))
        self.assertEqual((self.port("1/1/5")["name"], self.sw.saves), ("--More-- x", 1))

    def test_an_interface_that_does_not_open(self):
        b = self.ready()
        self.sw.strike["interface ethernet 1/1/5"] = lambda: "Somebody else is using it\n"
        self.assertIs(b.apply(config({5: {"stp.port_mode": "disabled"}}, NETS[:1])), False)
        self.assertNotIn("no spanning-tree", self.sw.typed)

    def test_no_buttons_while_the_first_config_is_held(self):
        b = self.backend(FASTIRON_POE="1")
        b.tick()
        b.apply(config({5: IN20}))
        self.assertTrue(b.first.held)
        b.power_cycle(1)
        b.port_recovery(4)
        self.assertEqual(self.sw.typed, [])

    def test_a_change_is_made_read_back_and_saved(self):
        b = self.ready()
        self.assertTrue(b.apply(config(CHANGE)))
        self.assertEqual(self.port("1/1/5"), {**PLAIN, "name": "Bob's desk", "plain": 20, "tag": {30}})
        self.assertFalse(self.port("1/1/7")["on"])
        self.assertEqual((set(self.sw.run["vlans"]), self.sw.saves, self.sw.flash), ({1, 20, 30}, 1, self.sw.run))
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config(CHANGE)))               # nothing left to do, and nothing saved again
        self.assertEqual((len(self.sw.typed), self.sw.saves), (typed, 1))
        self.assertTrue(b.apply(config()))                     # and back: a port UniFi has no name for keeps the switch's
        self.assertEqual(self.port("1/1/5"), {**PLAIN, "name": "Bob's desk"})
        self.assertTrue(self.port("1/1/7")["on"])

    def test_every_kind_of_port_to_every_other(self):
        kinds = [{}, IN20, {"@2": "tagged"}, {"@2": "tagged", "@3": "tagged"}, {"pvid": 30, "@1": "exclude", "@3": "untagged", "@2": "tagged"},
                 {**IN20, "@3": "tagged"}, {"status": "disabled"}, {"@1": "exclude", "@2": "tagged"},
                 {"stp.edge": "enabled", "stp.bpdu_guard": "enabled", "stp.port_mode": "disabled", "keepalive": "enabled",
                  "isolation": "enabled"}]
        b, todo, at = self.ready(), set(itertools.permutations(range(len(kinds)), 2)), 0
        while todo:              # one walk over every pair, each step a change
            to = next((z for a, z in sorted(todo) if a == at), None)
            to = min(todo)[0] if to is None else to
            todo.discard((at, to))
            with self.subTest(a=at, z=to):
                self.assertTrue(b.apply(config({5: kinds[to]})))
            at = to
        others = [p for n, p in self.sw.run["ports"].items() if n != "1/1/5"]
        self.assertTrue(all(p == PLAIN for p in others))

    def test_a_dry_run_and_the_read_only_mode_send_nothing(self):
        for env in ({"FASTIRON_APPLY": "0", "FIRST_PUSH": "apply"}, {"FASTIRON_APPLY": "0", "FASTIRON_READ_ONLY": "1"}):
            with self.subTest(env), mock.patch.dict(os.environ, env), self.assertLogs("dragoman", "INFO") as logs:
                b = self.backend(**env)
                self.assertTrue(b.apply(config(CHANGE)))
                self.assertEqual(self.sw.typed, [])
                self.assertEqual("would send untagged ethernet 1/1/5" in "\n".join(logs.output), "FASTIRON_READ_ONLY" not in env)
                self.assertEqual("vlan-tagging" in b.features, "FASTIRON_READ_ONLY" not in env)

    def test_the_switchs_own_vlans_go_into_the_controller_first(self):
        # As the ICX in #57 has them: VLANs on the switch that UniFi's config does not have on those ports.
        self.sw.run["vlans"].update({6: vlan()})
        self.port("1/1/11")["tag"].add(6)
        b = self.backend()
        b.seeder = mock.Mock()
        b.seeder.seed.return_value = (["port 11"], [])
        self.assertIs(b.apply(config()), lifecycle.HELD)
        self.assertEqual(self.sw.typed, [])
        ports = b.seeder.seed.call_args[0][0]
        self.assertEqual((set(ports), ports[11]["native"], ports[11]["tagged"]), ({11}, 1, {6}))

    def test_7250_offers_only_shaping_and_rounds_up_by_port_type(self):
        b = self.ready()
        self.assertNotIn("storm-control", b.features)
        self.assertIn("egress-rate-limit", b.features)
        limit = {**LIMITS, "egress_rate_limit_kbps": 1300}
        self.assertTrue(b.apply(config({5: limit, 25: limit})))
        self.assertEqual(self.port("1/1/5")["lines"], {"rate-limit output shaping 1304"})
        self.assertEqual(self.port("1/2/1")["lines"], {"rate-limit output shaping 1408"})
        self.assertTrue(b.apply(config({5: {"name": "Port 5", "egress_rate_limit_kbps": 1000000}})))
        self.assertEqual(self.port("1/1/5")["lines"], {"rate-limit output shaping 1304"})

    def test_port_speed_duplex_and_auto(self):
        b = self.ready(FASTIRON_PROTECT="6")
        self.sw.up.add("1/1/5")
        self.assertTrue(b.apply(config({5: SPEED, 25: {"autoneg": "disabled", "speed": 10000}})))
        self.assertEqual(self.port("1/1/5")["lines"], {"speed-duplex 100-half"})
        self.assertEqual(self.port("1/2/1")["lines"], {"speed-duplex 10g-full"})
        row = b.read_state()[0][4]
        self.assertEqual((row["speed"], row["full_duplex"], row["autoneg"]), (100, False, False))
        self.assertTrue(b.apply(config({5: {"autoneg": "enabled"}, 25: {"autoneg": "enabled"}})))
        self.assertEqual((self.port("1/1/5"), self.port("1/2/1")), (PLAIN, PLAIN))
        self.assertTrue(b.read_state()[0][4]["autoneg"])
        self.refused(b, config({13: SPEED}), "uplink")
        self.refused(b, config({6: SPEED}), "FASTIRON_PROTECT")
        for i, speed in ((5, 1000), (25, 100), (5, "100;reload")):
            self.refused(b, config({i: {**SPEED, "speed": speed, "duplex": "enabled"}}), "cannot force")
        self.port("1/1/13")["lines"].add("speed-duplex 100-full")
        self.refused(b, config({13: {"autoneg": "enabled"}}), "uplink")

    def test_an_untranslated_speed_does_not_block_other_changes(self):
        mode = "speed-duplex 1000-full-master"
        self.port("1/1/6")["lines"].add(mode)
        b = self.ready()
        self.assertTrue(b.apply(config({5: SPEED, 6: {"name": "Desk"}})))
        self.assertEqual(self.port("1/1/5")["lines"], {"speed-duplex 100-half"})
        self.assertEqual(self.port("1/1/6")["name"], "Desk")
        self.assertEqual(self.port("1/1/6")["lines"], {mode})
        for request in (SPEED, {"autoneg": "enabled"}):
            self.refused(b, config({6: {"name": "Desk", **request}}), "cannot restore")
        self.assertEqual(self.port("1/1/6")["lines"], {mode})

    def test_auto_explains_a_speed_kept_on_the_switch(self):
        self.port("1/1/6")["lines"].add("speed-duplex 100-half")
        b = self.ready()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config({6: {"name": "Port 6"}}, NETS[:1])))
        self.assertIn("port 6: keeps 100-half, which was set on the switch; clear it there with `no speed-duplex`",
                      "\n".join(logs.output))
        self.assertEqual(self.port("1/1/6")["lines"], {"speed-duplex 100-half"})
        self.assertEqual(self.sw.typed, [])

    def test_auto_omits_autoneg_but_only_resets_a_speed_the_agent_set(self):
        b = self.ready()
        self.port("1/1/6")["lines"].add("speed-duplex 100-half")
        forced = config({5: SPEED, 6: SPEED, 7: SPEED})
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(forced)
        self.assertTrue(self.backend().apply(forced))  # interrupted after writing, before confirmation
        self.port("1/1/7")["lines"] = {"speed-duplex 10-full"}
        auto = config({i: {"name": f"Port {i}"} for i in (5, 6, 7)})
        self.assertTrue(self.backend().apply(auto))
        self.assertEqual([self.port(f"1/1/{i}")["lines"] for i in (5, 6, 7)],
                         [set(), {"speed-duplex 100-half"}, {"speed-duplex 10-full"}])
        b = self.backend()
        self.assertTrue(b.apply(forced))
        b.adopted()
        self.assertTrue(b.apply(auto))
        self.assertEqual(self.port("1/1/5")["lines"], {"speed-duplex 100-half"})

    def test_speed_rollback_restores_manual_mode_and_an_old_journal_leaves_it_alone(self):
        b = self.ready()
        self.port("1/1/5")["lines"].add("speed-duplex 10-full")
        self.sw.strike["disable"] = "refuse"
        self.assertIs(b.apply(config({5: SPEED, 6: {"status": "disabled"}})), False)
        self.assertEqual(self.port("1/1/5")["lines"], {"speed-duplex 10-full"})
        self.assertEqual(self.sw.saves, 0)
        self.sw.strike.clear()
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(config({5: {"status": "disabled"}, 6: {"status": "disabled"}}))
        # Earlier journals didn't store speeds. Lose half the change to force an undo on restart.
        for key in ("before", "goal"):
            for name, state in b._note[key].items():
                if not name.startswith("vlan "):
                    del state[plan.State._fields.index("speed"):]
        b._write_note()
        self.port("1/1/6")["on"] = True
        self.assertFalse(self.backend().unsettled())
        self.assertTrue(self.port("1/1/5")["on"])
        self.assertEqual(self.port("1/1/5")["lines"], {"speed-duplex 10-full"})

    def test_speed_upgrade_holds_a_forced_speed_until_it_matches(self):
        b = self.ready()
        b._write_note(offers=sorted(b.offers - {"port-speed"}))
        b = self.backend()
        self.assertIs(b.apply(config({5: SPEED}, NETS[:1])), lifecycle.HELD)
        self.assertEqual(self.sw.typed, [])
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertTrue(b.apply(config({5: SPEED}, NETS[:1])))
        self.assertEqual(self.port("1/1/5")["lines"], {"speed-duplex 100-half"})

    def test_adding_temperature_reporting_keeps_the_saved_config_and_does_not_hold_changes(self):
        b = self.ready()
        before = sorted(b.offers - {"overheating"})
        b._write_note(offers=before)
        b = self.backend()
        self.assertFalse(lifecycle.outdated(config(nets=NETS[:1]), b.offers, before))
        self.assertIs(b.apply(config({5: {"name": "Desk"}}, NETS[:1])), True)
        self.assertEqual(self.port("1/1/5")["name"], "Desk")

    def test_an_upgrade_that_offers_more_is_held_until_it_matches(self):
        b = self.ready()                             # as a version left it that wrote down nothing about what it offered
        self.assertTrue(b.apply(config()))
        os.remove(os.path.join(self.dir, "fastiron-change.json"))
        self.port("1/1/4")["lines"].add("no spanning-tree")
        b, typed = self.backend(), len(self.sw.typed)
        self.assertIs(b.apply(config()), lifecycle.HELD)
        self.assertEqual(len(self.sw.typed), typed)
        self.assertTrue(b.apply(config({4: {"stp.port_mode": "disabled"}})))
        self.assertFalse(self.backend().first.held)              # once, not at every start
        self.assertTrue(self.backend(FASTIRON_POE="1").first.held)

    def test_what_is_refused(self):
        b = self.ready()
        off = config({5: {"status": "disabled"}})
        self.refused(b, config({13: {"status": "disabled"}}), "is the uplink and would be disabled")
        self.refused(b, config({13: IN20}), "its untagged VLAN would change")
        self.refused(b, config({5: {"@1": "exclude"}}), "would have no VLAN at all")
        self.refused(b, config({1: {"opmode": "aggregate", "lag": "1"}, 2: {"opmode": "aggregate", "lag": "1"}, 3: {"status": "disabled"}}),
                     "link aggregation")
        for release in ("08.0.30uT313", "08.0.70bT213", "09.0.10hT213"):
            self.sw.release = release
            self.refused(b, off, f"runs FastIron {release}")
        self.sw.strike["show version"] = "refuse"
        self.refused(b, off, "unknown version")
        self.sw.strike.clear()
        self.sw.release = "08.0.95qT213"
        self.sw.run["vlans"][1]["name"] = "home"
        self.refused(b, off, "which VLAN is its default one")
        self.sw.run["vlans"][1]["name"] = "DEFAULT-VLAN"
        self.sw.up = {"1/1/1"}
        self.refused(b, off, "has no link")
        self.refused(self.backend(FASTIRON_PROTECT="5-6", FASTIRON_UPLINK="1"), config({5: {"name": "x"}}), "FASTIRON_PROTECT")

    def test_the_uplink_keeps_its_poe(self):
        self.refused(self.poe(), config({13: {"poe": "shutdown"}}), "is the uplink and its PoE would be switched off")

    def test_the_uplink_keeps_the_vlans_the_switch_has_an_address_in(self):
        b = self.ready()
        self.assertTrue(b.apply(config({13: {"@2": "tagged", "@3": "tagged"}})))
        self.refused(b, config({13: {"@3": "tagged"}}), "may be the management VLAN. If the agent does not need them, take them off")
        self.sw.run["vlans"][30]["ve"] = True
        self.refused(b, config(), "lose the tagged VLANs [30], in which the switch has an address")
        self.assertTrue(b.apply(config({13: {"@3": "tagged"}})))       # 20 may go

    def test_the_default_vlan_is_not_tagged(self):
        b = self.ready()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config({5: {**IN20, "@1": "tagged"}})))
        self.assertIn("ports [5]: VLAN 1 is not tagged there", "\n".join(logs.output))
        self.assertEqual((self.port("1/1/5")["plain"], self.port("1/1/5")["tag"]), (20, set()))

    def test_a_port_with_tagged_vlans_only(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"@1": "exclude", "@2": "tagged"}})))
        self.assertEqual((self.port("1/1/5")["plain"], self.port("1/1/5")["tag"]), (OUT, {20}))
        self.assertEqual((b.read_config().ports[5].native, b.read_config().ports[6].native), (None, 1))
        self.assertTrue(b.apply(config({5: IN20})))
        self.assertEqual((self.port("1/1/5")["plain"], self.port("1/1/5")["tag"]), (20, set()))

    def test_the_settings_of_a_port(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"stp.edge": "enabled", "stp.bpdu_guard": "enabled", "keepalive": "enabled"},
                                        6: {"isolation": "enabled", "stp.port_mode": "disabled"}})))
        self.assertEqual(self.port("1/1/5")["lines"], {"spanning-tree 802-1w admin-edge-port", "stp-bpdu-guard", "loop-detection"})
        self.assertEqual(self.port("1/1/6")["lines"], {"protected-port", "no spanning-tree"})
        self.assertTrue(b.apply(config()))
        self.assertEqual((self.port("1/1/5"), self.port("1/1/6")), (PLAIN, PLAIN))
        for key, why in (("stp.bpdu_guard", "BPDU guard"), ("keepalive", "loop protection"), ("isolation", "port isolation")):
            self.refused(b, config({13: {key: "enabled"}}), f"is the uplink and would get {why}")
        self.refused(b, config({13: {"stp.port_mode": "disabled"}}), "would leave spanning tree")

    def test_a_new_vlan_gets_the_spanning_tree_of_the_default_one(self):
        self.sw.run["vlans"][1].update(stp="spanning-tree 802-1w", priority=4096)
        b = self.backend()
        self.assertIs(b.apply(config(nets=NETS[:1])), lifecycle.HELD)          # UniFi's priority is another one
        self.assertTrue(b.apply(config(nets=NETS[:1], priority=4096)))
        self.assertTrue(b.apply(config(priority=8192)))
        self.assertEqual({v: (s["stp"], s["priority"]) for v, s in self.sw.run["vlans"].items()},
                         dict.fromkeys((1, 20, 30), ("spanning-tree 802-1w", 8192)))

    def test_igmp_snooping_of_each_vlan(self):
        b = self.ready()
        on = "\nswitch.vlan.2.igmp_snooping=true\nswitch.vlan.2.igmp_querier_status=true\nswitch.vlan.3.igmp_snooping=true"
        self.assertTrue(b.apply(config() + on))
        self.assertEqual([self.sw.run["vlans"][v]["multicast"] for v in (1, 20, 30)], ["", "active", "passive"])
        self.assertTrue(b.apply(config()))
        self.assertEqual([self.sw.run["vlans"][v]["multicast"] for v in (1, 20, 30)], ["", "", ""])
        self.sw.run["vlans"][20]["multicast"] = "passive"
        b.withhold(["igmp-snooping"])
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config()))
        self.assertEqual((self.sw.run["vlans"][20]["multicast"], len(self.sw.typed)), ("passive", typed))

    def poe(self, **env):
        b = self.backend(FASTIRON_POE="1", **env)
        b.tick()
        b.first.release()
        b.read_config()
        return b

    def test_poe_off_and_on(self):
        self.port("1/1/2")["poe"] = "inline power priority 1"
        b = self.poe()
        self.assertTrue(b.apply(config({5: {"poe": "shutdown"}, 2: {"poe": "auto"}, 6: {"poe": "auto"}})))
        self.assertEqual([self.port(f"1/1/{n}")["poe"] for n in (2, 5, 6)], ["inline power priority 1", "no inline power", ""])
        self.assertTrue(b.apply(config({5: {"poe": "auto"}})))
        self.assertEqual(self.port("1/1/5")["poe"], "")

    def test_a_poe_change_lost_in_a_restart_of_the_switch_is_not_taken_for_done(self):
        b = self.poe()
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(config({5: {"poe": "shutdown"}}, nets=NETS[:1]))
        self.assertEqual(self.port("1/1/5")["poe"], "no inline power")
        self.sw.restart()
        self.refused(self.poe(), config({5: {"poe": "shutdown"}}, nets=NETS[:1]), "failed on the switch before")
        self.assertEqual(self.sw.saves, 0)

    def test_a_port_without_power_on_purpose_holds_the_first_push(self):
        self.port("1/1/5")["poe"] = "no inline power"
        b = self.backend(FASTIRON_POE="1")
        b.tick()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(b.apply(config({5: {"poe": "auto"}})), lifecycle.HELD)
        self.assertIn("port 5: poe False, wanted True", "\n".join(logs.output))
        self.assertEqual(self.sw.typed, [])

    def test_a_power_cycle(self):
        self.port("1/1/1")["poe"] = "inline power priority 1"
        seen = []
        with mock.patch.object(fastiron.time, "sleep", side_effect=lambda s: seen.append((s, self.port("1/1/1")["poe"]))):
            self.poe().power_cycle(1)
        self.assertEqual((seen, self.port("1/1/1")["poe"]), ([(fastiron.CYCLE, "no inline power")], "inline power priority 1"))
        self.port("1/1/7")["poe"] = "no inline power"
        typed = len(self.sw.typed)
        for port, env in ((13, {}), (1, {"FASTIRON_PROTECT": "1"}), (1, {"FASTIRON_APPLY": "0"}), (7, {}), (25, {}), (99, {})):
            with self.subTest(port=port, env=env):
                self.poe(**env).power_cycle(port)
                self.assertEqual(len(self.sw.typed), typed)

    def test_a_power_cycle_cut_off_half_way_gives_the_power_back(self):
        b = self.poe()
        with mock.patch.object(fastiron.time, "sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.power_cycle(1)
        self.assertEqual(self.port("1/1/1")["poe"], "no inline power")
        b = self.backend(FASTIRON_POE="1")
        b.tick()
        b.apply(config())
        self.assertEqual(self.port("1/1/1")["poe"], "")

    def test_a_port_the_switch_closed_is_shown_and_enabled_again(self):
        b = self.ready()
        self.sw.closed = {"1/1/5": "bpduguard", "1/1/6": "loop-detection", "1/1/7": "packet-inerror"}
        b._read_t = 0
        b.tick()
        rows = b.table()
        self.assertEqual([(r["up"], r["enable"], r.get("error_disabled_reason")) for r in rows[4:7]],
                         [(False, True, 2), (False, True, 1), (False, True, None)])
        b.port_recovery(5)
        self.assertEqual((set(self.sw.closed), self.port("1/1/5")["on"]), ({"1/1/6", "1/1/7"}, True))

    def test_reset_stats(self):
        b = self.ready()
        b.clear_counters(5)
        b.clear_counters(None)
        self.backend(FASTIRON_APPLY="0").clear_counters(None)
        self.assertEqual(self.sw.cleared, ["1/1/5", None])

    def test_a_config_that_failed_may_be_sent_when_only_a_vlan_setting_changed(self):
        b = self.ready()
        self.assertTrue(b.apply(config()))
        self.sw.strike = {"multicast passive": "refuse"}
        on = "\nswitch.vlan.2.igmp_snooping=true"
        self.assertIs(b.apply(config() + on), False)
        self.refused(b, config() + on, "failed on the switch before")
        self.assertTrue(b.apply(config() + on + "\nswitch.vlan.2.igmp_querier_status=true"))

    def test_a_refused_command_takes_the_whole_change_back(self):
        for bad, how in (("untagged ethernet 1/1/5", "refuse"), ("untagged ethernet 1/1/5", "ignore"), ("vlan 30 by port", "refuse"),
                         ("tagged ethernet 1/1/5", "cut"), ("disable", "ignore")):
            with self.subTest(bad=bad, how=how):
                self.sw.restart()
                b = self.backend() if self.sw.typed else self.ready()
                b.first.release()
                before, typed = copy.deepcopy(self.sw.run), len(self.sw.typed)
                self.sw.strike = {bad: how}
                self.assertIs(b.apply(config(CHANGE)), False)
                self.sw.strike = {}
                self.assertEqual((self.sw.run, self.sw.saves), (before, 0))          # names and VLANs too
                self.assertGreater(len(self.sw.typed), typed)
                self.refused(self.backend(), config(CHANGE), "failed on the switch before")      # also after a restart
                os.remove(os.path.join(self.dir, "fastiron-change.json"))

    def test_a_lockout_and_a_restart_of_the_switch(self):
        b = self.ready()
        self.sw.strike["untagged ethernet 1/1/5"] = "drop"
        self.assertIsNone(b.apply(config(CHANGE)))
        self.assertIsNone(b.apply(config(CHANGE)))             # still away
        self.sw.strike.clear()
        self.sw.restart()
        b = self.backend()                                     # the agent restarted too
        self.assertIs(b.apply(config(CHANGE)), False)
        self.assertEqual((self.sw.run, self.sw.saves), (self.sw.flash, 0))
        self.assertTrue(b.apply(config({7: {"status": "disabled"}})))

    def test_an_agent_stopped_half_way_keeps_the_change(self):
        b = self.ready()
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(config(CHANGE))
        self.assertEqual(self.sw.saves, 0)
        self.assertTrue(self.backend().apply(config(CHANGE)))
        self.assertEqual((self.sw.saves, self.sw.flash), (1, self.sw.run))

    def test_a_change_cut_off_after_one_that_was_not_saved(self):
        for settings in (self.sw.run, self.sw.flash):
            settings["vlans"][1]["stp"] = "spanning-tree 802-1w"      # a new VLAN gets it too
        b = self.ready(FASTIRON_SAVE="0")
        nets = [*NETS, (40, "exclude")]
        self.assertTrue(b.apply(config({5: {"pvid": 40, "@1": "exclude", "@4": "untagged"}}, nets)))
        before = copy.deepcopy(self.sw.run)
        self.sw.strike["disable"] = "drop"
        self.assertIsNone(b.apply(config({5: {"pvid": 20, "@1": "exclude", "@2": "untagged"}, 6: {"status": "disabled"}}, nets)))
        self.sw.strike.clear()
        self.sw.restart()                                      # which takes VLAN 40 away, as nothing was saved
        b = self.backend(FASTIRON_SAVE="0")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.sw.strike["spanning-tree 802-1w"] = "cut"     # the undo is cut off as well, with the VLAN made but not set
            with self.assertRaises(ConnectionError):
                b.unsettled()
            self.sw.strike.clear()
            self.assertIs(self.backend(FASTIRON_SAVE="0").unsettled(), False)
        self.assertEqual((self.sw.run["ports"], self.sw.run["vlans"][40]), (before["ports"], before["vlans"][40]))
        self.assertIn("lost VLANs [40]", "\n".join(logs.output))
        self.assertIn("vlan 20, vlan 30 changed meanwhile", "\n".join(logs.output))
        self.assertTrue(b.apply(config({7: {"status": "disabled"}}, nets)))

    def test_an_undo_after_a_restart_names_what_else_is_gone(self):
        b = self.ready(FASTIRON_SAVE="0")
        self.assertTrue(b.apply(config({9: {"status": "disabled"}}, NETS)))
        self.sw.strike["disable"] = "drop"
        self.assertIsNone(b.apply(config({9: {"status": "disabled"}, 5: {"pvid": 20, "@1": "exclude", "@2": "untagged"}, 6: {"status": "disabled"}}, NETS)))
        self.sw.strike.clear()
        self.sw.restart()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(self.backend(FASTIRON_SAVE="0").unsettled(), False)
        said = "\n".join(logs.output)
        self.assertIn("1/1/9", said[said.index("the change is undone"):])
        self.assertNotIn("runs its settings from before", said)

    def test_saving(self):
        b = self.ready(FASTIRON_SAVE="0")
        self.assertTrue(b.apply(config(CHANGE)))
        self.assertEqual(self.sw.saves, 0)
        self.sw.restart()
        self.assertIsNone(self.port("1/1/5")["plain"])
        b = self.backend()
        self.sw.strike["write memory"] = lambda: "Flash access in progress. Please try later\n"
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config(CHANGE)))
        self.assertIn("save them by hand", "\n".join(logs.output))

    def test_a_save_that_says_nothing_or_done_is_saved(self):
        b = self.ready()
        for answer, change in ((None, CHANGE), ("Write startup-config done.\n", {9: {"status": "disabled"}})):
            with self.subTest(answer):
                if answer:
                    self.sw.strike["write memory"] = lambda: answer
                with self.assertLogs("dragoman", "INFO") as logs:
                    self.assertTrue(b.apply(config(change)))
                said = "\n".join(logs.output)
                self.assertIn("translator: saved on", said)
                self.assertNotIn("save them by hand", said)
        self.assertEqual(self.sw.saves, 1)       # the second answer is scripted

    def test_only_its_own_commands_can_be_sent(self):
        w = fastiron.Writer(mock.Mock())
        for good in ("inline power priority 1 power-limit 15400", "no spanning-tree", "spanning-tree 802-1w priority 4096"):
            w._send(good)
        for bad in ("no vlan 1 by port", "spanning-tree single", "clear statistics dos-attack", "reload", "erase startup-config", "no vlan 1\nreload", "port-name a b", 'port-name "a" b', 'port-name "a\nb"',
                    "username x password y", "copy running-config tftp", "show running-config", "no interface ethernet 1/1/1",
                    "ip address 192.0.2.1/24", "write memory ", "vlan 10 name x by port", "speed-duplex 10g-half",
                    "speed-duplex 100-full\nreload"):
            with self.subTest(bad), self.assertRaises(fastiron.CliError):
                w._send(bad)

    def test_the_settings_go_together(self):
        env = {"DEVICE_BACKEND": "fastiron", "FASTIRON_HOST": "192.0.2.1", "FASTIRON_USER": "u", "FASTIRON_PW": "p", "FASTIRON_APPLY": "1",
               "DEVICE_MAC": "02:00:00:00:00:01"}
        self.assertIn("FASTIRON_UPLINK: required", "\n".join(settings.validate(env)[0]))
        self.assertIn("not possible with FASTIRON_READ_ONLY=1",
                      "\n".join(settings.validate({**env, "FASTIRON_UPLINK": "13", "FASTIRON_READ_ONLY": "1"})[0]))


class Planning(unittest.TestCase):
    A = plan.State(1, frozenset())

    def test_a_port_leaves_before_it_joins(self):
        a, b = plan.State(20, frozenset({30})), plan.State(30, frozenset({20}))
        self.assertEqual(plan.steps({"1/1/5": a}, {"1/1/5": b}), [
            "configure terminal", "vlan 20", "no untagged ethernet 1/1/5", "exit", "vlan 30", "no tagged ethernet 1/1/5", "exit",
            "vlan 30", "untagged ethernet 1/1/5", "exit", "vlan 20", "tagged ethernet 1/1/5", "exit", "end"])

    def test_nothing_to_do_is_nothing_sent(self):
        self.assertEqual(plan.steps({"1/1/5": self.A}, {"1/1/5": self.A}), [])

    def test_a_disabled_port_goes_off_first_and_on_last(self):
        b = self.A._replace(enabled=False, tagged=frozenset({20}), name="old desk")
        self.assertEqual(plan.steps({"p": self.A}, {"p": b})[1:4], ["interface ethernet p", "disable", 'port-name "old desk"'])
        self.assertEqual(plan.steps({"p": b}, {"p": self.A})[-4:], ["interface ethernet p", "enable", "exit", "end"])

    def test_the_real_config_of_an_icx7250(self):
        text = "vlan 1 name DEFAULT-VLAN by port\n!\nvlan 20 name management by port\n tagged ethe 1/1/3 \n" \
               " untagged ethe 1/1/1 to 1/1/2 ethe 1/2/1 \n router-interface ve 1\n spanning-tree 802-1w\n!\nvlan 30 by port\n" \
               " tagged ethe 1/1/1 \n!\n"
        found = {p: {"enabled": True, "name": ""} for p in ("1/1/1", "1/1/2", "1/1/3", "1/2/1")}
        got = fastiron.states(text, found, fastiron.default_vlan(text), {})
        self.assertEqual({p: (s.native, set(s.tagged)) for p, s in got.items() if p in found},
                         {"1/1/1": (20, {30}), "1/1/2": (20, set()), "1/1/3": (1, {20}), "1/2/1": (20, set())})
        self.assertEqual(fastiron.addressed(text), {20})
        self.assertEqual(got["vlan 20"], plan.Vlan("spanning-tree 802-1w"))


if __name__ == "__main__":
    unittest.main()

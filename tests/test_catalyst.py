"""Changing a Catalyst with classic IOS over SNMP (agent/catalyst.py) on a simulated one (tests/catalyst_sim.py)."""
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401
import catalyst
import gs348t
import portcfg
import settings
from portcfg import ALL, Port
from snmp import ACCESS_VLAN, TRUNK
from tests import catalyst_sim
from tests.test_gs348t import cfg

SAME = {1: {}, 2: {"access": 4}, 3: {"access": 1}, 4: {"access": 1}, 5: {"access": 1}}


def config(ports=None, vlans=(1, 3, 4)):
    """What UniFi sends when it agrees with the simulated switch, changed by `ports` {port: {key: value}}. "trunk" is (untagged,
    [tagged])."""
    text = cfg({**SAME, **{n: p for n, p in (ports or {}).items() if "trunk" not in p}}, vlans).split("\n")
    lists = {2: (4, [3]), 3: (1, [3]), **{n: p["trunk"] for n, p in (ports or {}).items() if "trunk" in p}}
    if ports and 2 in ports and "trunk" not in ports[2]:
        del lists[2]
    if ports and 3 in ports and "trunk" not in ports[3]:
        del lists[3]
    for n, (native, tagged) in lists.items():
        text = [x for x in text if f".port.{n}." not in x and not x.startswith(f"switch.port.{n}.")] + [f"switch.port.{n}.pvid={native}"] + [
            f"switch.vlan.{k}.port.{n}.mode={'untagged' if v == native else 'tagged' if v in tagged else 'exclude'}"
            for k, v in enumerate(vlans, 1)]
        text += [f"switch.port.{n}.{k}={v}" for k, v in (ports or {}).get(n, {}).items() if k != "trunk"]
    return "\n".join(text)


class CatalystTest(unittest.TestCase):
    def make(self, m=None, bad=lambda o, v: None, **env):
        self.sw = catalyst_sim.Switch(m, bad)
        self.addCleanup(self.sw.sock.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for p in (mock.patch.dict(os.environ, {
                "SNMP_HOST": "127.0.0.1", "SNMP_PORT": str(self.sw.port), "SNMP_COMMUNITY": "public", "SNMP_UPLINK": "1",
                "CATALYST_APPLY": "1", "CATALYST_WRITE_COMMUNITY": "write", **env}), mock.patch.object(gs348t, "CONFIRM", 1.5),
                mock.patch.object(catalyst.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)
        b = catalyst.CatalystBackend(d.name)
        b.first.release()
        return b

    def ports(self, b):
        return b.read_config().ports

    def test_reads_as_it_is_and_changes_nothing(self):
        b = self.make()
        self.assertEqual(self.ports(b), {1: Port(tagged=ALL), 2: Port(native=4, tagged=frozenset({3})), 3: Port(tagged=frozenset({3})),
                                         4: Port(), 5: Port(), 6: Port(tagged=ALL), 7: Port(tagged=ALL)})
        self.assertIs(b.apply(config()), True)
        self.assertEqual(self.sw.sets, [])

    def test_an_access_ports_vlan(self):
        b = self.make()
        self.assertIs(b.apply(config({4: {"access": 4}})), True)
        self.assertEqual(self.sw.sets, [(f"{ACCESS_VLAN}.10104", 4)])
        self.assertEqual(self.ports(b)[4], Port(native=4))

    def test_the_voice_vlan_stays_and_goes(self):
        b = self.make()
        self.assertIs(b.apply(config({2: {"trunk": (1, [3])}})), True)
        self.assertEqual(self.sw.sets, [(f"{ACCESS_VLAN}.10102", 1)])
        self.assertIs(b.apply(config({2: {"access": 1}})), True)
        self.assertEqual(self.sw.sets[1:], [(f"{catalyst.VOICE_VLAN}.10102", 4096)])

    def test_an_access_port_becomes_a_trunk_and_back(self):
        b = self.make()
        before = dict(self.sw.m)
        self.assertIs(b.apply(config({4: {"trunk": (4, [3])}})), True)
        self.assertEqual(self.ports(b)[4], Port(native=4, tagged=frozenset({3})))
        self.assertEqual(self.sw.sets[-1], (f"{TRUNK}.13.10104", 1))        # its VLANs were set before
        self.assertEqual(self.sw.m[f"{TRUNK}.4.10104"], catalyst.bitmaps((3, 4))[0])
        self.sw.slow = 2                                                      # and the access VLAN's row comes late
        self.assertIs(b.apply(config()), True)
        self.assertEqual(self.ports(b)[4], Port())
        self.assertEqual(self.sw.m[f"{ACCESS_VLAN}.10104"], before[f"{ACCESS_VLAN}.10104"])

    def test_a_trunks_vlans(self):
        """One with IOS's default list only loses the VLAN taken off; a VLAN the switch lacks is not added."""
        m = catalyst_sim.mib()
        for k, c in enumerate(catalyst.TRUNK_VLANS):
            m[f"{TRUNK}.{c}.10103"] = catalyst_sim.EVERY[k]
        b = self.make(m)
        self.assertIs(b.apply(config({3: {"trunk": (1, [3])}})), True)
        left = catalyst.snmp.allowed_on([self.sw.m[f"{TRUNK}.{c}.10103"] for c in catalyst.TRUNK_VLANS])
        self.assertEqual(set(range(1, 4095)) - left, {4})
        self.assertIs(b.apply(config({3: {"trunk": (1, [3, 4, 30])}}, (1, 3, 4, 30))), True)
        self.assertEqual(self.ports(b)[3], Port(tagged=ALL))

    def test_switch_only_vlan_on_non_uplink_trunk_is_never_removed(self):
        m = catalyst_sim.mib()
        m[f"{catalyst.snmp.VTP_VLANS}.2.1.4094"] = 1
        m[f"{catalyst.snmp.VTP_VLANS}.3.1.4094"] = 1
        bits = catalyst.bitmaps((1, 3, 4094))
        for k, c in enumerate(catalyst.TRUNK_VLANS):
            m[f"{TRUNK}.{c}.10103"] = bits[k]
        b = self.make(m)
        with self.assertLogs("dragoman.switch") as logs:
            self.assertIs(b.apply(config({3: {"trunk": (1, [3])}}, (1, 3, 4))), True)
        self.assertEqual(self.sw.sets, [])
        self.assertEqual(self.ports(b)[3], Port(native=1, tagged=frozenset({3, 4094})))
        self.assertIn("4094", "\n".join(logs.output))

    def test_trunk_with_switch_only_vlan_becomes_access_when_unifi_says_access(self):
        m = catalyst_sim.mib()
        m[f"{catalyst.snmp.VTP_VLANS}.2.1.4094"] = 1
        m[f"{catalyst.snmp.VTP_VLANS}.3.1.4094"] = 1
        bits = catalyst.bitmaps((1, 3, 4094))
        for k, c in enumerate(catalyst.TRUNK_VLANS):
            m[f"{TRUNK}.{c}.10103"] = bits[k]
        b = self.make(m)
        self.assertIs(b.apply(config({3: {"access": 4}}, (1, 3, 4))), True)
        self.assertEqual(self.ports(b)[3], Port(native=4))

    def test_name_and_state(self):
        b = self.make()
        self.assertIs(b.apply(config({5: {"access": 1, "name": "Printer", "status": "disabled"}})), True)
        self.assertEqual(self.sw.sets, [(f"{catalyst.ALIAS}.10105", b"Printer"), (f"{catalyst.ADMIN}.10105", 2)])

    def test_the_uplink_and_an_aggregation_keep_what_they_have(self):
        b = self.make()
        with self.assertLogs("dragoman.switch") as logs:
            self.assertIs(b.apply(config({1: {"trunk": (1, [3])}, 6: {"access": 4}})), True)
        self.assertEqual(self.sw.sets, [])
        self.assertIn("ports [6, 7] are in a link aggregation", "\n".join(logs.output))

    def test_a_channel_as_the_uplink(self):
        """Ports 6 and 7: one link is enough for changes to go on, none is not."""
        for down, result in ((("6",), True), (("6", "7"), False)):
            b = self.make(catalyst_sim.mib() | {f"{catalyst_sim.IF}.8.1010{n}": 2 for n in down}, SNMP_UPLINK="6")
            self.assertIs(b.apply(config({4: {"access": 4}})), result)
            self.assertEqual(len(self.sw.sets), int(result))

    def test_refusals(self):
        m = catalyst_sim.mib()
        other = {f"{catalyst.DESCR}.0": b"Cisco IOS Software, IOS-XE Software, Catalyst L3 Switch Software"}
        access = {k: v for k, v in m.items() if k != f"{TRUNK}.13.10101"} | {f"{TRUNK}.13.10101": 2, f"{TRUNK}.14.10101": 2, f"{ACCESS_VLAN}.10101": 1}
        four = {4: {"access": 4}}
        for change, tables, env, why in (
                ({1: {"status": "disabled"}}, m, {}, "turned off"), ({1: {"access": 4}}, m, {}, "untagged VLAN would change"),
                (four, m, {"CATALYST_PROTECT": "4"}, "CATALYST_PROTECT"), ({4: {"access": 30}}, m, {}, "do not exist"),
                ({4: {"access": 4}, 5: {"access": 4}}, m, {"CATALYST_MAX_PORTS": "1"}, "the limit is 1"),
                (four, m | other, {}, "does not say"), (four, m | {f"{catalyst.OBJECT}.0": "1.3.6.1.4.1.4526.1"}, {}, "does not say"),
                (four, m | {f"{catalyst_sim.IF}.8.10101": 2}, {}, "no link"),
                ({1: {"trunk": (1, [3])}}, access, {}, "would become a trunk")):
            with self.subTest(why):
                b = self.make(dict(tables), **env)
                with self.assertLogs("dragoman.switch") as logs, self.assertLogs("dragoman.snmp") as more:
                    self.assertIs(b.apply(config(change, (1, 3, 4, 30))), False)
                self.assertIn(why, "\n".join(logs.output + more.output))
                self.assertEqual(self.sw.sets, [])

    def test_what_does_not_take_is_put_back(self):
        """At every single write of a change, refused or silently ignored: the switch ends as it was."""
        change = {2: {"access": 1}, 3: {"access": 4, "name": "x"}, 4: {"trunk": (4, [3])}}
        b = self.make()
        self.assertIs(b.apply(config(change)), True)
        for o, v in list(dict.fromkeys(self.sw.sets)):
            for act in ("error", "ignore"):
                with self.subTest(o, act=act):
                    b = self.make(bad=lambda oid, val: act if (oid, val) == (o, v) else None)
                    before = dict(self.sw.m)
                    result = b.apply(config(change))
                    if result is True:      # not needed for the result, e.g. the native VLAN was that already
                        continue
                    self.assertIs(result, False)
                    self.assertEqual({k: x for k, x in self.sw.m.items() if before.get(k) != x}, {})

    def test_dry_run_and_hold(self):
        b = self.make(CATALYST_APPLY="0")
        with self.assertLogs("dragoman.snmp") as logs:
            self.assertIs(b.apply(config({4: {"access": 4}})), True)
        self.assertIn("would send: port 4: untagged VLAN 4", "\n".join(logs.output))
        b = self.make()
        b.first.adopted()
        self.assertNotEqual(b.apply(config({4: {"access": 4}})), True)
        self.assertEqual(self.sw.sets, [])

    def test_saving(self):
        b = self.make()
        with self.assertLogs("dragoman.snmp") as logs:
            self.assertIs(b.apply(config({4: {"access": 4}})), True)
        self.assertEqual(self.sw.saves, [])
        self.assertIn("write memory", "\n".join(logs.output))
        b = self.make(CATALYST_SAVE="1")
        self.assertIs(b.apply(config({4: {"access": 4}})), True)
        self.assertEqual([s[f"{ACCESS_VLAN}.10104"] for s in self.sw.saves], [4])

    # --- PoE ---
    def powered(self, **more):
        """The simulated switch with PoE, and a config that agrees with it."""
        env = {k: more.pop(k) for k in list(more) if k.isupper()}
        b = self.make(catalyst_sim.mib() | catalyst_sim.poe(), SNMP_POE="1", **env, **more)
        b.first.release()
        return b

    def lines(self, off=(5,), ports=None):
        return config(ports) + "".join(f"\nswitch.port.{n}.poe={'shutdown' if n in off else 'auto'}" for n in range(1, 6))

    def modes(self):
        return [self.sw.m[f"{catalyst.POWER}.1.{n + 2}"] for n in range(1, 6)]

    def test_poe_on_and_off(self):
        """A port goes back to the way it gave power before; nothing else is written."""
        b = self.powered()
        self.assertIs(b.apply(self.lines()), True)
        self.assertEqual(self.sw.sets, [])
        self.assertIs(b.apply(self.lines(off=(2, 4, 5))), True)
        self.assertEqual(self.sw.sets, [(f"{catalyst.POWER}.1.4", 4), (f"{catalyst.POWER}.1.6", 4)])
        b = catalyst.CatalystBackend(os.path.dirname(b.record))             # also after a restart of the agent
        self.assertIs(b.apply(self.lines(off=())), True)
        self.assertEqual(self.modes(), [1, 2, 1, 1, 1])

    def test_poe_the_agent_must_not_touch(self):
        b = self.powered()
        with self.assertLogs("dragoman.switch") as logs, self.assertLogs("dragoman.snmp") as more:
            self.assertIs(b.apply(self.lines(off=(1, 5))), False)           # the uplink
        self.assertIn("PoE would be switched off", "".join(logs.output + more.output))
        b = self.powered(CATALYST_PROTECT="4")
        self.assertIs(b.apply(self.lines(off=(4, 5))), False)
        self.assertEqual(self.sw.sets, [])
        b = self.powered()
        self.assertIs(b.apply(config()), True)                              # a config that says nothing about PoE
        b = self.make(catalyst_sim.mib() | catalyst_sim.poe(), SNMP_POE="0")
        self.assertIs(b.apply(self.lines(off=(4,))), True)
        self.assertEqual(self.sw.sets, [])

    def test_a_poe_change_that_does_not_take_is_put_back(self):
        for act in ("error", "ignore"):
            b = self.powered(bad=lambda o, v: act if o == f"{catalyst.POWER}.1.6" and v == 4 else None)
            self.assertIs(b.apply(self.lines(off=(2, 4, 5))), False)
            self.assertEqual(self.modes(), [1, 2, 1, 1, 4])

    def test_an_upgrade_does_not_switch_poe_on(self):
        """UniFi said "auto" for every port while PoE was only shown; port 5 is off on the switch."""
        b = self.make(catalyst_sim.mib() | catalyst_sim.poe())
        self.assertFalse(b.first.held)
        os.environ["SNMP_POE"] = "1"
        with self.assertLogs("dragoman.snmp") as logs:
            b = catalyst.CatalystBackend(os.path.dirname(b.record))
        self.assertIn("new for the controller: poe", "".join(logs.output))
        b.seeder = mock.Mock()
        b.seeder.seed.return_value = ([], [])
        self.assertNotEqual(b.apply(self.lines(off=())), True)
        self.assertEqual(self.sw.sets, [])
        seeded = b.seeder.seed.call_args[0][0]
        self.assertEqual((list(seeded), seeded[5]["poe"]), ([5], False))
        self.assertIs(b.apply(self.lines()), True)
        self.assertFalse(catalyst.CatalystBackend(os.path.dirname(b.record)).first.held)     # once

    def test_power_cycle(self):
        b = self.powered()
        b.power_cycle(2)
        self.assertEqual(self.sw.sets, [(f"{catalyst.POWER}.1.4", 4), (f"{catalyst.POWER}.1.4", 2)])
        self.assertNotIn("cycle", b._note)
        for port in (1, 5, 6, 40):                                          # the uplink, one that is off, one without PoE, none
            b.power_cycle(port)
        self.assertEqual(len(self.sw.sets), 2)
        for env in ({"CATALYST_PROTECT": "2"}, {"CATALYST_APPLY": "0"}):
            self.powered(**env).power_cycle(2)
            self.assertEqual(self.sw.sets, [])
        b = self.powered()
        b.first.adopted()
        b.power_cycle(2)
        self.assertEqual(self.sw.sets, [])

    def test_a_power_cycle_that_is_cut_off(self):
        """The agent stops while the port is off, or the switch does not take it back at first: the power still comes back."""
        b = self.powered()
        with mock.patch.object(catalyst.time, "sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.power_cycle(2)
        self.assertEqual(self.modes()[1], 4)
        for start in ("tick", "apply"):
            again = catalyst.CatalystBackend(os.path.dirname(b.record))
            again.tick() if start == "tick" else again.apply(self.lines())
            self.assertEqual(self.modes()[1], 2)
            self.assertNotIn("cycle", again._note)
            self.sw.m[f"{catalyst.POWER}.1.4"] = 4
            b._write_note(cycle={"2": 2})
        b = self.powered()
        self.sw.bad = lambda o, v: "error" if v == 2 else None
        b.power_cycle(2)
        self.assertEqual((self.modes()[1], b._note["cycle"]), (4, {"2": 2}))
        self.assertIsNone(b.apply(self.lines()))                            # nothing else until then
        self.sw.bad = lambda o, v: None
        b.tick()
        self.assertEqual(self.modes()[1], 2)

    def test_settings(self):
        base = {"DEVICE_BACKEND": "snmp", "DEVICE_MAC": "02:00:00:00:00:01", "INFORM_URL": "http://192.0.2.1:8080/inform", "SNMP_HOST": "192.0.2.2",
                "SNMP_COMMUNITY": "x"}
        for more, word in (({"CATALYST_APPLY": "1", "CATALYST_WRITE_COMMUNITY": "x"}, "without CATALYST_CONTROL"), ({"CATALYST_CONTROL": "1"}, "SNMP_UPLINK"),
                           ({"CATALYST_CONTROL": "1", "GS348T_CONTROL": "1", "SNMP_UPLINK": "1"}, "only one")):
            self.assertIn(word, "\n".join(settings.validate({**base, **more})[0]))

    def test_device_vlans_off(self):
        m = catalyst_sim.mib()
        # Add VLAN 4094 to VTP; Port 4: native 4094; Port 2: trunk native 4 tagged {3, 4094}; Port 3: trunk native 1 tagged {4094}
        m[f"{catalyst.snmp.VTP_VLANS}.2.1.4094"] = 1
        m[f"{catalyst.snmp.VTP_VLANS}.3.1.4094"] = 1
        m[f"{ACCESS_VLAN}.10104"] = 4094
        m.pop(f"{ACCESS_VLAN}.10102", None)
        m[f"{catalyst.VOICE_VLAN}.10102"] = 4096
        m[f"{TRUNK}.5.10102"], m[f"{TRUNK}.13.10102"], m[f"{TRUNK}.14.10102"] = 4, 1, 1
        for k, c in enumerate(catalyst.snmp.TRUNK_VLANS):
            m[f"{TRUNK}.{c}.10102"] = catalyst.bitmaps((3, 4, 4094))[k]
            m[f"{TRUNK}.{c}.10103"] = catalyst.bitmaps((1, 4094))[k]
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "hold"}):
            b = self.make(m, DEVICE_VLANS_OFF="4094")
            b.first.adopted()
            b.seeder = mock.Mock()
            b.seeder.seed.return_value = (["ports 2, 3"], [])
            # Port 3 has only 4094 tagged, so UniFi access port 1 matches it; port 4 has native 4094 so it is left alone;
            # port 2 has tagged 3 & 4094, which matches config() (native 4, tagged 3). Hold releases and Catalyst saves!
            self.assertIs(b.apply(config({3: {"access": 1}, 4: {"access": 1}})), True)
            self.assertFalse(b.first.held)
            self.assertEqual(self.sw.sets, [])
            self.assertTrue(os.path.exists(b.saved))
            # Even when UniFi sets port 2 to access in VLAN 4, 4094 is never removed from port 2, and ignored VLAN 4094 in UniFi is ignored
            self.assertIs(b.apply(config({2: {"access": 4}, 3: {"access": 1}, 4: {"access": 1}, 5: {"access": 4094}})), True)
            self.assertEqual(self.sw.sets, [(f"{TRUNK}.4.10102", catalyst.bitmaps((4,))[0])])
            self.assertEqual(self.ports(b)[4].native, 4094)
            self.assertEqual(self.ports(b)[2].tagged, frozenset({4094}))
            self.assertEqual(self.ports(b)[3].tagged, frozenset({4094}))


if __name__ == "__main__":
    unittest.main()

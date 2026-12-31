"""Changing an HPE Aruba Instant On 1930 (agent/aruba1930.py) against a simulated JL686A v3.0.0 (tests/aruba1930_sim.py)."""
import json
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401
import aruba1930 as a
import backend
import gs348t
import portcfg
import settings
import snmp
from tests import aruba1930_sim as sim


def make_cfg(vlans=(1, 10, 20, 70), ports=None, igmp=(1, 10, 20, 70), querier=(1, 10, 20, 70)):
    """Build a UniFi system_cfg matching the simulated JL686A baseline, with per-port overrides."""
    ports = ports or {}
    lines = []
    for k, v in enumerate(vlans, 1):
        lines += [f"switch.vlan.{k}.id={v}", f"switch.vlan.{k}.status=enabled", f"switch.vlan.{k}.mode=exclude",
                  f"switch.vlan.{k}.igmp_snooping={'true' if v in igmp else 'false'}",
                  f"switch.vlan.{k}.igmp_querier_status={'true' if v in querier else 'false'}"]
    for n in range(1, sim.PORTS + 1):
        ov = ports.get(n, {})
        native = ov.get("native", 70 if n == 35 else 1)
        default_tagged = {20, 70} if n == 25 else ({10, 20, 70} if n == 52 else set())
        tagged = ov.get("tagged", default_tagged)
        lines.append(f"switch.port.{n}.pvid={native if native is not None else 1}")
        for k, v in enumerate(vlans, 1):
            mode = "untagged" if v == native else "tagged" if v in tagged else "exclude"
            lines.append(f"switch.vlan.{k}.port.{n}.mode={mode}")
        if "name" in ov:
            lines.append(f"switch.port.{n}.name={ov['name']}")
        elif n == 1:
            lines.append("switch.port.1.name=Server")
        if ov.get("disabled"):
            lines.append(f"switch.port.{n}.status=disabled")
        if "poe" in ov:
            lines.append(f"switch.port.{n}.poe={ov['poe']}")
        if ov.get("loop"):
            lines.append(f"switch.port.{n}.keepalive=enabled")
        if "speed" in ov:
            mbps, full = ov["speed"]
            lines += [f"switch.port.{n}.autoneg=disabled", f"switch.port.{n}.speed={mbps}",
                      f"switch.port.{n}.duplex={'full' if full else 'disabled'}"]
    return "\n".join(lines)


class Aruba1930Test(unittest.TestCase):
    def make(self, data=None, bad=lambda o, v: None, **env):
        self.sw = sim.Switch(data, bad)
        self.addCleanup(self.sw.sock.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = d.name
        base_env = {
            "SNMP_HOST": "127.0.0.1", "SNMP_PORT": str(self.sw.port), "SNMP_COMMUNITY": "public",
            "SNMP_UPLINK": "52", "SNMP_POE": "1",
            "ARUBA1930_CONTROL": "1", "ARUBA1930_APPLY": "1", "ARUBA1930_WRITE_COMMUNITY": "write",
            "ARUBA1930_SAVE": "0", "ARUBA1930_MGMT_VLAN": "untagged",
        }
        for p in (mock.patch.dict(os.environ, {**base_env, **env}),
                  mock.patch.object(gs348t, "CONFIRM", 1.5),
                  mock.patch.object(a, "CYCLE", 0.05)):
            p.start()
            self.addCleanup(p.stop)
        b = a.Aruba1930Backend(d.name)
        b.tick()
        b.first.release()
        return b

    def test_stranger_gate(self):
        self.assertEqual(a.stranger("HPE Networking Instant On Switch 48p 1930 JL686A", snmp.ARUBA1930_OID), "")
        self.assertIn("Aruba Instant On 1930", a.stranger("GS348T", "1.3.6.1.4.1.4526.100.4.56"))
        self.assertIn("Aruba Instant On 1930", a.stranger("HPE 1920", snmp.ARUBA1930_OID))

    def test_read_poe_watts_and_ports_mapping(self):
        b = self.make()
        self.assertEqual(len(b.ports), 52)
        self.assertEqual(b.poe_budget(), 370)
        self.assertEqual(len(b.poe_ports()), 48)
        self.assertTrue(all(caps == (backend.POE_8023AF | backend.POE_8023AT) for caps in b.poe_ports().values()))
        self.assertNotIn(49, b.poe_ports())
        self.assertNotIn(52, b.poe_ports())
        st = b.poe_status()
        self.assertEqual(st[25]["poe_power"], "4.40")
        self.assertEqual(st[35]["poe_power"], "2.30")
        self.assertEqual(st[2]["poe_power"], "0.00")
        # Non-LAG ports report their own ifIndex, so lag must be empty.
        b.read_config()
        self.assertEqual(b._raw.lag, [])
        # Trailing TRK bits must stay untouched.
        self.assertEqual(b._raw.vlans[1][0] & sim.TRK_BITS, sim.TRK_BITS)

    def test_rename_disable_and_sfp_changes(self):
        b = self.make(ARUBA1930_PROTECT="1,3-49,51-52", ARUBA1930_MAX_PORTS="1")
        self.assertIs(b.apply(make_cfg(ports={2: {"name": "Lab Port", "disabled": True}})), True)
        self.assertEqual(self.sw.mib[f"{a.ALIAS}.2"], b"Lab Port")
        self.assertEqual(self.sw.mib[f"{a.ADMIN}.2"], 2)
        self.assertEqual(self.sw.saves, 0)   # ARUBA1930_SAVE=0

        # Revert port 2 and change SFP+ port 50
        self.assertIs(b.apply(make_cfg(ports={50: {"name": "Spare SFP", "tagged": {20}}})), True)
        self.assertEqual(self.sw.mib[f"{a.ALIAS}.2"], b"")
        self.assertEqual(self.sw.mib[f"{a.ADMIN}.2"], 1)
        self.assertEqual(self.sw.mib[f"{a.ALIAS}.50"], b"Spare SFP")
        self.assertIn(50, snmp.ports_in(self.sw.mib[f"{a.EGRESS}.20"]))
        self.assertNotIn(50, snmp.ports_in(self.sw.mib[f"{a.UNTAGGED}.20"]))
        self.assertEqual(self.sw.mib[f"{a.EGRESS}.1"][-3:], b"\x01\xff\xfe")

    def test_untagged_vlan_move_and_new_vlan_creation(self):
        b = self.make(ARUBA1930_PROTECT="1,3-49,51-52", ARUBA1930_MAX_PORTS="1")
        # Move port 2 to brand-new VLAN 30 (requires full RowStatus=4 PDU and never untagged in two VLANs at once)
        self.assertIs(b.apply(make_cfg(vlans=(1, 10, 20, 30, 70), ports={2: {"native": 30}})), True)
        self.assertEqual(self.sw.mib[f"{a.PVID}.2"], 30)
        self.assertIn(2, snmp.ports_in(self.sw.mib[f"{a.EGRESS}.30"]))
        self.assertIn(2, snmp.ports_in(self.sw.mib[f"{a.UNTAGGED}.30"]))
        self.assertNotIn(2, snmp.ports_in(self.sw.mib[f"{a.EGRESS}.1"]))
        self.assertNotIn(2, snmp.ports_in(self.sw.mib[f"{a.UNTAGGED}.1"]))
        # Move port 2 back to VLAN 1
        self.assertIs(b.apply(make_cfg(vlans=(1, 10, 20, 30, 70))), True)
        self.assertEqual(self.sw.mib[f"{a.PVID}.2"], 1)
        self.assertIn(2, snmp.ports_in(self.sw.mib[f"{a.UNTAGGED}.1"]))
        self.assertNotIn(2, snmp.ports_in(self.sw.mib[f"{a.UNTAGGED}.30"]))

    def test_poe_off_on_and_power_cycle_journal(self):
        b = self.make(ARUBA1930_PROTECT="1,3-49,51-52", ARUBA1930_MAX_PORTS="1")
        self.assertIn("poe", b.offers)
        self.assertIs(b.apply(make_cfg(ports={2: {"poe": "off"}})), True)
        self.assertEqual(self.sw.mib[f"{a.POWER}.1.2"], a.POE_OFF)
        self.assertIs(b.apply(make_cfg(ports={2: {"poe": "auto"}})), True)
        self.assertEqual(self.sw.mib[f"{a.POWER}.1.2"], a.POE_ON)

        # Power cycle works on unprotected PoE port 2
        b.power_cycle(2)
        self.assertEqual(self.sw.mib[f"{a.POWER}.1.2"], a.POE_ON)
        self.assertNotIn("cycle", b._note)

        # Power cycle refused on uplink, protected port, and non-PoE SFP+ port 50
        self.sw.sets.clear()
        for p in (52, 1, 50):
            b.power_cycle(p)
        self.assertEqual(self.sw.sets, [])

        # Crash recovery: journal left with port 2 restores PoE on next tick/unsettled()
        b._write_note(cycle={"2": a.POE_ON})
        self.sw.mib[f"{a.POWER}.1.2"] = a.POE_OFF
        self.assertFalse(b.unsettled())
        self.assertEqual(self.sw.mib[f"{a.POWER}.1.2"], a.POE_ON)
        self.assertNotIn("cycle", b._note)

    def test_hold_if_new_on_upgrade(self):
        """An upgrade that newly detects loop-protection, igmp-snooping, or port-speed holds the config."""
        b = self.make(SNMP_POE="0")
        self.assertNotIn("poe", b.offers)
        # Upgrade: turn SNMP_POE=1 on same state_dir -> must hold next config
        with mock.patch.dict(os.environ, {
            "SNMP_HOST": "127.0.0.1", "SNMP_PORT": str(self.sw.port), "SNMP_COMMUNITY": "public",
            "SNMP_UPLINK": "52", "SNMP_POE": "1",
            "ARUBA1930_CONTROL": "1", "ARUBA1930_APPLY": "1", "ARUBA1930_WRITE_COMMUNITY": "write",
        }):
            b2 = a.Aruba1930Backend(self.state)
        self.assertTrue(b2.first.held)

        # Simulate upgrading from PR #241 (only poe recorded; loop-protection, igmp-snooping, port-speed unseen).
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        with open(os.path.join(d.name, "aruba1930-note.json"), "w") as fh:
            json.dump({"offers": ["device-ssh", "overheating", "poe", "vlan-access", "vlan-tagging"]}, fh)
        with mock.patch.dict(os.environ, {
            "SNMP_HOST": "127.0.0.1", "SNMP_PORT": str(self.sw.port), "SNMP_COMMUNITY": "public",
            "SNMP_UPLINK": "52", "SNMP_POE": "1",
            "ARUBA1930_CONTROL": "1", "ARUBA1930_APPLY": "1", "ARUBA1930_WRITE_COMMUNITY": "write",
        }):
            b3 = a.Aruba1930Backend(d.name)
            b3.first.release()
            self.assertFalse(b3.first.held)   # not detected yet in __init__
            b3.tick()                         # read_state() detects them and triggers hold
            self.assertTrue(b3.first.held)
            self.assertTrue({"loop-protection", "igmp-snooping", "port-speed"} <= b3.offers)

        # Plain restart on the same state_dir with nothing new must NOT re-hold and must still apply changes.
        with mock.patch.dict(os.environ, {
            "SNMP_HOST": "127.0.0.1", "SNMP_PORT": str(self.sw.port), "SNMP_COMMUNITY": "public",
            "SNMP_UPLINK": "52", "SNMP_POE": "1",
            "ARUBA1930_CONTROL": "1", "ARUBA1930_APPLY": "1", "ARUBA1930_WRITE_COMMUNITY": "write",
            "ARUBA1930_PROTECT": "1,52", "ARUBA1930_MGMT_VLAN": "untagged",
        }):
            b4 = a.Aruba1930Backend(d.name)
            b4.first.release()
            b4.tick()
            self.assertFalse(b4.first.held)
            self.assertIs(b4.apply(make_cfg(ports={2: {"name": "AfterRestart"}})), True)
            self.assertEqual(self.sw.mib[f"{a.ALIAS}.2"], b"AfterRestart")

    def test_refusals(self):
        b = self.make(ARUBA1930_PROTECT="1,3-49,51-52", ARUBA1930_MAX_PORTS="1", ARUBA1930_MGMT_VLAN="")
        self.assertIs(b.apply(make_cfg(ports={1: {"name": "Nope"}})), False)              # protected
        self.assertIs(b.apply(make_cfg(ports={52: {"disabled": True}})), False)           # uplink off
        self.assertIs(b.apply(make_cfg(ports={52: {"native": 10}})), False)               # uplink native change
        self.assertIs(b.apply(make_cfg(ports={52: {"tagged": {10, 20}}})), False)         # mgmt VLAN unset -> lost tagged 70
        self.assertIs(b.apply(make_cfg(ports={2: {"native": 20}, 50: {"native": 20}})), False)  # > MAX_PORTS=1
        self.assertEqual(self.sw.sets, [])

        # Stranger switch refused
        self.sw.mib[f"{a.OBJECT}.0"] = "1.3.6.1.4.1.4526.100.4.56"
        self.assertIs(b.apply(make_cfg(ports={2: {"name": "ShouldFail"}})), False)
        self.assertEqual(self.sw.sets, [])

    def test_refuses_uplink_poe_off_and_lag_member(self):
        b = self.make(sim.mib(extra_lag=(2,)), ARUBA1930_PROTECT="1,3-49,51-52")
        self.assertIs(b.apply(make_cfg(ports={2: {"name": "Lag"}})), False)
        self.assertEqual(self.sw.sets, [])

    def test_rollback_on_write_failure_and_never_saves(self):
        def fail_alias(o, v):
            return 5 if o == f"{a.ALIAS}.2" and v == b"Bad" else None

        b = self.make(bad=fail_alias, ARUBA1930_SAVE="1", ARUBA1930_PROTECT="1,3-49,51-52")
        self.assertIs(b.apply(make_cfg(vlans=(1, 10, 20, 30, 70), ports={2: {"native": 30, "name": "Bad"}})), False)
        self.assertEqual(self.sw.saves, 0)
        self.assertEqual(self.sw.mib[f"{a.PVID}.2"], 1)
        self.assertNotIn(f"{a.ROW}.30", self.sw.mib)
        self.assertIn(2, snmp.ports_in(self.sw.mib[f"{a.UNTAGGED}.1"]))

    def test_save_enabled_uses_rlcopy_and_creates_marker(self):
        b = self.make(ARUBA1930_SAVE="1", ARUBA1930_PROTECT="1,3-49,51-52")
        self.assertIs(b.apply(make_cfg(ports={2: {"name": "Saved"}})), True)
        self.assertEqual(self.sw.saves, 1)
        self.assertEqual(self.sw.copy_rows, ["7"])
        self.assertTrue(os.path.exists(b.saved))

    def test_environment_and_hardware_alerts(self):
        b = self.make()
        env = b.environment()
        self.assertEqual((env["has_temperature"], env["general_temperature"], env["overheating"], env["has_fan"],
                          env["fan_level"]), (True, 73, False, True, None))
        self.assertIn("overheating", b.offers)
        self.assertTrue(b.capabilities()["sys_error_caps"] & 2)   # SYSERR_OVERHEATING

        # Overheating triggers when a sensor reaches its rlEnvPhySensorMaxValue limit (108 C for PP).
        self.sw.mib[f"{a.SENSOR_VALUE}.68420482"] = 108
        self.sw.mib[f"{a.FAN_TEMP}.1"] = 108
        b._read_t = 0
        b.tick()
        self.assertTrue(b.environment()["overheating"])
        self.assertEqual(b.environment()["general_temperature"], 108)

        # Fan/PSU fault warnings are logged once on change and cleared when normal again.
        self.sw.mib[f"{a.FAN_STATE}.67109249"] = 3   # critical
        self.sw.mib[f"{a.PSU_STATE}.67109185"] = 6   # notFunctioning
        with self.assertLogs("dragoman.snmp", level="INFO") as logs:
            b._read_t = 0
            b.tick()
            b._read_t = 0
            b.tick()
        warnings = [line for line in logs.output if "WARNING:" in line and "hardware:" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("fan1_unit1: critical", warnings[0])
        self.assertIn("ps1_unit1: notFunctioning", warnings[0])
        self.sw.mib[f"{a.FAN_STATE}.67109249"] = 1
        self.sw.mib[f"{a.PSU_STATE}.67109185"] = 1
        with self.assertLogs("dragoman.snmp", level="INFO") as logs:
            b._read_t = 0
            b.tick()
        self.assertTrue(any("normal again" in line for line in logs.output))

        # Model without rlEnv rows reports no temperature/fan and does not advertise overheating.
        b2 = self.make(sim.mib(env=False))
        env2 = b2.environment()
        self.assertEqual((env2["has_temperature"], env2["has_fan"], env2["overheating"], env2["general_temperature"]),
                         (False, False, False, None))
        self.assertNotIn("overheating", b2.offers)

        # Fanless model (all fan rows notPresent=5) omits has_fan.
        b3 = self.make(sim.mib(fan_state=5))
        self.assertFalse(b3.environment()["has_fan"])

    def test_read_config_wraps_malformed_table_and_undoes_push(self):
        """@snmp.in_time on read_config() turns a malformed table in Raw into SnmpError so push() runs its undo."""
        b = self.make(ARUBA1930_PROTECT="1,3-49,51-52")
        real_walk = b.client.walk
        egress_after_set = [0]

        def corrupt_on_readback(col, *args, **kwargs):
            if col == a.EGRESS and self.sw.mib[f"{a.ALIAS}.2"] == b"Oops":
                egress_after_set[0] += 1
                # First EGRESS walk is inside SnmpBackend.read_config(); second is inside Aruba1930's Raw().
                if egress_after_set[0] == 2:
                    return {"1": 123}   # wrong type: TypeError in Raw() without @snmp.in_time on Aruba1930Backend.read_config
            return real_walk(col, *args, **kwargs)

        with mock.patch.object(gs348t, "CONFIRM", 0), mock.patch.object(b.client, "walk", side_effect=corrupt_on_readback):
            self.assertIs(b.apply(make_cfg(ports={2: {"name": "Oops"}})), False)
        self.assertGreaterEqual(egress_after_set[0], 2)
        self.assertEqual(self.sw.mib[f"{a.ALIAS}.2"], b"")

        # Direct read_config() raises SnmpError (not TypeError) when Raw() gets a malformed table.
        seen = [0]

        def bad_raw_egress(col, *args, **kwargs):
            if col == a.EGRESS:
                seen[0] += 1
                if seen[0] == 2:
                    return {"1": 123}
            return real_walk(col, *args, **kwargs)

        with mock.patch.object(b.client, "walk", side_effect=bad_raw_egress):
            with self.assertRaises(snmp.SnmpError):
                b.read_config()

    def test_read_env_uses_extra_and_shares_deadline(self):
        """Unanswered rlEnv tables do not fail read_state(), and read_env runs under read_state()'s deadline."""
        b = self.make()
        b._answered = {c for c in b._answered if not c.startswith(a.ENV)}
        b._has_temp = False
        seen_ends = []
        real_extra = b._extra

        def silent_env(col):
            if col.startswith(a.ENV):
                seen_ends.append(b.client.end)
                with mock.patch.object(b.client, "walk", side_effect=ConnectionError("no SNMP answer")):
                    return real_extra(col)
            return real_extra(col)

        with mock.patch.object(b, "_extra", side_effect=silent_env):
            rows, _, _, env = b.read_state()
        self.assertEqual(len(rows), 52)
        self.assertEqual(env, {})
        self.assertNotIn("overheating", b.offers)
        self.assertTrue(seen_ends and all(e is not None for e in seen_ends))
        # Silent tables are remembered and not re-walked until EXTRA_RETRY elapses.
        self.assertIn(a.SENSOR_TYPE, b._silent)
        self.assertIn(a.FAN_TEMP, b._silent)
        self.assertNotIn(a.SENSOR_VALUE, b._silent)  # skipped when SENSOR_TYPE is empty

        # A read_env table taking longer than the shared deadline stops within READ_TIME.
        b2 = self.make()
        real_walk = b2.client.walk

        def slow_env(col, *args, **kwargs):
            if col == a.FAN_TEMP:
                b2.client.end = 1
            return real_walk(col, *args, **kwargs)

        with mock.patch.object(b2.client, "walk", side_effect=slow_env):
            with self.assertRaisesRegex(TimeoutError, "longer than"):
                b2.read_state()
        self.assertIsNone(b2.client.end)

    def test_cpu_utilization_and_loop_protection(self):
        b = self.make(ARUBA1930_PROTECT="1,52")
        self.assertEqual(b.system()["cpu"], "11")
        # 101 means "not measured" -> omitted
        self.sw.mib[f"{a.CPU_1M}.0"] = 101
        b._read_t = 0
        b.tick()
        self.assertNotIn("cpu", b.system())

        # Loop detection warning fires once on change and clears when inactive again.
        self.sw.mib[f"{a.LBD_OPER}.2"] = 3   # loopDetected
        with self.assertLogs("dragoman.snmp", level="INFO") as logs:
            b._read_t = 0
            b.tick()
            b._read_t = 0
            b.tick()
        warns = [ln for ln in logs.output if "loop detected" in ln]
        self.assertEqual(len(warns), 1)
        self.assertIn("[2]", warns[0])
        self.sw.mib[f"{a.LBD_OPER}.2"] = 1
        with self.assertLogs("dragoman.snmp", level="INFO") as logs:
            b._read_t = 0
            b.tick()
        self.assertTrue(any("loop protection cleared" in ln for ln in logs.output))

        # Enable and disable per-port loop protection on port 2; refuse on protected port 1.
        self.assertIs(b.apply(make_cfg(ports={2: {"loop": True}})), True)
        self.assertEqual(self.sw.mib[f"{a.LBD_ADMIN}.2"], 1)
        self.assertIn("loop-protection", b.offers)
        caps = b.capabilities()
        self.assertTrue(caps["switch_caps"]["feature_caps"] & 1048576)   # SW_KEEPALIVE_LOOP_PROTECTION
        self.assertTrue(caps["sys_error_caps"] & 2)                      # SYSERR_OVERHEATING
        self.assertIs(b.apply(make_cfg()), True)
        self.assertEqual(self.sw.mib[f"{a.LBD_ADMIN}.2"], 2)
        self.sw.sets.clear()
        self.assertIs(b.apply(make_cfg(ports={1: {"loop": True}})), False)
        self.assertEqual(self.sw.sets, [])

    def test_port_speed_and_duplex(self):
        b = self.make(ARUBA1930_PROTECT="1,52")
        # Force 100M full on port 2 -> separate SETs (autoneg=2, speed=100, duplex=3)
        self.assertIs(b.apply(make_cfg(ports={2: {"speed": (100, True)}})), True)
        self.assertEqual((self.sw.mib[f"{a.SW_AUTONEG}.2"], self.sw.mib[f"{a.SW_SPEED}.2"],
                          self.sw.mib[f"{a.SW_DUPLEX}.2"]), (2, 100, 3))
        # SFP+ port 52 keeps its native autoneg=2, speed=0 untouched (treated as auto/None)
        self.assertEqual((self.sw.mib[f"{a.SW_AUTONEG}.52"], self.sw.mib[f"{a.SW_SPEED}.52"]), (2, 0))
        # Switch to 100M half
        self.assertIs(b.apply(make_cfg(ports={2: {"speed": (100, False)}})), True)
        self.assertEqual(self.sw.mib[f"{a.SW_DUPLEX}.2"], 2)
        # Restore to auto
        self.assertIs(b.apply(make_cfg()), True)
        self.assertEqual((self.sw.mib[f"{a.SW_AUTONEG}.2"], self.sw.mib[f"{a.SW_SPEED}.2"],
                          self.sw.mib[f"{a.SW_DUPLEX}.2"]), (1, 0, 3))
        # Refuse forced speed on protected copper port 1
        self.sw.sets.clear()
        self.assertIs(b.apply(make_cfg(ports={1: {"speed": (100, True)}})), False)
        self.assertEqual(self.sw.sets, [])

        # SFP+ cages (50, uplink 52) and any port reading auto=2, speed=0 (e.g. a 1G SFP module) stay untouched.
        data_1g_sfp = sim.mib()
        data_1g_sfp[f"{snmp.IFX}.15.49"] = 1000   # 1G module in SFP+ cage 49 (numeric name, < 10G)
        b_sfp = self.make(data_1g_sfp, ARUBA1930_PROTECT="1,52")
        b_sfp.read_config()
        self.assertNotIn(49, b_sfp._raw.speed)
        self.assertNotIn(50, b_sfp._raw.speed)
        self.assertNotIn(52, b_sfp._raw.speed)
        self.assertIn(2, b_sfp._raw.speed)
        for sfp in (49, 50, 52):
            self.sw.sets.clear()
            self.assertIs(b_sfp.apply(make_cfg(ports={sfp: {"speed": (1000, True)}})), True)
            self.assertEqual(self.sw.sets, [])
            self.assertEqual((self.sw.mib[f"{a.SW_AUTONEG}.{sfp}"], self.sw.mib[f"{a.SW_SPEED}.{sfp}"]), (2, 0))
            self.assertIs(b_sfp.apply(make_cfg()), True)
            self.assertEqual((self.sw.mib[f"{a.SW_AUTONEG}.{sfp}"], self.sw.mib[f"{a.SW_SPEED}.{sfp}"]), (2, 0))

    def test_undo_of_a_speed_change_that_stops_halfway(self):
        def port():
            return tuple(self.sw.mib[f"{column}.2"] for column in (a.SW_AUTONEG, a.SW_SPEED, a.SW_DUPLEX))
        forced = make_cfg(ports={2: {"speed": (100, True)}})
        # Auto-negotiation is off already when the speed or the duplex is refused.
        for column, refused in ((a.SW_SPEED, 100), (a.SW_DUPLEX, 2)):
            b = self.make(bad=lambda o, v, c=column, r=refused: 10 if (o, v) == (f"{c}.2", r) else None)
            self.assertIs(b.apply(make_cfg(ports={2: {"speed": (100, column == a.SW_SPEED)}})), False)
            self.assertEqual(port(), (1, 0, 3))
        # Back to auto: the speed is cleared already when auto-negotiation is refused.
        refuse = []
        b = self.make(bad=lambda o, v: 10 if refuse and (o, v) == (f"{a.SW_AUTONEG}.2", 1) else None)
        self.assertIs(b.apply(forced), True)
        refuse.append(True)
        self.assertIs(b.apply(make_cfg()), False)
        self.assertEqual(port(), (2, 100, 3))

    def test_igmp_snooping_and_querier_sync(self):
        b = self.make(ARUBA1930_PROTECT="1,52")
        self.assertIn("igmp-snooping", b.offers)
        self.assertTrue(b.capabilities()["switch_caps"]["feature_caps"] & 256)   # SW_IGMP_SNOOPING
        # Cached system_cfg without igmp_snooping keys must leave switch IGMP state untouched.
        stale_cfg = "\n".join(ln for ln in make_cfg().split("\n") if "igmp_snooping" not in ln)
        self.sw.sets.clear()
        self.assertIs(b.apply(stale_cfg), True)
        self.assertEqual(self.sw.sets, [])
        # Turn IGMP snooping off on VLAN 20; querier rows stay untouched.
        self.assertIs(b.apply(make_cfg(igmp=(1, 10, 70), querier=())), True)
        self.assertEqual(self.sw.mib[f"{a.IGMP_ENABLE}.0"], 1)
        self.assertEqual(self.sw.mib[f"{a.IGMP_VLAN_ENABLE}.20"], 2)
        self.assertEqual(self.sw.mib[f"{a.IGMP_QUERIER_GLOBAL}.0"], 1)
        self.assertEqual(self.sw.mib[f"{a.IGMP_QUERIER_VLAN}.20"], 1)
        # Turn IGMP snooping off globally
        self.assertIs(b.apply(make_cfg(igmp=(), querier=())), True)
        self.assertEqual(self.sw.mib[f"{a.IGMP_ENABLE}.0"], 2)
        # Restore
        self.assertIs(b.apply(make_cfg()), True)
        self.assertEqual(self.sw.mib[f"{a.IGMP_ENABLE}.0"], 1)
        self.assertEqual(self.sw.mib[f"{a.IGMP_VLAN_ENABLE}.20"], 1)

    def test_get_oids_raises_on_no_answer_and_respects_deadline(self):
        """Lost answers must raise ConnectionError (not read as snooping off) and respect client.end."""
        b = self.make()
        # No answer -> ConnectionError (not {})
        sock = mock.Mock()
        sock.recvfrom.side_effect = TimeoutError()
        b.client._sock, b.client._peer = sock, ("127.0.0.1", self.sw.port)
        with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=1):
            with self.assertRaises(ConnectionError):
                a.get_oids(b.client, [f"{a.IGMP_ENABLE}.0"])
        # Unrelated sender packet is ignored until timeout -> ConnectionError
        sock = mock.Mock()
        sock.recvfrom.return_value = (b"junk", ("192.0.2.99", 161))
        b.client._sock, b.client._peer = sock, ("127.0.0.1", self.sw.port)
        with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=1):
            with self.assertRaises(ConnectionError):
                a.get_oids(b.client, [f"{a.IGMP_ENABLE}.0"])
        # Past client.end -> TimeoutError immediately
        b.client.end = 1
        try:
            with self.assertRaisesRegex(TimeoutError, "longer than"):
                a.get_oids(b.client, [f"{a.IGMP_ENABLE}.0"])
        finally:
            b.client.end = None

    def test_settings_validation(self):
        base = {"DEVICE_MAC": "74:83:c2:00:00:31", "DEVICE_BACKEND": "snmp", "SNMP_HOST": "192.0.2.10",
                "SNMP_COMMUNITY": "ro", "SNMP_UPLINK": "52"}
        self.assertEqual(settings.validate(dict(base, ARUBA1930_CONTROL="1", ARUBA1930_APPLY="1",
                                                ARUBA1930_WRITE_COMMUNITY="rw", ARUBA1930_PROTECT="1,3,5,52",
                                                ARUBA1930_MGMT_VLAN="untagged")), ([], []))
        self.assertTrue(settings.validate(dict(base, ARUBA1930_APPLY="1"))[0])
        self.assertTrue(settings.validate(dict(base, ARUBA1930_CONTROL="1", ARUBA1930_APPLY="1"))[0])
        self.assertTrue(settings.validate(dict(base, ARUBA1930_CONTROL="1", GS348T_CONTROL="1"))[0])
        self.assertTrue(settings.validate(dict(base, ARUBA1930_CONTROL="1", CATALYST_CONTROL="1"))[0])
        no_up = {k: v for k, v in base.items() if k != "SNMP_UPLINK"}
        self.assertTrue(settings.validate(dict(no_up, ARUBA1930_CONTROL="1"))[0])


if __name__ == "__main__":
    unittest.main()

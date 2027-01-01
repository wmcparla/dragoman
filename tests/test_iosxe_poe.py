"""A virtual IOS XE access switch. No network, credentials or live PD needed."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401
import iosxe_poe
import lifecycle
import snmp

PIN = "SHA256:" + "A" * 43
ENV = dict(SNMP_HOST="192.0.2.7", SNMP_PORTS="102,106,107", SNMP_UPLINK="3", SNMP_COMMUNITY="reader",
           SNMP_POE="1", IOSXE_POE_CONTROL="1", IOSXE_POE_APPLY="1", IOSXE_POE_MEMBER="3", IOSXE_POE_PORTS="1,2",
           IOSXE_POE_USER="test", IOSXE_POE_PASSWORD="mock", IOSXE_POE_HOST_KEY=PIN, IOSXE_POE_ACTIONS="both")

ON = "switch.port.1.poe=auto\nswitch.port.2.poe=auto\nswitch.port.3.poe=auto"
OFF = ON.replace(".1.poe=auto", ".1.poe=shutdown")
NAME = "GigabitEthernet3/0/1"


def cycle():
    return {"_type": "cmd", "cmd": "power-cycle", "port": 1, "_id": "1" * 24, "time": round(time.time() * 1000)}


class Switch:
    """Read-only SNMP walks and an independent management channel. None of the three
    index spaces uses the front panel number. Even the PoE rows are out of order."""

    end = None

    def __init__(self, ports=None):
        self.writes, self.down, self.repower = [], False, True
        self.columns = {k: {} for k in (*snmp.PORT_COLUMNS.values(), *snmp.POE_COLUMNS.values(), snmp.ALIAS)}
        self.keys = {}
        for n, idx, row in ports or ((1, "102", "1.8"), (2, "106", "1.3"), (3, "107", "1.5")):
            name = f"GigabitEthernet3/0/{n}"
            self.keys[name] = row
            for k, v in dict(name=f"Gi3/0/{n}".encode(), descr=name.encode(), type=6, admin=1, oper=1).items():
                self.columns[snmp.PORT_COLUMNS[k]][idx] = v
            self.poe("entity")[row] = n + 400
            self.columns[snmp.ALIAS][f"{n + 400}.0"] = snmp.read_tlv(snmp.ber_oid(f"{snmp.IF}.1.{idx}"), 0)[1]
            self.mode(name, "auto")

    def poe(self, k):
        return self.columns[snmp.POE_COLUMNS[k]]

    def mode(self, name, mode):
        enabled = mode == "auto"
        delivery = 3 if self.repower else 2
        row = self.keys[name]
        self.poe("admin")[row] = 1 if enabled else 2
        self.poe("enable")[row] = 1 if enabled else 4
        self.poe("detect")[row] = delivery if enabled else 1
        self.poe("drawn")[row] = 6700 if enabled and self.repower else 0

    def walk(self, oid, cut=False):
        if self.down:
            raise TimeoutError
        return self.columns.get(oid, {}).copy()

    def read(self, name):
        if self.down:
            raise ConnectionError
        return "auto" if self.poe("enable")[self.keys[name]] == 1 else "off"

    def set_mode(self, name, expected, desired, before_write=None, *, guard=None):
        if guard:
            guard()
        if self.read(name) != expected:
            raise iosxe_poe.PowerError("stale precondition")
        if before_write:
            before_write()
        self.writes.append((name, expected, desired))
        self.mode(name, desired)


class PowerTest(unittest.TestCase):
    def setUp(self):
        self.sw = Switch()
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.cli = self.patch("iosxe_poe.PowerCLI", return_value=self.sw)
        self.sleep = self.patch("iosxe_poe.time.sleep")
        self.patch("iosxe_poe.log")
        self.b = self.make()

    def patch(self, *args, **kwargs):
        p = mock.patch(*args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def make(self, **env):
        with mock.patch.dict(os.environ, {**ENV, **env}, clear=True):
            b = iosxe_poe.IosXePoeBackend(self.state.name)
        b.client = self.sw
        return b

    def test_echo_and_one_explicit_change_only(self):
        self.cli.assert_called_once_with(ENV["SNMP_HOST"], "test", "mock", self.b.pins, PIN)
        self.assertTrue(self.b.skip_saved_config)
        self.assertEqual(self.b.offers, {"device-ssh", "poe"})
        self.b.tick()
        self.assertEqual(self.b.poe_status()[1]["poe_power"], "6.70")
        self.assertIs(self.b.apply(ON), True)
        self.assertIs(self.b.apply(ON + "\nswitch.port.1.pvid=77"), True)
        self.assertFalse(self.sw.writes)
        self.assertIs(self.b.apply(OFF), True)
        self.assertIs(self.b.apply(OFF), True)
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off")])
        self.b.tick()
        self.assertEqual(self.b.poe_status()[1]["poe_mode"], "off")
        self.assertIs(self.b.apply(ON), True)
        self.assertEqual(self.sw.writes[-1], (NAME, "off", "auto"))

    def test_no_implicit_auto_or_saved_replay_even_with_first_push_apply(self):
        self.sw.mode(NAME, "off")
        b = self.make(FIRST_PUSH="apply")
        self.assertEqual(b.apply(ON), lifecycle.HELD)
        b.command(cycle())
        self.assertIs(b.apply(OFF), True)
        self.assertIs(b.apply(OFF.split("\n", 1)[1]), False)
        self.assertEqual(b.apply(ON), lifecycle.HELD)
        self.assertIs(b.apply(OFF), True)
        b.forgotten()
        b.adopted()
        self.assertEqual(b.apply(ON), lifecycle.HELD)
        self.assertFalse(self.sw.writes)

    def test_dry_run_has_no_ssh_or_writes(self):
        self.cli.reset_mock()
        b = self.make(IOSXE_POE_APPLY="0", IOSXE_POE_USER="", IOSXE_POE_PASSWORD="", IOSXE_POE_HOST_KEY="")
        self.assertIs(b.apply(ON), True)
        b.command(cycle())
        self.assertIs(b.apply(OFF), True)
        self.cli.assert_not_called()
        self.assertFalse(self.sw.writes)

    def test_mode_and_cycle_are_independent_permissions(self):
        for action in ("mode", "cycle"):
            b = self.make(IOSXE_POE_ACTIONS=action)
            self.assertIs(b.apply(ON), True)
            if action == "mode":
                b.command(cycle())
                self.assertFalse(self.sw.writes)
                self.assertTrue(b.apply(OFF))
                self.assertTrue(b.apply(ON))
            else:
                self.assertIs(b.apply(OFF), False)
                self.assertIs(b.apply(ON), True)
                b.command(cycle())
            self.assertEqual(self.sw.writes, [(NAME, "auto", "off"), (NAME, "off", "auto")])
            self.sw.writes.clear()

    def test_unsafe_settings(self):
        for bad in (dict(IOSXE_POE_CONTROL="0"), dict(SNMP_POE="0"), dict(SNMP_PORTS="auto"), dict(IOSXE_POE_ACTIONS=""),
                    dict(SNMP_PORTS="102,102,107"), dict(SNMP_PORTS="2147483648,106,107"),
                    dict(SNMP_UPLINK="0"), dict(SNMP_UPLINK="1"), dict(SNMP_UPLINK="-1"),
                    dict(IOSXE_POE_MEMBER=""), dict(IOSXE_POE_PORTS="1-2"), dict(IOSXE_POE_PORTS="1,1"),
                    dict(IOSXE_POE_PORTS="49"), dict(IOSXE_POE_PORTS="")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.make(**bad)

    def test_refuse_duplicates_ambiguous_modes_multiple_ports_and_uplink(self):
        for text in (OFF + "\nswitch.port.1.poe=auto", OFF.replace("shutdown", "passthrough"),
                     OFF.replace("shutdown", "off"), OFF.replace(".1.", ".01."), ON.replace("auto", "shutdown"),
                     ON.replace(".3.poe=auto", ".3.poe=shutdown"), OFF + "\nswitch.port.2.poe"):
            with self.subTest(text=text):
                self.assertIs(self.b.apply(ON), True)
                self.assertIs(self.b.apply(text), False)
                self.assertIsNot(self.b.apply(text), True)
        self.assertFalse(self.sw.writes)

    def test_no_guessing_ifname_ifindex_pse_or_physical_port(self):
        for oid, k, value in ((snmp.PORT_COLUMNS["name"], "102", b"Gi3/1/1"),
                              (snmp.PORT_COLUMNS["descr"], "102", b"GigabitEthernet4/0/1"),
                              (snmp.PORT_COLUMNS["name"], "109", b"Gi3/0/1"),
                              (snmp.PORT_COLUMNS["admin"], "102", 2),
                              (snmp.ALIAS, "401.0", None),
                              (snmp.ALIAS, "999.0", self.sw.columns[snmp.ALIAS]["401.0"]),
                              (snmp.POE_COLUMNS["entity"], "1.4", 401),
                              (snmp.POE_COLUMNS["enable"], "1.8", 3),
                              (snmp.POE_COLUMNS["detect"], "1.8", 4)):
            with self.subTest(oid=oid, k=k), mock.patch.dict(self.sw.columns[oid]):
                self.assertIs(self.b.apply(ON), True)
                if value is None:
                    del self.sw.columns[oid][k]
                else:
                    self.sw.columns[oid][k] = value
                self.b.command(cycle())
                self.assertIs(self.b.apply(OFF), False)
        self.assertFalse(self.sw.writes)

    def test_no_drift_repair_stale_writes_or_retry_after_uncertain_outcome(self):
        self.assertIs(self.b.apply(ON), True)
        self.sw.mode(NAME, "off")
        self.b.tick()
        self.assertIs(self.b.apply(ON), False)
        self.assertIs(self.b.apply(OFF), True)
        self.sw.down = True
        self.assertIs(self.b.apply(ON), False)
        self.sw.down = False
        self.assertEqual(self.b.apply(ON), lifecycle.HELD)
        self.assertFalse(self.sw.writes)
        self.assertIs(self.b.apply(OFF), True)
        with mock.patch.object(self.sw, "set_mode", side_effect=TimeoutError) as attempt:
            self.assertIs(self.b.apply(ON), False)
            self.assertEqual(self.b.apply(ON), lifecycle.HELD)
            self.assertEqual(attempt.call_count, 1)

    def test_cycle_needs_a_live_baseline_valid_single_target_and_delivery(self):
        self.b.command(cycle())
        self.assertIs(self.b.apply(ON), True)
        self.b.command({"cmd": "power-cycle", "port": 1})
        self.b.command({"cmd": "power-cycle", "port": 1, "_id": "1" * 24})
        self.b.command({"cmd": "power-cycle", "port": 1, "time": round(time.time() * 1000)})
        for fields in (dict(port=True), dict(port="01"), dict(port="1.0"), dict(port=1.5), dict(port=0),
                       dict(port=[1]), dict(port=3), dict(port_idx=1), dict(unit_id=3), dict(ports=[1, 2])):
            self.b.command(cycle() | fields)
        self.sw.poe("detect")["1.8"] = 2
        self.b.command(cycle())
        self.assertFalse(self.sw.writes)

    def test_cycle_is_one_shot_across_restarts(self):
        self.assertIs(self.b.apply(ON), True)
        cmd = cycle()
        cmd["port_idx"] = str(cmd.pop("port"))
        self.b.command(cmd)
        self.sleep.assert_called_once_with(iosxe_poe.CYCLE)
        self.assertIsNone(self.b._pending())
        b = self.make()
        self.assertIs(b.apply(ON), True)
        b.command(cycle() | {"_id": "2" * 24})
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off"), (NAME, "off", "auto")])

    def test_command_metadata_age_and_replayed_id(self):
        self.assertIs(self.b.apply(ON), True)
        clock = self.patch("iosxe_poe.time.time", return_value=1900000000)
        envelope = dict(device_id="0" * 24, _id="1" * 24, time=1900000000000, server_time_in_utc="1900000000000")
        self.b.command(cycle() | envelope | {"time": 1899999900000})
        self.b.command(cycle() | envelope | {"_id": []})
        self.assertFalse(self.sw.writes)
        self.b.command(cycle() | envelope)
        self.assertEqual(len(self.sw.writes), 2)
        clock.return_value += iosxe_poe.COOLDOWN + 1
        b = self.make()
        self.assertIs(b.apply(ON), True)
        b.command(cycle() | {"_id": envelope["_id"]})
        self.assertEqual(len(self.sw.writes), 2)
        b.command(cycle() | {"_id": "2" * 24})
        self.assertEqual(len(self.sw.writes), 4)

    def test_stale_first_readback_does_not_shorten_a_cycle(self):
        self.assertTrue(self.b.apply(ON))
        original = self.b._check

        def check(n, p, mode):
            if mode == "off":
                raise TimeoutError
            return original(n, p, mode)

        self.sleep.side_effect = lambda _: self.assertEqual(self.sw.read(NAME), "off")
        with mock.patch.object(self.b, "_check", side_effect=check):
            self.b.command(cycle())
        self.sleep.assert_called_once_with(iosxe_poe.CYCLE)
        self.assertEqual(self.sw.read(NAME), "auto")
        self.assertIsNone(self.b._pending())

    def test_unrelated_fault_does_not_block_power_return(self):
        self.assertIs(self.b.apply(ON), True)
        self.sleep.side_effect = lambda _: self.sw.poe("detect").update({"1.3": 4})
        self.b.command(cycle())
        self.assertIsNone(self.b._pending())
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off"), (NAME, "off", "auto")])

    def test_cycle_recovers_only_the_same_port_after_disconnect_and_restart(self):
        self.patch("iosxe_poe.time.time", return_value=1900000000.0)
        self.assertIs(self.b.apply(ON), True)
        self.sleep.side_effect = lambda _: setattr(self.sw, "down", True)
        self.b.command(cycle())
        self.assertEqual(self.b._pending()["phase"], "down")
        self.sleep.side_effect = None
        self.sw.down = False
        for env in (dict(IOSXE_POE_HOST_KEY="SHA256:" + "B" * 43), dict(IOSXE_POE_APPLY="0"), dict(IOSXE_POE_MEMBER="4"),
                    dict(IOSXE_POE_ACTIONS="mode")):
            self.make(**env).tick()
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off")])
        self.sleep.reset_mock()
        b = self.make()
        b.tick()
        self.sleep.assert_called_once_with(iosxe_poe.CYCLE)
        b.tick()
        self.assertIsNone(b._pending())
        self.assertEqual(self.sw.writes[-1], (NAME, "off", "auto"))
        with open(b.journal) as fh:
            self.assertNotIn("mock", json.dumps(json.load(fh)))

    def test_until_delivery_is_verified_no_new_cycle_or_repeated_write(self):
        self.assertIs(self.b.apply(ON), True)
        self.sw.repower = False
        self.b.command(cycle())
        self.assertEqual(self.b._pending()["phase"], "checking")
        self.b.tick()
        self.b.command(cycle())
        self.assertEqual(len(self.sw.writes), 2)
        self.sw.poe("detect")["1.8"] = 3
        with mock.patch.object(self.sw, "read", side_effect=AssertionError("SSH after Auto")) as read:
            self.b.tick()
            self.assertEqual(self.b._pending()["phase"], "checking")
            self.sw.poe("drawn")["1.8"] = 1600
            self.b.tick()
            read.assert_not_called()
        self.assertIsNone(self.b._pending())
        self.assertEqual(len(self.sw.writes), 2)

    def test_direct_restore_lost_reply_and_later_manual_off_never_resend_auto(self):
        self.assertIs(self.b.apply(ON), True)
        write = self.sw.set_mode

        def lost(name, expected, desired, **kwargs):
            write(name, expected, desired, **kwargs)
            if desired == "auto":
                self.assertEqual(self.b._pending()["phase"], "checking")
                self.sw.mode(name, "off")   # The operator turns it off again before the next poll.
                raise TimeoutError

        with mock.patch.object(self.sw, "set_mode", side_effect=lost):
            self.b.command(cycle())
        b = self.make()
        b.tick()
        b.tick()
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off"), (NAME, "off", "auto")])
        self.assertEqual(b._pending()["phase"], "checking")
        self.sw.mode(NAME, "auto")
        b.tick()
        self.assertIsNone(b._pending())

    def test_direct_restore_crash_after_journal_before_send_is_observe_only(self):
        self.assertIs(self.b.apply(ON), True)
        write = self.sw.set_mode

        def interrupted(name, expected, desired, **kwargs):
            if desired == "auto":
                kwargs["guard"]()
                raise ConnectionError
            write(name, expected, desired, **kwargs)

        with mock.patch.object(self.sw, "set_mode", side_effect=interrupted):
            self.b.command(cycle())
        b = self.make()
        b.tick()
        self.assertEqual(b._pending()["phase"], "checking")
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off")])

    def test_direct_restore_checks_durable_permission_and_deadline_before_sending(self):
        clock = self.patch("iosxe_poe.time.time", return_value=1900000000)
        self.assertIs(self.b.apply(ON), True)
        save = self.b._save

        def slow(note):
            save(note)
            if note["phase"] == "checking":
                clock.return_value += iosxe_poe.DIRECT_WINDOW + 1

        with mock.patch.object(self.b, "_save", side_effect=slow):
            self.b.command(cycle())
        b = self.make()
        b.tick()
        self.assertIn("manual review", b.problem())
        self.assertEqual(b._pending()["phase"], "checking")
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off")])

    def test_direct_restore_rejects_legacy_down_and_expired_permission(self):
        clock = self.patch("iosxe_poe.time.time", return_value=1900000000)
        self.assertIs(self.b.apply(ON), True)
        self.sleep.side_effect = lambda _: setattr(self.sw, "down", True)
        self.b.command(cycle())
        self.sw.down, self.sleep.side_effect = False, None
        down = self.b._pending()
        self.assertEqual(down["phase"], "down")
        legacy = down.copy()
        del legacy["restore_once"]
        self.b._save(legacy)
        b = self.make()
        b.tick()
        self.assertIn("manual review", b.problem())
        self.b._save(down)
        clock.return_value += iosxe_poe.DIRECT_WINDOW + 1
        b = self.make()
        b.tick()
        self.assertIn("manual review", b.problem())
        self.assertEqual(b._pending(), down)
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off")])

    def test_idle_cannot_restore_or_cut_power_over_the_direct_transport(self):
        self.assertTrue(self.b.apply(ON))
        self.sleep.side_effect = lambda _: setattr(self.sw, "down", True)
        self.b.command(cycle())
        self.sw.down = False
        self.b.idle()
        self.assertEqual(self.b._pending()["phase"], "down")
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off")])

    def test_incomplete_cycle_history_blocks_both_actions(self):
        self.assertTrue(self.b.apply(ON))
        with open(self.b.journal, "w") as fh:
            json.dump(dict(phase="done", port=1, time=time.time()-600, seen=[]), fh)
        self.b.command(cycle())
        self.assertIs(self.b.apply(OFF), False)
        self.assertFalse(self.sw.writes)

    def test_no_power_cut_if_journal_fails(self):
        self.assertIs(self.b.apply(ON), True)
        with mock.patch.object(self.b, "_save", side_effect=OSError):
            self.b.command(cycle())
        self.assertFalse(self.sw.writes)

    def test_refused_preflight_never_undoes_an_operators_change(self):
        self.assertIs(self.b.apply(ON), True)

        def operator(name, expected, desired, before_write=None):
            self.sw.mode(name, "off")
            raise iosxe_poe.PowerError("stale precondition")

        with mock.patch.object(self.sw, "set_mode", side_effect=operator):
            self.b.command(cycle())
        self.assertIsNone(self.b._pending())
        self.b.tick()
        self.assertEqual(self.sw.read(NAME), "off")
        self.assertFalse(self.sw.writes)

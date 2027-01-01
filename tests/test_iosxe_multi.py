"""Two pinned endpoints, synthetic SNMP tables and an in-memory user EXEC session."""

import os
import tempfile
import unittest
from unittest import mock

from tests.test_iosxe_cycle_baseline import BASE, FDB, KEY, KIND, TARGET, WRITES
from tests.test_iosxe_cycle_settings import BASE as ENV
from tests.test_iosxe_poe import Switch, cycle
from tests.test_iosxe_trigger import FakeSwitch
import iosxe_poe as poe
import settings
import snmp


SECOND = "402/1.3/02:00:00:00:00:0B"
SECOND_KEY = "2.0.0.0.0.11"
NAME = "GigabitEthernet3/0/2"
SECOND_WRITES = [(NAME, "auto", "off"), (NAME, "off", "auto")]
TARGETS = f"2={SECOND},1={TARGET}"  # Order differs from IOSXE_POE_PORTS and the PSE rows.
MULTI = dict(ENV, IOSXE_POE_ACTIONS="cycle", IOSXE_POE_CYCLE_TARGETS=TARGETS)
CHANGE = f"{snmp.IF}.9"


class MultiSettings(unittest.TestCase):
    def test_both_transports_are_opt_in(self):
        self.assertIsNone(settings.BY_NAME["IOSXE_POE_CYCLE_TARGETS"].default)
        for eem in ("0", "1"):
            self.assertEqual(settings.validate(dict(MULTI, IOSXE_POE_EEM=eem)), ([], []))

    def test_reject_incomplete_duplicate_or_ambiguous_pins_before_ssh(self):
        bad = ("", f"1={TARGET}", f"1={TARGET},2=", f"1={TARGET},3={SECOND}",
               f"1={TARGET},1={SECOND}", TARGETS + ",", TARGETS.replace("2=", "02="),
               TARGETS.replace("2=", "49="), TARGETS.replace("2=", "2-4="), TARGETS.replace(",", ", "),
               TARGETS.replace("402", "401"), TARGETS.replace("1.3", "1.8"), TARGETS.replace("0B", "0A"),
               TARGETS.replace("02:", "03:"), TARGETS.replace("1.3", "1.0"), TARGETS.replace("2=", "2=="))
        changes = [dict(IOSXE_POE_CYCLE_TARGETS=value) for value in bad]
        changes.extend([dict(IOSXE_POE_CYCLE_TARGET=TARGET), dict(IOSXE_POE_PORTS="2"),
                        dict(IOSXE_POE_APPLY="0"), dict(IOSXE_POE_CONTROL="0"), dict(FIRST_PUSH="apply"),
                        dict(IOSXE_POE_ACTIONS="mode"), dict(IOSXE_POE_ACTIONS="both"), dict(IOSXE_POE_EEM="yes"),
                        dict(SNMP_UPLINK="2"), dict(SNMP_PORTS="102,102,107")])
        with tempfile.TemporaryDirectory() as state, mock.patch("iosxe_poe.PowerCLI") as cli:
            for change in changes:
                env = MULTI | change
                with self.subTest(change=change), mock.patch.dict(os.environ, env, clear=True):
                    self.assertTrue(settings.validate(env)[0])
                    with self.assertRaises(ValueError):
                        poe.IosXePoeBackend(state)
            cli.assert_not_called()


class UserExec(FakeSwitch):
    wrong_ack = False

    def write(self, line):
        if line not in ("dgmcyclep1\n", "dgmcyclep2\n"):
            return super().write(line)
        self.writes.append(line)
        panel = "1" if self.wrong_ack else line[-2]
        self.text = f"{line.strip()}\r\nDG{panel}AUTO\r\n{self.host}"


class MultiCycle(unittest.TestCase):
    def setUp(self):
        self.state = self.enterContext(tempfile.TemporaryDirectory())
        self.sw, self.shell = Switch(), UserExec()
        self.sw.columns.update({
            BASE: {"63": 102, "65": 106, "71": 107}, FDB: {KEY: 63, SECOND_KEY: 65},
            KIND: {KEY: 3, SECOND_KEY: 3}, CHANGE: {"102": 400, "106": 700}, snmp.UPTIME: {"0": 100000},
        })
        self.clock = self.enterContext(mock.patch("iosxe_poe.time.time", return_value=1900000000))
        self.sleep = self.enterContext(mock.patch("iosxe_poe.time.sleep"))
        self.enterContext(mock.patch("iosxe_poe.PowerCLI", return_value=self.sw))
        self.enterContext(mock.patch("iosxe_poe.log"))

    def make(self, *, eem=False, backend=poe.IosXePoeBackend, **changes):
        env = dict(MULTI, IOSXE_POE_EEM="1" if eem else "0", IOSXE_POE_HOST_KEY=self.shell.pin)
        with mock.patch.dict(os.environ, env | changes, clear=True):
            b = backend(self.state)
        b.client = self.sw
        if eem:
            b.cli._auth.pins = self.shell
        self.advance(1)
        return b

    def advance(self, seconds):
        self.clock.return_value += seconds
        self.sw.columns[snmp.UPTIME]["0"] += 100 * seconds

    def request(self, port, token="first"):
        cmd = cycle()
        return dict(cmd, port=port, _id=token, server_time_in_utc=cmd["time"])

    def test_one_physical_target_per_command_with_shared_history_and_cooldown(self):
        b = self.make()
        cmd = self.request(2)
        cmd["port_idx"] = str(cmd.pop("port"))
        b.command(cmd)
        self.assertEqual(self.sw.writes, SECOND_WRITES)
        self.assertEqual(b._note()["identity"], [NAME, "106", 402, "1.3"])
        self.assertEqual(b._note()["client"], SECOND.split("/")[-1].lower())
        self.assertIsNone(b._pending())
        b.command(self.request(1, "second"))
        self.advance(poe.COOLDOWN)
        b = self.make()
        b.command(self.request(1))  # Same id on another port after restart.
        self.assertEqual(self.sw.writes, SECOND_WRITES)
        b.command(self.request(1, "second"))
        self.assertEqual(self.sw.writes, SECOND_WRITES + WRITES)
        self.assertEqual(b._note()["seen"], ["first", "second"])

    def test_rejected_profile_disarms_all_even_if_not_all_were_observed(self):
        profile = "switch.port.1.name=First\nswitch.port.2.name=Second"
        for port in (1, 2):
            b = self.make()
            self.assertTrue(b.apply(profile))
            self.assertFalse(b.apply(profile + f"\nswitch.port.{port}.poe=shutdown"))
            self.assertFalse(b.apply(profile))
            b.command(self.request(1))
            b.command(self.request(2))
        for event in ("adopted", "forgotten"):
            b = self.make()
            getattr(b, event)()
            b.command(self.request(1))
            b.command(self.request(2))
        self.assertFalse(self.sw.writes)

    def test_saved_config_can_only_veto_poe(self):
        class Combined(poe.IosXePoeBackend):
            def apply(self, text):
                raise AssertionError("saved configuration sent to another writer")

        with open(os.path.join(self.state, "system_cfg.txt"), "w") as saved:
            saved.write("switch.port.2.opmode=aggregate\n")
        b = self.make(backend=Combined)
        b.command(self.request(2))
        b.command(self.request(1))
        self.assertFalse(self.sw.writes)

    def test_no_fallback_for_missing_moved_or_wrong_device(self):
        b = self.make(eem=True)
        for fields in (dict(port=3), dict(port_idx=2), dict(ports=[1, 2]), dict(server_time_in_utc=None)):
            b.command(self.request(2) | fields)
        for oid, key, value in ((FDB, SECOND_KEY, 63), (FDB, KEY, 65), (KIND, SECOND_KEY, 5),
                                (snmp.POE_COLUMNS["drawn"], "1.3", 0), (snmp.PORT_COLUMNS["oper"], "106", 2)):
            with self.subTest(oid=oid, key=key), mock.patch.dict(self.sw.columns[oid], {key: value}):
                b.command(self.request(2))
        for spec in (TARGETS.replace("402", "408"), TARGETS.replace("1.3", "2.3"), TARGETS.replace("0B", "0C")):
            self.make(eem=True, IOSXE_POE_CYCLE_TARGETS=spec).command(self.request(2))
        self.assertFalse(self.shell.logins)
        self.assertFalse(self.sw.writes)
        self.assertIsNone(b._note())

    def test_fresh_sfp_map_vetoes_authorization(self):
        b = self.make()
        validator = mock.Mock()
        validator.validate.side_effect = ValueError("changed SFP")
        with self.assertRaisesRegex(ValueError, "changed SFP"):
            b.pinned[2].authorize(self.sw, self.request(2), 0, [], 0, sfp=validator)
        self.assertEqual(validator.validate.call_args.args[0]["name"]["106"], b"Gi3/0/2")
        self.assertIsNone(self.sw.end)

    def test_retargeting_to_another_allowed_port_before_write_is_refused(self):
        b = self.make()
        cmd = self.request(2)
        write = self.sw.set_mode

        def retarget(*args, **kw):
            cmd["port"] = 1
            write(*args, **kw)

        with mock.patch.object(self.sw, "set_mode", side_effect=retarget) as attempt:
            b.command(cmd)
            attempt.assert_called_once()
        self.assertFalse(self.sw.writes)
        self.assertIsNone(b._note())

    def test_interrupted_direct_cycle_recovers_only_the_original_port_and_pin(self):
        b = self.make()
        self.sleep.side_effect = lambda _: setattr(self.sw, "down", True)
        b.command(self.request(2))
        self.assertEqual(b._pending()["phase"], "down")
        self.sleep.side_effect = None
        self.sw.down = False
        self.advance(poe.COOLDOWN)
        for spec in (TARGETS.replace("402", "408"), TARGETS.replace("1.3", "2.3"), TARGETS.replace("0B", "0C")):
            other = self.make(IOSXE_POE_CYCLE_TARGETS=spec)
            other.tick()
            other.command(self.request(1, "another"))
            self.assertEqual(self.sw.writes, SECOND_WRITES[:1])
        original = self.make(IOSXE_POE_CYCLE_TARGETS=f"1={TARGET},2={SECOND}")
        original.tick()
        self.assertIsNone(original._pending())
        self.assertEqual(self.sw.writes, SECOND_WRITES)

    def test_eem_tracks_only_selected_link_and_endpoint_across_restart(self):
        b = self.make(eem=True)
        b.command(self.request(2))
        self.assertEqual(self.shell.writes, ["show privilege\n", "dgmcyclep2\n"])
        note = b._pending()
        self.assertIs(note["ack"], True)
        self.assertEqual(note["before"], 700)
        self.advance(8)
        b = self.make(eem=True)
        self.sw.columns[CHANGE]["102"] = note["uptime"] + 600
        b.idle()
        self.assertEqual(b._pending(), note)
        self.sw.columns[CHANGE]["106"] = note["uptime"] + 600
        del self.sw.columns[FDB][SECOND_KEY]
        b.idle()
        self.assertEqual(b._pending(), note)
        self.sw.columns[FDB][SECOND_KEY] = 65
        b.idle()
        self.assertIsNone(b._pending())
        self.advance(poe.COOLDOWN + 1)
        b.command(self.request(1, "next"))
        self.assertEqual(self.shell.writes, ["show privilege\n", "dgmcyclep2\n", "show privilege\n", "dgmcyclep1\n"])
        self.assertEqual(b._pending()["port"], 1)
        self.assertFalse(self.sw.writes)

    def test_wrong_eem_ack_blocks_all_ports_without_retry(self):
        b = self.make(eem=True)
        self.shell.wrong_ack = True
        b.command(self.request(2))
        self.assertIs(b._pending()["ack"], False)
        self.advance(poe.COOLDOWN + 1)
        b = self.make(eem=True)
        b.idle()
        b.command(self.request(1, "next"))
        self.assertIn("manual review", b.problem())
        self.assertEqual(self.shell.writes, ["show privilege\n", "dgmcyclep2\n"])
        self.assertFalse(self.sw.writes)

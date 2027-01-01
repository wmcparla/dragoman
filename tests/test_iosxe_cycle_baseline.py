"""Operator-pinned cycle requests. All tables and controller messages are synthetic."""

import os
import tempfile
import unittest
from unittest import mock

from tests import replay
from tests.test_iosxe_poe import ENV, NAME, Switch, cycle
import dragoman
import iosxe_poe as poe
import snmp


TARGET = "401/1.8/02:00:00:00:00:0a"
PROFILE = "switch.port.1.name=Bench\nswitch.port.1.opmode=switch\nswitch.port.1.flowctrl=disabled"
BASE = f"{snmp.D1D}.1.4.1.2"
FDB = f"{snmp.D1D}.4.3.1.2"
KIND = f"{snmp.D1D}.4.3.1.3"
KEY = "2.0.0.0.0.10"
WRITES = [(NAME, "auto", "off"), (NAME, "off", "auto")]


class PinnedTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.sw = Switch()
        self.sw.columns.update({BASE: {"63": 102, "65": 106, "71": 107}, FDB: {KEY: 63}, KIND: {KEY: 3}})
        self.clock = self.patch("iosxe_poe.time.time", return_value=1900000000)
        self.patch("iosxe_poe.time.sleep")
        self.patch("iosxe_poe.log")
        self.patch("iosxe_poe.PowerCLI", return_value=self.sw)
        self.b = self.make()

    def patch(self, *args, **kwargs):
        p = mock.patch(*args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def make(self, **settings):
        env = dict(ENV, IOSXE_POE_ACTIONS="cycle", IOSXE_POE_PORTS="1", IOSXE_POE_CYCLE_TARGET=TARGET)
        with mock.patch.dict(os.environ, env | settings, clear=True):
            b = poe.IosXePoeBackend(self.state.name)
        b.client = self.sw
        self.clock.return_value += 1
        return b

    def request(self):
        cmd = cycle()
        return dict(cmd, server_time_in_utc=str(cmd["time"]), device_id="0" * 24, datetime=cmd["time"])

    def test_contract_for_one_shot_transport(self):
        target = poe.CycleTarget.parse(TARGET)
        guard = poe.PinnedCycle("3", ["102", "106", "107"], 1, 3, target)
        guard.observe(PROFILE)
        self.clock.return_value += 2
        cmd = self.request()
        port, token, ms = poe.cycle_request(cmd)
        self.assertEqual((port, token, ms), (1, cmd["_id"], cmd["time"]))
        live = guard.authorize(self.sw, cmd, ms - 1, [], 0)
        self.assertEqual(live.identity, [NAME, "102", 401, "1.8"])
        self.assertFalse(self.sw.writes)
        for last in ((ms, [], 0), (ms - 1, [token], 0), (ms - 1, [], self.clock() - 1)):
            with self.assertRaises(poe.Refused):
                guard.authorize(self.sw, cmd, *last)
        self.assertIsNone(self.sw.end)

    def eem(self):
        self.sw.columns[f"{snmp.IF}.9"] = {"102": 400}
        self.sw.columns[snmp.UPTIME] = {"0": 100000}
        trigger = self.patch("iosxe_trigger.CycleTrigger").return_value
        trigger.trigger.side_effect = lambda name, before: before()
        return self.make(IOSXE_POE_EEM="1"), trigger

    def test_switch_trigger_needs_a_new_link_and_original_pd_after_restart(self):
        agent, trigger = self.eem()
        times = self.sw.columns[f"{snmp.IF}.9"]
        cmd = self.request()
        agent.command(dict(cmd, port=2))
        trigger.trigger.assert_not_called()
        agent.command(cmd)
        self.assertEqual(trigger.trigger.call_args.args[0], NAME)
        self.assertEqual(agent._pending()["phase"], "checking")
        self.assertIs(agent._pending()["ack"], True)
        self.clock.return_value += 90
        other = self.make()
        other.tick()
        self.assertIsNotNone(other._pending())
        agent = self.make(IOSXE_POE_EEM="1")
        self.sw.columns[snmp.UPTIME]["0"] += 9200
        agent.tick()
        self.assertIsNotNone(agent._pending())
        times["102"] += 10  # Later than the old link event, but before the trigger.
        agent.tick()
        self.assertIsNotNone(agent._pending())
        times["102"] = 100600
        self.sw.poe("drawn")["1.8"] = 0
        agent.tick()
        self.assertIsNotNone(agent._pending())
        self.sw.poe("drawn")["1.8"] = 2000
        agent.tick()
        self.assertIsNone(agent._pending())
        agent.command(cmd)
        trigger.trigger.assert_called_once()
        trigger.set_mode.assert_not_called()
        self.assertFalse(self.sw.writes)

    def test_switch_timeout_is_never_replayed_or_changed_by_the_agent(self):
        agent, trigger = self.eem()

        def uncertain(name, remember):
            remember()
            raise TimeoutError

        trigger.trigger.side_effect = uncertain
        agent.command(self.request())
        self.assertTrue(agent._pending()["eem"])
        self.assertIs(agent._pending()["ack"], False)
        self.clock.return_value += 70
        # Even a plausible new link cannot stand in for a missing receipt.
        self.sw.columns[f"{snmp.IF}.9"]["102"] = 100600
        self.sw.columns[snmp.UPTIME]["0"] += 7100
        agent = self.make(IOSXE_POE_EEM="1")
        agent.tick()
        agent.command(dict(self.request(), _id="second"))
        trigger.trigger.assert_called_once()
        self.assertFalse(self.sw.writes)
        self.assertIsNotNone(agent._pending())
        self.assertIn("manual review", agent.problem())
        agent.idle()
        trigger.trigger.assert_called_once()

    def test_confirmation_while_waiting_for_a_long_noop(self):
        agent, trigger = self.eem()
        agent._read_t = self.clock()
        agent.command(self.request())
        self.assertEqual(agent._read_t, 0)
        self.sw.poe("drawn")["1.8"] = 0
        self.clock.return_value += 5
        agent.tick()
        self.assertTrue(agent._pending())
        t0 = self.clock()
        beats = []

        def wait(seconds):
            self.clock.return_value += seconds
            delta = self.clock() - t0
            if delta >= 24:
                self.sw.columns[f"{snmp.IF}.9"]["102"] = 100600
                self.sw.columns[snmp.UPTIME]["0"] = 100500 + round(100 * delta)
                self.sw.poe("drawn")["1.8"] = 2000
            return False

        interval = dragoman.handle({"_type": "noop", "interval": 300}, {}, agent)
        with mock.patch("dragoman.time.monotonic", side_effect=self.clock):
            dragoman.pause(interval, mock.Mock(wait=wait), lambda: beats.append(agent._pending()), agent.idle)
        self.assertEqual(self.clock() - t0, 300)
        self.assertEqual(beats, [None] * 9)
        self.assertIsNone(agent.problem())
        self.assertLess(agent._note()["time"] - t0, poe.EEM_WINDOW)
        trigger.trigger.assert_called_once()
        self.assertFalse(self.sw.writes)

    def test_expired_eem_cycle_marks_heartbeat_without_another_request(self):
        agent, trigger = self.eem()
        agent.command(self.request())
        self.clock.return_value += poe.EEM_WINDOW + 1
        with mock.patch.object(poe.log, "warning") as log:
            agent.idle()
            agent.tick()
            log.assert_called_once()
        self.assertIn("manual review", agent.problem())
        self.assertIsNotNone(agent._pending())
        trigger.trigger.assert_called_once()

    def test_wait_counts_poll_time_and_wakes_early_for_adoption(self):
        wake, beat, poll = mock.Mock(), mock.Mock(), mock.Mock()
        wake.wait.side_effect = (False, False)
        with mock.patch("dragoman.time.monotonic", side_effect=[5, 12]):
            dragoman.pause(50, wake, beat, poll)
        self.assertEqual(wake.wait.call_args_list, [mock.call(30), mock.call(13)])
        wake.wait.side_effect = (True,)
        dragoman.pause(300, wake, beat, poll)
        poll.assert_called_once()
        beat.assert_called_once()

    def test_eem_lost_receipt_write_cannot_be_reconstructed_after_restart(self):
        agent, trigger = self.eem()
        save = agent._save

        def fail_receipt(note):
            if note["ack"]:
                raise OSError
            save(note)

        with mock.patch.object(agent, "_save", side_effect=fail_receipt):
            agent.command(self.request())
        self.assertIs(agent._pending()["ack"], False)
        self.clock.return_value += 20
        self.sw.columns[f"{snmp.IF}.9"]["102"] = 100600
        self.sw.columns[snmp.UPTIME]["0"] += 2100
        agent = self.make(IOSXE_POE_EEM="1")
        agent.tick()
        self.assertIsNotNone(agent._pending())
        trigger.trigger.assert_called_once()

    def test_eem_rechecks_the_journal_permission_and_age_before_sending(self):
        _, trigger = self.eem()
        sent = []

        def submit(name, remember):
            remember()
            sent.append(name)

        trigger.trigger.side_effect = submit

        def delay(note):
            save(note)
            self.clock.return_value += poe.COOLDOWN + 1

        def disarm(note):
            save(note)
            agent.forgotten()

        def replace(note):
            save(dict(note, seen=["another"]))

        for action in (delay, disarm, replace):
            agent = self.make(IOSXE_POE_EEM="1")
            agent.journal += "." + action.__name__
            save = agent._save
            with self.subTest(action=action.__name__), mock.patch.object(agent, "_save", side_effect=action):
                agent.command(self.request())
                self.assertIs(agent._pending()["ack"], False)
                self.assertFalse(sent)

    def test_eem_requires_consistent_switch_time_before_sending(self):
        agent, trigger = self.eem()
        sent = []

        def submit(name, remember):
            remember()
            sent.append(name)

        trigger.trigger.side_effect = submit
        for uptime in (None, True, 399, 4294967296):
            with self.subTest(uptime=uptime):
                self.sw.columns[snmp.UPTIME]["0"] = uptime
                agent.command(self.request())
                self.assertIsNone(agent._note())
                self.assertFalse(sent)

    def test_eem_switch_restart_or_clock_jump_cannot_clear_the_journal(self):
        agent, trigger = self.eem()
        # A recently booted switch could reboot again and still exceed *both*
        # original counters by the next poll.
        self.sw.columns[snmp.UPTIME]["0"] = 1000
        agent.command(self.request())
        self.clock.return_value += 90
        self.sw.columns[f"{snmp.IF}.9"]["102"] = 1200
        for uptime in (8500, 13000):
            with self.subTest(uptime=uptime):
                self.sw.columns[snmp.UPTIME]["0"] = uptime
                agent.tick()
                self.assertIsNotNone(agent._pending())
        trigger.trigger.assert_called_once()

    def test_eem_confirmation_must_finish_in_time(self):
        agent, trigger = self.eem()
        agent.command(self.request())
        self.clock.return_value += poe.EEM_WINDOW - 1
        self.sw.columns[f"{snmp.IF}.9"]["102"] = 100600
        self.sw.columns[snmp.UPTIME]["0"] += (poe.EEM_WINDOW + 1) * 100

        def delayed_read(*args):
            self.clock.return_value += 2
            return True

        with mock.patch("iosxe_poe.confirm_delivery", side_effect=delayed_read):
            agent.tick()
        agent.tick()
        self.assertIsNotNone(agent._pending())
        agent.command(dict(self.request(), _id="another"))
        trigger.trigger.assert_called_once()

    def test_one_pinned_cycle_without_a_push_or_mode_field(self):
        self.b.command(self.request())
        self.assertEqual(self.sw.writes, WRITES)
        self.assertIsNone(self.b._pending())
        self.clock.return_value += poe.COOLDOWN + 1
        b = self.make()
        self.assertTrue(b.apply(PROFILE))
        self.assertTrue(b.apply(PROFILE + "\nswitch.port.2.name=Another"))
        b.command(self.request())  # Same id despite the restart and new timestamps.
        self.assertEqual(self.sw.writes, WRITES)
        b.command(dict(self.request(), _id="next"))
        self.assertEqual(self.sw.writes, WRITES * 2)

    def test_adopted_inform_command_without_a_fresh_setparam(self):
        start = dict(adopted=True, authkey="ab" * 16, cfgversion="previous", system_cfg=PROFILE)
        cmd = self.request()
        steps = [dict(inform=cmd), dict(inform=cmd), dict(inform={"_type": "noop"})]
        with mock.patch.object(replay, "Backend", return_value=self.b):
            result = replay.replay(None, self, sequence=({"start": start}, steps))
        self.assertEqual(result.informs[0]["cfgversion"], "?")
        self.assertEqual(result.state["last_answer"], int(cmd["server_time_in_utc"]))
        self.assertEqual(self.sw.writes, WRITES)

    def test_invalid_or_unexpected_config_disarms_until_review(self):
        for extra in ("poe=shutdown", "poe=unrecognised", "status=disabled", "opmode=aggregate",
                      "mirror_port=1", "name=extra", "flowctrl=enabled", "pvid=20"):
            with self.subTest(extra=extra):
                b = self.make()
                self.assertTrue(b.apply(PROFILE))
                self.assertFalse(b.apply(PROFILE + "\nswitch.port.1." + extra))
                self.assertFalse(b.apply(PROFILE))
                b.command(self.request())
        b = self.make()
        self.assertTrue(b.apply(PROFILE))
        self.assertFalse(b.apply(PROFILE.replace("Bench", "Changed")))
        b.command(self.request())
        self.assertFalse(self.sw.writes)

    def test_saved_shutdown_is_a_veto_and_no_profile_can_request_a_write(self):
        with open(os.path.join(self.state.name, "system_cfg.txt"), "w") as out:
            out.write("switch.port.1.poe=shutdown\n")
        self.make().command(self.request())
        self.assertTrue(self.b.apply("switch.port.1.poe=auto\n"))
        self.b.forgotten()
        self.b.adopted()
        self.b.command(self.request())
        self.assertFalse(self.sw.writes)

    def test_default_does_not_infer_power_or_grant_other_actions(self):
        with mock.patch.dict(os.environ, dict(ENV, IOSXE_POE_ACTIONS="cycle", IOSXE_POE_PORTS="1"), clear=True):
            b = poe.IosXePoeBackend(self.state.name)
        b.client = self.sw
        self.assertFalse(b.apply(PROFILE))
        b.command(self.request())
        for bad in [dict(IOSXE_POE_PORTS="1,2"), dict(IOSXE_POE_ACTIONS="both"), dict(IOSXE_POE_ACTIONS="mode"),
                    dict(IOSXE_POE_APPLY="0"), dict(FIRST_PUSH="apply"), dict(IOSXE_POE_PORTS="3")]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.make(**bad)
        for spec in ("", "401/1.8/00:00:00:00:00:00", "401/1.8/01:00:00:00:00:01",
                     TARGET + " ", "0" + TARGET, TARGET.replace("1.8", "2.0"), TARGET.replace("1.8", "2.99999")):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                self.make(IOSXE_POE_CYCLE_TARGET=spec)
        self.assertFalse(self.sw.writes)

    def test_missing_ambiguous_moved_down_or_wrong_endpoint(self):
        for oid, key, value in ((BASE, "63", None), (BASE, "12", 102), (FDB, KEY, None),
                                (FDB, KEY, 65), (FDB, "2.0.0.0.0.11", 63), (KIND, KEY, None), (KIND, KEY, 5),
                                (snmp.PORT_COLUMNS["oper"], "102", 2), (snmp.PORT_COLUMNS["oper"], "107", 2),
                                (snmp.POE_COLUMNS["drawn"], "1.8", None), (snmp.POE_COLUMNS["drawn"], "1.8", 0),
                                (snmp.POE_COLUMNS["drawn"], "1.8", True), (snmp.POE_COLUMNS["drawn"], "1.8", 30001)):
            with self.subTest(oid=oid, key=key, value=value), mock.patch.dict(self.sw.columns[oid]):
                if value is None:
                    del self.sw.columns[oid][key]
                else:
                    self.sw.columns[oid][key] = value
                self.b.command(self.request())
                self.assertFalse(self.sw.writes)
        for target in (TARGET.replace("401", "402"), TARGET.replace("1.8", "1.3"), TARGET[:-1] + "b"):
            self.make(IOSXE_POE_CYCLE_TARGET=target).command(self.request())
        self.assertFalse(self.sw.writes)

    def test_fresh_timestamps_bounded_to_this_process_and_no_additional_targets(self):
        cmd = self.request()
        self.b.command(cycle())  # No server time.
        for bad in (dict(time=cmd["time"] - 2000), dict(server_time_in_utc=cmd["time"] - 2000),
                    dict(server_time_in_utc=cmd["time"] + 6000), dict(port_idx=1), dict(port=2),
                    dict(port=True), dict(cmd="switch-port"), dict(ports=[1]), dict(_id="")):
            with self.subTest(bad=bad):
                self.b.command(cmd | bad)
        self.assertFalse(self.sw.writes)

    def test_late_and_incomplete_walk_and_stale_at_write(self):
        walk = self.sw.walk

        def late(oid):
            if oid == KIND:
                self.sw.late = True
            return walk(oid)

        with mock.patch.object(self.sw, "walk", side_effect=late):
            self.b.command(self.request())
        self.assertIsNone(self.sw.end)
        write = self.sw.set_mode

        def slow(*args, **kwargs):
            self.clock.return_value += poe.COOLDOWN + 1
            return write(*args, **kwargs)

        with mock.patch.object(self.sw, "set_mode", side_effect=slow):
            self.b.command(self.request())
        self.assertFalse(self.sw.writes)
        self.assertIsNone(self.b._pending())

    def test_power_return_does_not_wait_for_the_client_to_boot(self):
        self.patch("iosxe_poe.time.sleep", side_effect=lambda _: self.sw.columns[FDB].clear())
        self.b.command(self.request())
        self.assertEqual(self.sw.writes, WRITES)
        self.assertEqual(self.b._pending()["phase"], "checking")
        self.sw.columns[FDB][KEY] = 63
        self.b.tick()
        self.assertIsNone(self.b._pending())
        self.assertEqual(self.sw.writes, WRITES)

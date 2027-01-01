"""Readback after a cycle on a synthetic Catalyst. No switch or clock delays."""

import os
import tempfile
import unittest
from unittest import mock

from tests.test_iosxe_poe import ENV, NAME, Switch, cycle
from iosxe_delivery import confirm_delivery
from iosxe_poe import CycleTarget, IosXePoeBackend, Port
import snmp


PORT = Port(NAME, "102", 401, "1.8", "off", False)
TARGET = CycleTarget.parse("401/1.8/02:00:00:00:00:0a")
MAC = "2.0.0.0.0.10"
BASE = f"{snmp.D1D}.1.4.1.2"
FDB = f"{snmp.D1D}.4.3.1.2"
KIND = f"{snmp.D1D}.4.3.1.3"


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.sw = Switch()
        self.sw.columns.update({BASE: {"63": 102, "71": 107}, FDB: {MAC: 63}, KIND: {MAC: 3}})

    def tearDown(self):
        self.assertEqual(self.sw.writes, [])
        self.assertIsNone(self.sw.end)

    def test_wait_for_watts_then_the_original_client(self):
        self.sw.columns[FDB].clear()
        for mw in (0, 0, 1500):
            self.sw.poe("drawn")[PORT.pse] = mw
            self.assertFalse(confirm_delivery(self.sw, PORT, TARGET, "107"))
            self.assertEqual(confirm_delivery(self.sw, PORT), mw > 0)
        self.sw.columns[FDB][MAC] = 63
        with mock.patch.object(self.sw, "walk", wraps=self.sw.walk) as walk:
            self.assertTrue(confirm_delivery(self.sw, PORT, TARGET, "107"))
            walks = [call.args[0] for call in walk.call_args_list]
            self.assertEqual(len(walks), len(set(walks)))
        self.sw.columns[FDB]["2.0.0.0.0.11"] = 63
        self.assertFalse(confirm_delivery(self.sw, PORT, TARGET, "107"))

    def test_no_substitution_of_detection_or_another_meter_for_power(self):
        draw = self.sw.poe("drawn")
        del draw[PORT.pse]
        for value in (None, 0, -1, 30001, b"2000", True, 1.5):
            with self.subTest(mw=value):
                if value is not None:
                    draw[PORT.pse] = value
                self.assertFalse(confirm_delivery(self.sw, PORT))
                self.assertFalse(confirm_delivery(self.sw, PORT, TARGET, "107"))
        draw[PORT.pse] = 30000
        self.assertTrue(confirm_delivery(self.sw, PORT))
        for column, value in (("detect", 2), ("enable", 4), ("admin", 2), ("entity", 403)):
            with self.subTest(column=column), mock.patch.dict(self.sw.poe(column), {PORT.pse: value}):
                self.assertFalse(confirm_delivery(self.sw, PORT))

    def test_wrong_identity_or_changed_mapping(self):
        for change in (dict(name="GigabitEthernet3/0/49"), dict(name="Gi3/0/1"), dict(index="106"),
                       dict(entity=402), dict(pse="1.3")):
            with self.subTest(**change):
                self.assertFalse(confirm_delivery(self.sw, PORT._replace(**change)))
        self.sw.columns[snmp.ALIAS]["401.1"] = self.sw.columns[snmp.ALIAS]["401.0"]
        self.assertFalse(confirm_delivery(self.sw, PORT))

    def test_uplink_and_learned_client_required_for_pin(self):
        for uplink in (None, PORT.index, "999"):
            self.assertFalse(confirm_delivery(self.sw, PORT, TARGET, uplink))
        for column, key, value in ((KIND, MAC, 5), (FDB, MAC, 71), (snmp.PORT_COLUMNS["oper"], "107", 2)):
            with self.subTest(column=column), mock.patch.dict(self.sw.columns[column], {key: value}):
                self.assertFalse(confirm_delivery(self.sw, PORT, TARGET, "107"))
        self.assertTrue(confirm_delivery(self.sw, PORT, TARGET, "107"))

    def test_shared_deadline_and_fresh_retry(self):
        self.sw.end = 17
        with mock.patch.object(self.sw, "walk") as walk:
            self.assertFalse(confirm_delivery(self.sw, PORT))
            self.assertEqual(self.sw.end, 17)
            walk.assert_not_called()
        self.sw.end = None
        with mock.patch("iosxe_delivery.time.monotonic", side_effect=[100, 111]):
            self.assertFalse(confirm_delivery(self.sw, PORT))
        old_walk = self.sw.walk

        def truncated(oid):
            self.sw.late = True
            return old_walk(oid)

        with mock.patch.object(self.sw, "walk", side_effect=truncated):
            self.assertFalse(confirm_delivery(self.sw, PORT, TARGET, "107"))
        self.sw.down = True
        self.assertFalse(confirm_delivery(self.sw, PORT))
        self.sw.down = False
        self.assertTrue(confirm_delivery(self.sw, PORT))


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.sw = Switch()
        self.sw.columns.update({BASE: {"63": 102, "71": 107}, FDB: {MAC: 63}, KIND: {MAC: 3}})
        self.clock = self.enterContext(mock.patch("iosxe_poe.time.time", return_value=1900000000))
        self.enterContext(mock.patch("iosxe_poe.log"))
        self.enterContext(mock.patch("iosxe_poe.PowerCLI", return_value=self.sw))
        self.b = self.make()
        mode = self.sw.mode

        def lagging_meter(name, desired):
            mode(name, desired)
            if desired == "auto":
                self.sw.poe("drawn")[PORT.pse] = 0

        with mock.patch.object(self.sw, "mode", side_effect=lagging_meter), mock.patch("iosxe_poe.time.sleep"):
            cmd = cycle()
            self.b.command(dict(cmd, server_time_in_utc=str(cmd["time"])))
        self.assertEqual(self.b._pending()["phase"], "checking")
        self.assertEqual(self.sw.writes, [(NAME, "auto", "off"), (NAME, "off", "auto")])
        self.read = self.enterContext(mock.patch.object(self.sw, "read"))
        self.write = self.enterContext(mock.patch.object(self.sw, "set_mode"))

    def make(self, **changes):
        env = dict(ENV, IOSXE_POE_ACTIONS="cycle", IOSXE_POE_PORTS="1",
                   IOSXE_POE_CYCLE_TARGET="401/1.8/02:00:00:00:00:0a")
        with mock.patch.dict(os.environ, env | changes, clear=True):
            b = IosXePoeBackend(self.state.name)
        b.client = self.sw
        self.clock.return_value += 1
        return b

    def tearDown(self):
        self.read.assert_not_called()
        self.write.assert_not_called()

    def test_meter_lag_then_relearn_after_agent_restart(self):
        self.b.tick()
        self.assertEqual(self.b._pending()["phase"], "checking")
        self.sw.poe("drawn")[PORT.pse] = 1470
        self.sw.columns[FDB].clear()
        self.clock.return_value += 90
        b = self.make()
        b.tick()
        cmd = cycle()
        b.command(dict(cmd, _id="new", server_time_in_utc=str(cmd["time"])))
        self.assertEqual(b._pending()["phase"], "checking")
        self.sw.columns[FDB][MAC] = 63
        self.sw.poe("drawn")[PORT.pse] = 2050
        b.tick()
        self.assertIsNone(b._pending())
        self.assertEqual(b._note()["seen"], ["1" * 24])

    def test_changed_pin_or_manual_off_does_not_finish_or_restart_recovery(self):
        self.sw.poe("drawn")[PORT.pse] = 1470
        for spec in ("402/1.8/02:00:00:00:00:0a", "401/1.8/02:00:00:00:00:0b"):
            b = self.make(IOSXE_POE_CYCLE_TARGET=spec)
            b.tick()
            self.assertEqual(b._pending()["phase"], "checking")
        self.sw.mode(NAME, "off")
        self.b.tick()
        self.assertEqual(self.b._pending()["phase"], "checking")

"""Encrypted controller replies, pinned EEM over loopback SSH and independent SNMP recovery."""

import json
import os
import tempfile
import unittest
from unittest import mock

from tests import replay
from tests.test_iosxe_cycle_baseline import BASE, FDB, KEY, KIND, PROFILE, TARGET
from tests.test_iosxe_poe import ENV, Switch, cycle
from tests.test_iosxe_power import Loop, VirtualSwitch
import iosxe_poe as poe
import snmp


class UserExec(VirtualSwitch):
    """Accept one user EXEC trigger and optionally disconnect before acknowledging it."""

    lose_ack = False
    intent = None

    async def handle(self, process):
        process.stdout.write("\r\nlab>")
        while (cmd := await self.readline(process)) is not None:
            self.lines.append(cmd)
            if cmd == "show privilege":
                out = "Current privilege level is 1"
            elif cmd == "dgmcyclep1":
                # Observe what a restart would see at the instant the switch acts.
                with open(self.journal) as f:
                    self.intent = json.load(f)
                self.tables.poe("drawn")["1.8"] = 0
                self.tables.columns[FDB].clear()
                if self.lose_ack:
                    process.exit(1)
                    return
                out = "DG1AUTO"
            else:
                out = "% Invalid input"
            process.stdout.write(f"{cmd}\r\n{out}\r\nlab>")


class EemReplay(unittest.TestCase):
    def setUp(self):
        loop, self.shell = Loop(), UserExec()
        self.addCleanup(loop.close)
        loop.run(self.shell.start())
        self.addCleanup(loop.stop, self.shell.server)
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = state.name
        self.tables = self.shell.tables = Switch()
        self.tables.columns.update({
            BASE: {"63": 102, "65": 106, "71": 107}, FDB: {KEY: 63}, KIND: {KEY: 3},
            f"{snmp.IF}.9": {"102": 400}, snmp.UPTIME: {"0": 100000},
        })
        env = dict(ENV, HOME=self.state, USERPROFILE=self.state, USER="lab", SNMP_HOST="127.0.0.1",
                   IOSXE_POE_ACTIONS="cycle", IOSXE_POE_PORTS="1", IOSXE_POE_CYCLE_TARGET=TARGET,
                   IOSXE_POE_EEM="1", IOSXE_POE_HOST_KEY=self.shell.key.get_fingerprint("sha256"))
        settings = mock.patch.dict(os.environ, env, clear=True)
        self.addCleanup(settings.stop)
        settings.start()
        clock = mock.patch("iosxe_poe.time.time", return_value=1900000000)
        self.addCleanup(clock.stop)
        self.clock = clock.start()
        self.restart()

    def restart(self):
        self.backend = poe.IosXePoeBackend(self.state)
        self.backend.client = self.tables
        self.backend.cli._auth.port = self.shell.port
        self.shell.journal = self.backend.journal
        self.advance(1)  # Commands must be newer than the new backend's arming time.

    def advance(self, seconds):
        self.clock.return_value += seconds
        self.tables.columns[snmp.UPTIME]["0"] += seconds * 100

    def request(self):
        cmd = cycle()
        return dict(cmd, server_time_in_utc=str(cmd["time"]), device_id="0" * 24, datetime=cmd["time"])

    def inform(self, *replies):
        start = dict(adopted=True, authkey="ab" * 16, cfgversion="previous", system_cfg=PROFILE)
        steps = [dict(inform=msg) for msg in (*replies, {"_type": "noop"})]
        result = replay.replay(None, self, sequence=({"start": start}, steps), backend=self.backend)
        self.assertEqual(self.shell.lines, ["show privilege", "dgmcyclep1"], result.logs)
        self.assertEqual(self.shell.logins, 1)
        self.assertFalse(self.tables.writes)
        return result

    def trigger(self):
        cmd = self.request()
        result = self.inform(cmd, cmd)
        self.assertEqual(result.state["last_answer"], cmd["time"])
        intent = self.shell.intent
        self.assertEqual(intent["phase"], "checking")
        self.assertEqual(intent["seen"], [cmd["_id"]])
        self.assertIs(intent["ack"], False)
        self.assertEqual(self.backend._pending(), dict(intent, ack=not self.shell.lose_ack))
        self.advance(8)
        self.tables.columns[f"{snmp.IF}.9"]["102"] = intent["uptime"] + 600

    def test_receipt_then_delayed_meter_and_mac_across_restart(self):
        self.trigger()
        self.tables.columns[FDB][KEY] = 63
        self.inform()  # Same MAC, link has changed, still zero watts.
        self.assertIs(self.backend._pending()["ack"], True)
        self.restart()
        self.advance(20)
        self.tables.poe("drawn")["1.8"] = 2280
        self.tables.columns[FDB].clear()
        self.inform()  # Power is back, but the original device must also be present.
        self.assertIs(self.backend._pending()["ack"], True)
        self.advance(10)
        self.tables.columns[FDB][KEY] = 63
        result = self.inform()
        self.assertIsNone(self.backend._pending())
        self.assertEqual(self.backend._note()["phase"], "done")
        row = next(p for p in result.informs[-1]["port_table"] if p["port_idx"] == 1)
        self.assertTrue(row["poe_good"])
        self.assertEqual(row["poe_power"], "2.28")

        # Even after cooldown, a fresh controller timestamp cannot renew the same ID.
        self.advance(poe.COOLDOWN + 1)
        self.restart()
        duplicate = self.request()
        result = self.inform(duplicate)
        self.assertEqual(result.state["last_answer"], duplicate["time"])
        self.assertEqual(self.backend._note()["phase"], "done")

    def test_lost_receipt_blocks_resend_even_after_link_and_power_return(self):
        self.shell.lose_ack = True
        self.trigger()
        self.tables.poe("drawn")["1.8"] = 6700
        self.tables.columns[FDB][KEY] = 63
        self.advance(poe.COOLDOWN + 1)
        self.restart()
        self.inform(self.request())
        self.assertEqual(self.backend._pending(), self.shell.intent)
        self.advance(1)
        self.inform(dict(self.request(), _id="2" * 24))
        self.assertEqual(self.backend._pending(), self.shell.intent)

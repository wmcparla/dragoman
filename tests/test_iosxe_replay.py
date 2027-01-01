"""Encrypted inform loop -> IOS XE backend -> real SSH client -> loopback switch."""

import os
import tempfile
import unittest
from unittest import mock

from tests import replay
from tests.test_iosxe_poe import ENV, Switch, cycle
from tests.test_iosxe_power import PORT, Loop, VirtualSwitch
import iosxe_poe
import snmp


class PowerReplay(unittest.TestCase):
    def test_one_copper_port_on_a_switch_with_four_extra_cages(self):
        loop, shell = Loop(), VirtualSwitch()
        self.addCleanup(loop.close)
        loop.run(shell.start())
        self.addCleanup(loop.stop, shell.server)

        class Tables(Switch):
            def walk(self, oid, cut=False):
                # Derive current, rather than desired, readings from the SSH server.
                self.mode(PORT, "off" if shell.off else "auto")
                return super().walk(oid, cut)

        indexes = [str(2000 + n) for n in range(1, 53)]
        tables = Tables((n, idx, f"3.{49-n}") for n, idx in enumerate(indexes[:48], 1))
        for n, idx in enumerate(indexes[48:], 1):
            info = dict(name=f"Te3/1/{n}".encode(), descr=f"TenGigabitEthernet3/1/{n}".encode(), type=6, admin=1, oper=1)
            for k, v in info.items():
                tables.columns[snmp.PORT_COLUMNS[k]][idx] = v

        env = dict(ENV, USER="lab", DEVICE_MODEL="US48PRO", DEVICE_SYSID="60263",
                   SNMP_PORTS=",".join(indexes), SNMP_UPLINK="52", SNMP_HOST="127.0.0.1",
                   IOSXE_POE_PORTS="31", IOSXE_POE_HOST_KEY=shell.key.get_fingerprint("sha256"))
        with tempfile.TemporaryDirectory() as state, \
                mock.patch.dict(os.environ, dict(env, HOME=state, USERPROFILE=state), clear=True):
            backend = iosxe_poe.IosXePoeBackend(state)
            backend.client, backend.cli.port = tables, shell.port
            auto, off = "switch.port.31.poe=auto", "switch.port.31.poe=shutdown"
            cmd = dict(cycle(), port=31)
            start = dict(adopted=True, authkey="ab" * 16, cfgversion="old", system_cfg=off)
            replies = [dict(_type="setparam", cfgversion=str(i), system_cfg=cfg)
                       for i, cfg in enumerate((auto, off, auto), 1)]
            replies.extend([dict(cmd, port=52), cmd, cmd, {"_type": "noop"}])
            data = ({"start": start}, [{"inform": reply} for reply in replies])
            with mock.patch.multiple(replay.dragoman, MODEL="US48PRO", MODEL_DISPLAY="USW-Pro-48-PoE", SYSID=60263), \
                    mock.patch.object(iosxe_poe, "CYCLE", 0):
                result = replay.replay(None, self, sequence=data, backend=backend)
            self.assertEqual(result.informs[0]["cfgversion"], "?")
            self.assertEqual(result.informs[-1]["cfgversion"], "3")
            self.assertEqual(len(backend.table()), 52)
            self.assertEqual(set(backend.poe_status()), set(range(1, 49)))
            self.assertEqual([line for line in shell.lines if line.startswith("power inline")],
                             ["power inline never", "power inline auto"] * 2, result.logs)
            self.assertEqual(set(line for line in shell.lines if line.startswith("interface ")), {"interface " + PORT})
            self.assertIsNone(backend._pending())
            self.assertFalse(shell.off)

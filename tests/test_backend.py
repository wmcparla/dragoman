"""The backend contract (agent/backend.py): command dispatch, capability and PoE claims, and the simulated switch's
PoE (docs/protocol.md, "Backends" and "PoE")."""
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import backend
import cisco
import cisco_cmd
import dragoman


class Minimal(backend.Backend):
    """A backend with only the abstract methods: claims nothing, has no PoE."""

    def tick(self):
        pass

    def table(self):
        return [{"port_idx": i, "up": False, "speed": 0, "port_poe": True, "poe_mode": "auto"} for i in (1, 2)]

    def apply(self, system_cfg):
        return True


class Recorder(Minimal):
    def __init__(self):
        self.calls = []

    def locate(self, on):
        self.calls.append(("locate", on))

    def power_cycle(self, port):
        self.calls.append(("power_cycle", port))

    def port_recovery(self, port):
        self.calls.append(("port_recovery", port))

    def clear_counters(self, port):
        self.calls.append(("clear_counters", port))


class ContractTest(unittest.TestCase):
    def test_both_backends_subclass_the_contract(self):
        self.assertTrue(issubclass(dragoman.Ports, backend.Backend))
        self.assertTrue(issubclass(cisco.CiscoBackend, backend.Backend))

    def test_abstract_methods_are_required(self):
        class Incomplete(backend.Backend):
            def tick(self):
                pass
        with self.assertRaises(TypeError):
            Incomplete()

    def test_a_minimal_backend_claims_nothing(self):
        b = Minimal()
        caps = b.capabilities()
        self.assertEqual(caps["fw_caps"], 0)
        self.assertEqual(caps["switch_caps"]["feature_caps"], 0)
        rows = b.table()
        self.assertEqual(backend.poe_fields(b, rows), 0)
        # A port the backend does not name in poe_ports() reports no PoE, whatever table() said.
        self.assertEqual([(r["port_poe"], r["poe_caps"], "poe_mode" in r) for r in rows], [(False, 0, False)] * 2)
        self.assertIsNone(b.reboot({}))
        self.assertIsNone(b.adopt_guard("factory"))

    def test_capabilities_come_from_the_declared_features(self):
        b = Minimal()
        b.features = frozenset({"stp", "lacp"})
        b.limits = {"max_aggregate_sessions": 4}
        caps = b.capabilities()
        self.assertEqual(caps["switch_caps"]["feature_caps"], 64 | 8192)
        self.assertEqual(caps["switch_caps"]["max_aggregate_sessions"], 4)


class DispatchTest(unittest.TestCase):
    def test_commands_reach_their_hooks(self):
        b = Recorder()
        for reply in ({"cmd": "set-locate"}, {"cmd": "unset-locate"}, {"cmd": "power-cycle", "port": 6},
                      {"cmd": "port-recovery", "port_idx": 3}, {"cmd": "clear-counters", "port": "2"},
                      {"cmd": "clear-all-counters"}):
            b.command(reply)
        self.assertEqual(b.calls, [("locate", True), ("locate", False), ("power_cycle", 6), ("port_recovery", 3),
                                   ("clear_counters", 2), ("clear_counters", None)])

    def test_commands_no_switch_gets_are_logged_with_the_reason(self):
        b = Recorder()
        with self.assertLogs("dragoman", "INFO") as logs:
            b.command({"cmd": "cable-test", "port": 3})
            b.command({"cmd": "set-port-locate", "port": 3})
            b.command({"cmd": "made-up"})
            b.command({"cmd": "power-cycle"})   # no port: nothing called
        text = "\n".join(logs.output)
        self.assertIn("cmd cable-test: not supported (no UniFi controller has a cable test", text)
        self.assertIn("Etherlighting", text)
        self.assertIn("cmd made-up: not supported by this agent", text)
        self.assertEqual(b.calls, [])

    def test_a_failing_hook_does_not_raise(self):
        b = Recorder()
        b.locate = mock.Mock(side_effect=OSError("switch gone"))
        with self.assertLogs("dragoman", "INFO") as logs:
            b.command({"cmd": "set-locate"})
        self.assertIn("cmd set-locate failed: switch gone", "\n".join(logs.output))

    def test_the_catalyst_uses_the_same_dispatch(self):
        cmd = cisco_cmd.Commands(mock.Mock())
        cmd.clear_counters = mock.Mock()
        with self.assertLogs("dragoman", "INFO") as logs:
            backend.dispatch(cmd, {"cmd": "cable-test", "port": 1})
            backend.dispatch(cmd, {"cmd": "clear-counters", "port": 2})
        self.assertIn("cmd cable-test: not supported", "\n".join(logs.output))
        cmd.clear_counters.assert_called_once_with(2)

    def test_block_commands_take_the_mac(self):
        b = Minimal()
        b.block_client = mock.Mock()
        with self.assertLogs("dragoman", "INFO") as logs:
            b.command({"cmd": "block-sta", "mac": "02:00:00:00:00:01"})
            b.command({"cmd": "unblock-sta", "mac": "02:00:00:00:00:01"})
            b.command({"cmd": "block-sta"})
        self.assertEqual(b.block_client.call_args_list,
                         [mock.call("02:00:00:00:00:01", True), mock.call("02:00:00:00:00:01", False)])
        self.assertIn("cmd block-sta: no mac in the command; ignored", "\n".join(logs.output))

    def test_default_hooks_only_log(self):
        with self.assertLogs("dragoman", "INFO") as logs:
            Minimal().command({"cmd": "power-cycle", "port": 4})
        self.assertIn("power-cycle port 4: no PoE on this switch", "\n".join(logs.output))


class PoeModesTest(unittest.TestCase):
    def test_modes_from_system_cfg(self):
        cfg = {"switch.port.1.poe": "auto", "switch.port.2.poe": "shutdown", "switch.port.3.poe": "passive24v"}
        self.assertEqual(backend.poe_modes(cfg, [1, 2, 3, 4]), {1: "auto", 2: "off", 3: "pasv24", 4: "auto"})

    def test_apply_sets_only_changed_ports_and_refuses_what_a_port_cannot_do(self):
        class Poe(Minimal):
            def __init__(self):
                self.modes = {1: "auto", 2: "auto", 3: "auto"}
                self.set = []

            def poe_ports(self):
                return {1: 3, 2: 3, 3: 3 | backend.POE_PASV24}

            def poe_status(self):
                return {p: {"poe_mode": m} for p, m in self.modes.items()}

            def set_poe_mode(self, port, mode):
                self.set.append((port, mode))
                self.modes[port] = mode
                return True
        b = Poe()
        self.assertTrue(b.apply_poe({"switch.port.2.poe": "shutdown", "switch.port.3.poe": "passive24v"}))
        self.assertEqual(b.set, [(2, "off"), (3, "pasv24")])
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertFalse(b.apply_poe({"switch.port.1.poe": "passive24v", "switch.port.2.poe": "shutdown",
                                          "switch.port.3.poe": "passive24v"}))
        self.assertIn("PoE mode pasv24 on port 1: this port cannot do it", "\n".join(logs.output))
        self.assertEqual(b.modes, {1: "auto", 2: "off", 3: "pasv24"})

    def test_no_poe_ignores_poe_lines(self):
        self.assertTrue(Minimal().apply_poe({"switch.port.1.poe": "shutdown"}))


def cfg(**modes):
    return "\n".join(f"switch.port.{p[1:]}.poe={m}" for p, m in modes.items()) + "\n"


class SimulatedPoeTest(unittest.TestCase):
    def setUp(self):
        self.sim = dragoman.Ports()
        self.pd = min(self.sim.pd)   # a port with a powered device

    def row(self, port):
        rows = self.sim.table()
        backend.poe_fields(self.sim, rows)
        return next(r for r in rows if r["port_idx"] == port)

    def test_powered_ports_report_readings(self):
        r = self.row(self.pd)
        self.assertTrue(r["up"] and r["port_poe"] and r["poe_enable"] and r["poe_good"])
        self.assertEqual(r["poe_caps"], dragoman.POE_CAPS)
        self.assertEqual(r["poe_voltage"], "53.60")
        self.assertAlmostEqual(float(r["poe_current"]), 1000 * float(r["poe_power"]) / 53.6, delta=0.1)
        sfp = self.row(dragoman.NUM_PORTS)
        self.assertEqual((sfp["port_poe"], sfp["poe_caps"]), (False, 0))

    def test_poe_off_takes_the_powered_device_down(self):
        self.assertTrue(self.sim.apply(cfg(**{f"p{self.pd}": "shutdown"})))
        r = self.row(self.pd)
        self.assertEqual((r["up"], r["poe_mode"], r["poe_enable"], r["poe_power"]), (False, "off", False, "0.00"))
        self.assertEqual(r["mac_table"], [])
        self.assertTrue(self.sim.apply(cfg(**{f"p{self.pd}": "auto"})))
        self.assertTrue(self.row(self.pd)["up"])

    def test_passive_24v_needs_the_capability(self):
        with self.assertLogs("dragoman", "INFO"):
            self.assertFalse(self.sim.apply(cfg(**{f"p{self.pd}": "passive24v"})))
        self.assertEqual(self.row(self.pd)["poe_mode"], "auto")
        with mock.patch.object(dragoman, "POE_CAPS", 35 | backend.POE_PASV24):
            self.assertTrue(self.sim.apply(cfg(**{f"p{self.pd}": "passive24v"})))
            self.assertEqual(self.row(self.pd)["poe_voltage"], "24.00")

    def test_power_cycle_drops_the_port_for_a_while(self):
        with mock.patch.object(dragoman.time, "time", return_value=1000.0):
            self.sim.command({"cmd": "power-cycle", "port": self.pd})
            r = self.row(self.pd)
            self.assertEqual((r["up"], r["poe_enable"]), (False, False))
        with mock.patch.object(dragoman.time, "time", return_value=1000.0 + dragoman.POE_CYCLE + 0.1):
            r = self.row(self.pd)
            self.assertEqual((r["up"], r["poe_enable"]), (True, True))

    def test_budget_powers_the_lowest_ports_first(self):
        ports = sorted(self.sim.pd)
        self.assertGreater(len(ports), 1)
        first = self.sim.pd[ports[0]][1]
        # Enough for the first device, not for a second (each draws 4-12 W).
        with mock.patch.object(dragoman, "POE_BUDGET", int(first) + 1):
            status = self.sim.poe_status()
            self.assertEqual(self.sim.poe_budget(), int(first) + 1)
        self.assertTrue(status[ports[0]]["poe_enable"])
        self.assertFalse(any(status[p]["poe_enable"] for p in ports[1:]))

    def test_payload_reports_budget_and_use(self):
        state = {"authkey": "0" * 32, "cfgversion": "?", "adopted": True, "inform_url": "http://192.0.2.1/inform"}
        msg = dragoman.payload(state, self.sim, "192.0.2.10")
        self.assertEqual(msg["total_max_power"], dragoman.POE_BUDGET)
        used = sum(float(r.get("poe_power", 0)) for r in msg["port_table"])
        self.assertAlmostEqual(float(msg["poe_power_used"]), used, places=1)

    def test_no_poe_ports(self):
        with mock.patch.object(dragoman, "POE_PORTS", 0):
            sim = dragoman.Ports()
            state = {"authkey": "0" * 32, "cfgversion": "?", "adopted": True,
                     "inform_url": "http://192.0.2.1/inform"}
            msg = dragoman.payload(state, sim, "192.0.2.10")
        self.assertEqual(msg["total_max_power"], 0)
        self.assertFalse(any(r["port_poe"] for r in msg["port_table"]))


if __name__ == "__main__":
    unittest.main()

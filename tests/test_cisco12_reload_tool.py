"""tools/cisco12-reload-test.py: the hand test of the 3750's dead-man timer, run against the emulator.

The tool is what an operator runs against the real switch with the console attached, so its refusals and its
cleanup are tested here: it must never leave a reload armed, and it must refuse to arm one when the revert would
throw an unsaved config away.
"""
import asyncio
import importlib.util
import os
import tempfile
import unittest

import tests.util  # noqa: F401  (puts agent/ on the path)

import cisco12
import cisco12_cli as cli
import pin
from tests.cisco12_emulator import Switch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("cisco12_reload_tool", os.path.join(ROOT, "tools", "cisco12-reload-test.py"))
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class ReloadToolTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = d.name
        self.said = []

    def arm(self, emulator, factory=cisco12.Switch):
        self.addCleanup(emulator.close)
        switch = factory("127.0.0.1", emulator.port, "reader", "secret", pin.Pins(self.state))
        status = asyncio.run(tool.run_arm(switch, say=lambda *a: self.said.append(" ".join(str(x) for x in a))))
        return status, "\n".join(self.said)

    def test_it_arms_the_agents_own_timer_sees_it_and_cancels_it(self):
        s = Switch()
        status, said = self.arm(s)
        self.assertEqual(status, 0, said)
        self.assertIn("reload in 5", s.typed)
        self.assertIn("reload cancel", s.typed)
        self.assertLess(s.typed.index("reload in 5"), s.typed.index("reload cancel"))
        self.assertIsNone(s.reload_minutes, "nothing is left armed")
        self.assertIn("RESULT: scheduled=True cancelled=True", said)
        # The prompts IOS asked are printed: they are what the hand test is there to capture.
        self.assertIn("Proceed with reload?", said)
        self.assertFalse(s.saved_by_reload_prompt, "the save question is answered no")

    def test_it_does_not_arm_over_an_unsaved_config(self):
        s = Switch()
        s.configured = True
        s.config.apply("", "hostname somewhere-else")   # the running config no longer is the startup config
        status, said = self.arm(s)
        self.assertEqual(status, 1, said)
        self.assertIn("REFUSED", said)
        self.assertIn("write memory", said)
        self.assertNotIn("reload in 5", s.typed)
        self.assertNotIn("somewhere-else", said, "the config text is not printed: it holds password hashes")

    def test_it_does_not_arm_when_a_reload_is_already_scheduled(self):
        s = Switch()
        s.reload_minutes = 3
        status, said = self.arm(s)
        self.assertEqual(status, 1, said)
        self.assertNotIn("reload in 5", s.typed)
        self.assertEqual(s.reload_minutes, 3, "a reload somebody else armed is not cancelled")

    def test_a_refused_reload_in_still_ends_with_a_cancel_and_is_not_a_pass(self):
        s = Switch(refuse=("reload in 5",))
        status, said = self.arm(s)
        self.assertEqual(status, 1, said)
        self.assertIn("schedule_reload RAISED", said)
        self.assertIn("reload cancel", s.typed)
        self.assertIsNone(s.reload_minutes)

    def test_a_session_that_breaks_is_cancelled_over_a_new_one(self):
        class Flaky(cisco12.Switch):
            sessions = 0

            async def _session(self):
                conn, sess = await super()._session()
                type(self).sessions += 1
                if type(self).sessions == 1:
                    real = sess.run

                    async def run(cmd, timeout=None):
                        if cmd == "reload cancel":
                            raise cli.SessionError("the switch stopped answering")
                        return await real(cmd, timeout)
                    sess.run = run
                return conn, sess

        s = Switch()
        status, said = self.arm(s, factory=Flaky)
        self.assertEqual(status, 0, said)
        self.assertIn("cancelling over a new one", said)
        self.assertIsNone(s.reload_minutes, "the second session cancelled it")
        self.assertGreaterEqual(Flaky.sessions, 2)

    def test_the_headers_that_change_on_their_own_are_not_a_difference(self):
        running = "Building configuration...\n\nCurrent configuration : 5821 bytes\n!\nhostname a\n"
        startup = "Using 5821 out of 524288 bytes\n!\n! Last configuration change at 10:00:00 UTC Mon Jan 1 2026\nhostname a\n"
        self.assertEqual(tool.difference(running, startup), [])
        self.assertEqual(tool.difference(running + "vtp mode off\n", startup), [("+", "vtp mode off")])

    def test_the_switchs_own_self_signed_certificate_is_not_a_difference_and_a_real_change_still_is(self):
        # Found on the real 3750G: running holds the generated certificate (21 lines), startup its first line.
        running = ("hostname a\n!\ncrypto pki certificate chain TP-self-signed-1\n certificate self-signed 01\n"
                   "  30820248 308201B1\n  quit\n!\nvtp mode off\n")
        startup = "hostname a\n!\ncrypto pki certificate chain TP-self-signed-1\n certificate self-signed 01\n!\nvtp mode off\n"
        self.assertEqual(tool.difference(running, startup), [])
        self.assertEqual(tool.difference(running.replace("vtp mode off", "vtp mode server"), startup),
                         [("-", "vtp mode off"), ("+", "vtp mode server")])

"""tools/sg300-reload-test.py: the hand test of the SG300's watchdog, run against the emulator.

The tool is what an operator runs against the real switch with the console attached, so its refusals and its
cleanup are tested here: it must never leave a reload armed, and it must refuse to arm one when the revert would
throw an unsaved config away. Read off the real switch (2026-12-30): `reload in <1-999>`, `reload cancel` and
`show reload` exist, and `show reload` says "Scheduled-reload is not configured." when nothing is waiting.
"""
import asyncio
import importlib.util
import os
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)

from tests.emulator.sg300 import Sg300
from tests.test_sg300_controller import Backend

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("sg300_reload_tool", os.path.join(ROOT, "tools", "sg300-reload-test.py"))
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class ReloadToolTest(unittest.TestCase):
    def setUp(self):
        self.said = []

    def arm(self, switch, **env):
        b = Backend(self, switch, SG300_ROLLBACK="5", **env).backend
        status = asyncio.run(tool.run_arm(b, say=lambda *a: self.said.append(" ".join(str(x) for x in a))))
        return status, "\n".join(self.said), b

    def test_it_arms_the_agents_own_watchdog_sees_it_and_cancels_it(self):
        s = Sg300(user="reader", password="secret")
        status, said, _ = self.arm(s)
        self.assertEqual(status, 0, said)
        self.assertIn("reload in 5", s.typed)
        self.assertIn("reload cancel", s.typed)
        self.assertLess(s.typed.index("reload in 5"), s.typed.index("reload cancel"))
        self.assertEqual(s.reloads, [], "nothing is left armed")
        self.assertIn("RESULT: scheduled=True cancelled=True", said)
        self.assertIn("Do you want to continue", said, "the question the switch asked is printed")
        self.assertNotIn("cancelling once more", said, "the agent's own _disarm did the cancel")
        # `reload` is an EXEC command: it is never sent from the configuration mode.
        for command, mode in zip(s.typed, s.modes):
            if command.startswith("reload"):
                self.assertNotIn("config", str(mode))

    def test_it_does_not_arm_over_an_unsaved_config(self):
        s = Sg300(user="reader", password="secret")
        s.running = s.running.replace("\nend", "\nhostname somewhere-else\nend") if "\nend" in s.running \
            else s.running + "\nhostname somewhere-else\n"
        status, said, _ = self.arm(s)
        self.assertEqual(status, 1, said)
        self.assertIn("REFUSED", said)
        self.assertIn("copy running-config startup-config", said)
        self.assertNotIn("reload in 5", s.typed)
        self.assertNotIn("somewhere-else", said, "the config text is not printed: it holds password hashes")

    def test_it_does_not_arm_when_a_reload_is_already_scheduled(self):
        s = Sg300(user="reader", password="secret")
        s.reloads = ["3"]
        status, said, _ = self.arm(s)
        self.assertEqual(status, 1, said)
        self.assertNotIn("reload in 5", s.typed)
        self.assertEqual(s.reloads, ["3"], "a reload somebody else armed is not cancelled")

    def test_a_refused_reload_in_is_not_a_pass(self):
        s = Sg300(user="reader", password="secret", refuse={"reload in 5": "% Invalid input detected at '^' marker."})
        status, said, _ = self.arm(s)
        self.assertEqual(status, 1, said)
        self.assertIn("scheduled=False", said)
        self.assertEqual(s.reloads, [])

    def test_a_cancel_the_agent_did_not_make_is_made_over_a_new_session(self):
        s = Sg300(user="reader", password="secret")
        b = Backend(self, s, SG300_ROLLBACK="5").backend
        with mock.patch.object(b, "_disarm", lambda armed: None):          # the agent's own cancel failed
            status = asyncio.run(tool.run_arm(b, say=lambda *a: self.said.append(" ".join(str(x) for x in a))))
        said = "\n".join(self.said)
        self.assertEqual(status, 0, said)
        self.assertIn("cancelling once more over a new session", said)
        self.assertEqual(s.reloads, [], "the second cancel took it off")

    def test_a_cancel_that_never_works_is_reported_loudly(self):
        s = Sg300(user="reader", password="secret", refuse={"reload cancel": "% Invalid input detected at '^' marker."})
        status, said, _ = self.arm(s)
        self.assertEqual(status, 1, said)
        self.assertIn("THE RELOAD MAY STILL BE ARMED", said)
        self.assertIn("reload cancel", said)

    def test_what_is_scheduled(self):
        self.assertFalse(tool.is_scheduled("Scheduled-reload is not configured."))
        self.assertFalse(tool.is_scheduled(""))
        self.assertTrue(tool.is_scheduled("Reload scheduled in 5 minutes"))
        self.assertTrue(tool.is_scheduled("Scheduled-reload in 00:05"))

"""A simulated user-EXEC switch. SSH and switch-side power are never contacted."""

from contextlib import asynccontextmanager
import unittest
from unittest import mock

import asyncssh

import tests.util  # noqa: F401
from iosxe_power import PowerError
from iosxe_trigger import CycleTrigger


PORT = "GigabitEthernet3/0/31"
SHOW = "show privilege\n"
CYCLE = "dgmcyclep31\n"


class FakeSwitch:
    repin = False

    def __init__(self):
        self.key = asyncssh.generate_private_key("ssh-ed25519")
        self.pin = self.key.get_fingerprint("sha256")
        self.host = "lab>"
        self.banner = "Lab switch\r\nlab>"
        self.privilege = "show privilege\r\nCurrent privilege level is 1\r\n"
        self.ack = "dgmcyclep31\r\nDG31AUTO\r\n"
        self.writes, self.logins, self.text = [], [], ""
        self.stdin = self.stdout = self
        self.check, self.mismatch = mock.Mock(), mock.Mock()

    def expected(self, ident):
        return self.key.export_public_key().decode().strip()

    @asynccontextmanager
    async def ssh(self, host, port, **kwargs):
        self.logins.append((host, port, kwargs))
        yield self

    async def create_process(self, **kwargs):
        self.text = self.banner
        return self

    def write(self, line):
        self.writes.append(line)
        self.text = {SHOW: self.privilege, CYCLE: self.ack}[line] + self.host

    async def read(self, size):
        # Split the echo and output across several packets.
        result, self.text = self.text[:4], self.text[4:]
        return result


class TriggerTest(unittest.TestCase):
    def setUp(self):
        self.sw = FakeSwitch()
        self.agent = self.make(self.sw.pin)
        self.armed = []

    def make(self, fingerprint):
        return CycleTrigger("192.0.2.5", "operator", "test", self.sw, fingerprint, port=2222)

    def arm(self):
        self.armed.append(self.sw.writes.copy())

    def test_verified_user_mode_exactly_one_trigger(self):
        self.assertIsNone(self.agent.trigger(PORT, self.arm))
        self.assertEqual(self.armed, [[SHOW]])
        self.assertEqual(self.sw.writes, [SHOW, CYCLE])
        self.sw.check.assert_called_once()
        self.assertEqual(self.sw.logins, [("192.0.2.5", 2222, dict(
            username="operator", password="test", config=None, agent_path=None,
            client_keys=None, preferred_auth="password"))])
        self.assertFalse(hasattr(self.agent, "set_mode"))

    def test_invalid_port_or_missing_callback_never_connects(self):
        for port in (None, 31, "Gi3/0/31", PORT + "\n", PORT + " ", PORT + ";end", "GigabitEthernet0/0",
                     "GigabitEthernet3/1/1", "GigabitEthernet3/0/01", "GigabitEthernet3/0/49"):
            with self.subTest(port=port), self.assertRaises(PowerError):
                self.agent.trigger(port, self.arm)
        for callback in (None, "arm", mock.AsyncMock()):
            with self.assertRaises(PowerError):
                self.agent.trigger(PORT, callback)
        self.assertFalse(self.sw.logins)

    def test_wrong_or_untrusted_key_refused_before_authentication(self):
        other = asyncssh.generate_private_key("ssh-ed25519").get_fingerprint("sha256")
        with self.assertRaises(PowerError):
            self.make(other).trigger(PORT, self.arm)
        self.sw.repin = True
        with self.assertRaises(PowerError):
            self.agent.trigger(PORT, self.arm)
        self.assertFalse(self.sw.logins)
        self.assertFalse(self.armed)

    def test_privilege_change_unknown_user_or_missing_echo_never_arms(self):
        for banner in ("lab#", "lab(config)>", "Password:"):
            self.sw.banner = banner
            with self.subTest(banner=banner), self.assertRaises(PowerError):
                self.agent.trigger(PORT, self.arm)
        self.assertFalse(self.sw.writes)
        self.sw.banner = "lab>"
        for host in ("lab#", "lab(config)#", "other>"):
            self.sw.host = host
            with self.subTest(host=host), self.assertRaises(PowerError):
                self.agent.trigger(PORT, self.arm)
        self.sw.host = "lab>"
        for output in ("show privilege\r\nCurrent privilege level is 15\r\n",
                       "Current privilege level is 1\r\n", "show privilege\r\n% Denied\r\n"):
            self.sw.privilege = output
            with self.subTest(output=output), self.assertRaises(PowerError):
                self.agent.trigger(PORT, self.arm)
        self.assertFalse(self.armed)
        self.assertEqual(set(self.sw.writes), {SHOW})

    def test_failed_journal_and_short_deadline_never_send_trigger(self):
        for callback in (mock.Mock(side_effect=OSError("private detail")), lambda: False):
            with self.assertRaises(PowerError) as caught:
                self.agent.trigger(PORT, callback)
            self.assertNotIn("private detail", str(caught.exception))
        with mock.patch("iosxe_trigger.TIMEOUT", 12), self.assertRaises(PowerError):
            self.agent.trigger(PORT, self.arm)
        self.assertFalse(self.armed)
        self.assertEqual(self.sw.writes, [SHOW] * 3)

    def test_unconfirmed_result_never_retried_or_exposed(self):
        for ack in ("", "DG31AUTO\r\n", "dgmcyclep31\r\nDG30AUTO\r\n",
                    "dgmcyclep31\r\nDG31AUTO\r\nDG31AUTO\r\n",
                    "dgmcyclep31\r\nDG31AUTO\r\n% private detail\r\n"):
            self.sw.writes.clear()
            self.sw.ack = ack
            with self.subTest(ack=ack), self.assertRaises(PowerError) as caught:
                self.agent.trigger(PORT, self.arm)
            self.assertNotIn("private detail", str(caught.exception))
            self.assertEqual(self.sw.writes, [SHOW, CYCLE])
        self.assertEqual(len(self.armed), 5)

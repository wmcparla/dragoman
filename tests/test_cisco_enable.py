"""Privileged EXEC on the IOS XE backend, with a simulated SSH process."""

import asyncio
import os
import tempfile
import unittest
from unittest import mock

from tests.test_cisco_snmp import ENV
from tests.test_drift import FakeIOS
import cisco
import cisco_session as session
import discover
import settings
import web


SECRET = "enable-test-value"


class EnableTest(unittest.TestCase):
    def test_optional_secret_is_separate_and_hidden(self):
        env = dict(ENV, CISCO_ENABLE_PW=SECRET, CISCO_SNMP_COMMUNITY="snmp-test-value")
        self.assertTrue(settings.BY_NAME["CISCO_ENABLE_PW"].secret)
        self.assertEqual(settings.validate(env), ([], []))
        self.assertEqual(settings.validate(dict(env, CISCO_ENABLE_PW="")), ([], []))
        self.assertEqual(web.App.switch_passwords(None, env), [env["CISCO_PW"]])
        for bad in (env["CISCO_SNMP_COMMUNITY"], SECRET + "\nexit", SECRET + "\x1b", SECRET * 20, " " + SECRET):
            with self.subTest(bad=bad):
                errors, _ = settings.validate(dict(env, CISCO_ENABLE_PW=bad))
                self.assertTrue(errors)
                self.assertNotIn(bad, str(errors))
                self.assertNotIn(SECRET, str(errors))

    def test_explicit_reuse_warns_without_exposing_the_password(self):
        env = dict(ENV, CISCO_PW=SECRET, CISCO_ENABLE_PW=SECRET, CISCO_SNMP_COMMUNITY="snmp-test-value")
        errors, warnings = settings.validate(env)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("CISCO_ENABLE_PW", warnings[0])
        self.assertNotIn(SECRET, warnings[0])
        self.assertTrue(settings.validate(dict(env, CISCO_SNMP_COMMUNITY=SECRET))[0])

    def test_discovery_uses_only_the_password_for_this_switch(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CISCO_ENABLE_PW=SECRET):
            for extra in ({}, {"CISCO_ENABLE_PW": ""}, {"CISCO_ENABLE_PW": "another-value"}):
                with discover.backend(ENV | extra, d) as backend:
                    self.assertEqual(backend.enable_password, extra.get("CISCO_ENABLE_PW", ""))
                self.assertEqual(os.environ["CISCO_ENABLE_PW"], SECRET)

    def test_no_password_no_enable(self):
        for setting in ("", SECRET):
            proc = FakeIOS()
            asyncio.run(session.Session(proc).start(setting))
            self.assertEqual(proc.typed, [])
        for setting in ("", SECRET + "\nexit"):
            proc = FakeIOS()
            proc.pending = ["sw1>"]
            with self.assertRaises(session.SessionError):
                asyncio.run(session.Session(proc).start(setting))
            self.assertEqual(proc.typed, [])

    def test_open_enables_before_disabling_paging_and_preserves_echo_handling(self):
        for reader in ("restconf", "snmp"):
            env = dict(ENV, CISCO_ENABLE_PW=SECRET, CISCO_READ=reader)
            if reader == "restconf":
                del env["CISCO_SNMP_COMMUNITY"]
            with self.subTest(reader=reader), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env, clear=True):
                backend = cisco.CiscoBackend(d)
                proc = FakeIOS(chunk=1, errors={"show clock": "noon"})
                proc.pending = ["sw1>"]

                def line(cmd):
                    if cmd == "enable":
                        proc.typed.append(cmd)
                        proc.pending.append("enable\r\nPassword: ")
                    elif cmd == SECRET:
                        proc.typed.append(cmd)
                        proc.pending.append("\r\nsw1#")
                    else:
                        FakeIOS._line(proc, cmd)

                proc._line = line
                conn = mock.Mock(create_process=mock.AsyncMock(return_value=proc))

                async def read():
                    s = await backend._open(conn)
                    return (await s.run("show clock")).output

                self.assertEqual(asyncio.run(read()), "noon")
                self.assertEqual(proc.typed, ["enable", SECRET, "terminal length 0", "show clock"])
                self.assertFalse(backend.apply_enabled or backend.save)

    def test_enable_accepted_after_its_echo_without_a_password_prompt(self):
        proc = mock.Mock()
        proc.stdout.read = mock.AsyncMock(side_effect=["sw1>", "enable\r\nsw1#"])
        asyncio.run(session.Session(proc).start(SECRET))
        proc.stdin.write.assert_called_once_with("enable\n")

    def test_refusal_does_not_send_the_password_again_on_the_next_poll(self):
        env = ENV | {"CISCO_ENABLE_PW": SECRET}
        for reply in ("\r\nPassword:", "", asyncio.TimeoutError()):
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env, clear=True):
                backend = cisco.CiscoBackend(d)
                for sent in (["enable", SECRET], []):
                    proc = mock.Mock()
                    proc.stdout.read = mock.AsyncMock(side_effect=["sw1>", "enable\r\nPassword:", reply])
                    conn = mock.Mock(create_process=mock.AsyncMock(return_value=proc))
                    with self.assertRaises(session.SessionError):
                        asyncio.run(backend._open(conn))
                    self.assertEqual(proc.stdin.write.call_args_list, [mock.call(s + "\n") for s in sent])

    def test_unexpected_answers_close_the_exchange_without_a_retry_or_transcript(self):
        challenge = "enable\r\nPassword: "
        for dialogue, sent in ((["sw1(config)>"], []), (["sw1>", "Password:"], ["enable"]),
                               (["sw1>", "sw1#"], ["enable"]),
                               (["sw1>", challenge, ""], ["enable", SECRET]),
                               (["sw1>", "enable\r\nUsername:"], ["enable"]),
                               (["sw1>", "enable\r\nOther password:"], ["enable"]),
                               (["sw1>", "enable\r\nsw1>"], ["enable"]),
                               (["sw1>", challenge, "Password:"], ["enable", SECRET]),
                               (["sw1>", challenge, challenge], ["enable", SECRET]),
                               (["sw1>", challenge, "\r\nother#"], ["enable", SECRET]),
                               (["sw1>", challenge, "\r\nsw1(config)#"], ["enable", SECRET]),
                               (["sw1>", challenge, SECRET + "\r\n% Bad secrets\r\nsw1>"], ["enable", SECRET])):
            with self.subTest(dialogue=dialogue):
                proc = mock.Mock()
                proc.stdout.read = mock.AsyncMock(side_effect=dialogue + [""])
                with self.assertRaises(session.SessionError) as error:
                    asyncio.run(session.Session(proc).start(SECRET))
                self.assertEqual(proc.stdin.write.call_args_list, [mock.call(s + "\n") for s in sent])
                self.assertNotIn(SECRET, str(error.exception))
                self.assertEqual(error.exception.tail, "")

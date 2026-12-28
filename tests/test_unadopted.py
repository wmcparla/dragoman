"""Before adoption an answer is sealed with the public default key: only one that adopts is acted on."""
import os
import tempfile
import threading
import unittest
from unittest import mock

from passlib.hash import sha512_crypt

from tests import replay
from tests.test_adopt_guard import LOGIN, OWN
import cisco
import dragoman
import inform
import routeros

OTHER = "http://198.51.100.7:8080/inform"
KEY = "6b2e1f0c9d8a7b6c5d4e3f2a1b0c9d8e"
USERS = "users.status=enabled\nusers.1.name=demo\nusers.1.password=" + sha512_crypt.using(rounds=5000).hash("pw") + "\n"
NOOP = {"inform": {"_type": "noop", "interval": 10}}


class UnadoptedTest(unittest.TestCase):
    def test_a_setparam_without_a_key_changes_nothing(self):
        for mgmt in ({"mgmt_cfg": f"mgmt.servers.1.url={OTHER}\ncfgversion=s1\n"}, {}):
            with self.subTest(mgmt=bool(mgmt)):
                step = {"inform": {"_type": "setparam", "cfgversion": "s1", "blocked_sta": "02:00:00:00:00:99",
                                   "system_cfg": USERS, **mgmt}}
                with mock.patch.object(replay.Backend, "blocked_sta") as blocked:
                    r = replay.replay(None, self, ({}, [step, NOOP]))
                self.assertFalse(r.state.get("adopted"))
                self.assertEqual(r.state.get("inform_url", dragoman.INFORM_URL), dragoman.INFORM_URL)
                self.assertNotEqual(r.state.get("cfgversion"), "s1")
                self.assertEqual(set(r.keys), {inform.DEFAULT_KEY})
                self.assertEqual(r.backend.applied, [])
                blocked.assert_not_called()
                self.assertIsNone(dragoman.AUTH.check("demo", "pw"))
                self.assertEqual(dragoman.AUTH.check("ubnt", "ubnt"), "factory")

    def test_other_answers_are_ignored(self):
        steps = [{"inform": {"_type": "cmd", "cmd": "power-cycle", "port": 1}}, {"inform": {"_type": "reboot"}},
                 {"inform": {"_type": "upgrade", "version": "9.9.9"}}, {"inform": {"_type": "setdefault"}}, NOOP]
        with mock.patch.object(replay.Backend, "reboot") as reboot:
            r = replay.replay(None, self, ({}, steps))
        reboot.assert_not_called()
        self.assertEqual(r.backend.commands, [])
        self.assertEqual(r.logs.count("answer ignored: this device is not adopted"), 4)

    def test_adoption_over_inform_takes_key_and_url(self):
        step = {"inform": {"_type": "setparam", "mgmt_cfg": f"authkey={KEY}\nmgmt.servers.1.url={OTHER}\ncfgversion=c1\n"}}
        r = replay.replay(None, self, ({}, [step, NOOP]))
        self.assertEqual((r.state["adopted"], r.state["authkey"], r.state["inform_url"]), (True, KEY, OTHER))


class AdoptedMeanwhileTest(unittest.TestCase):
    """The controller adopts over SSH while an answer to the default key is worked on."""

    def setUp(self):
        self.controllers = controllers = []

        class Controller(replay.Controller):
            def __init__(self, *args):
                super().__init__(*args)
                controllers.append(self)
        p = mock.patch.object(replay, "Controller", Controller)
        p.start()
        self.addCleanup(p.stop)

    def test_the_forged_answer_is_not_taken_as_the_controllers(self):
        kv = dragoman.kv
        for mgmt in ("", f"authkey={'ee' * 16}\n"):
            with self.subTest(mgmt=mgmt):
                done = []

                def slow_kv(text):   # as with a config so long that reading it takes a second
                    done.append(1)
                    if len(done) == 2:   # the fake controller reads it first
                        self.controllers[-1].on_adopt(dragoman.INFORM_URL, KEY)
                        self.controllers[-1].key = KEY
                    return kv(text)
                forged = {"_type": "setparam", "cfgversion": "forged", "system_cfg": USERS,
                          "mgmt_cfg": f"{mgmt}mgmt.servers.1.url={OTHER}\ncfgversion=forged\n"}
                with mock.patch.object(dragoman, "kv", slow_kv):
                    r = replay.replay(None, self, ({}, [{"inform": forged, "sealed": "default"}, NOOP]))
                self.assertEqual((r.state["adopted"], r.state["authkey"], r.state["inform_url"], r.state["cfgversion"]),
                                 (True, KEY, dragoman.INFORM_URL, "?"))
                self.assertEqual(r.backend.applied, [])
                self.assertIsNone(r.auth.check("demo", "pw"))
                self.assertIn("setparam ignored: sealed with the key before the adoption", r.logs)

    def test_ssh_does_not_wait_for_the_switch(self):
        waited = []

        def apply(backend, system_cfg):
            t = threading.Thread(target=self.controllers[-1].on_adopt, args=(OTHER, "ee" * 16), daemon=True)
            t.start()
            t.join(5)
            waited.append(t.is_alive())
            return True
        step = {"inform": {"_type": "setparam", "cfgversion": "c1", "system_cfg": USERS, "mgmt_cfg": f"authkey={KEY}\n"}}
        with mock.patch.object(replay.Backend, "apply", apply):
            r = replay.replay(None, self, ({}, [step, NOOP]))
        self.assertEqual((waited, r.state["authkey"]), ([False], KEY))


class ForgottenTest(unittest.TestCase):
    def test_a_forget_holds_the_first_push_again(self):
        for prefix, cls, ports in (("ROUTEROS", routeros.RouterOSBackend, {"PORTS": "ether1-3"}),
                                   ("CISCO", cisco.CiscoBackend, {"PORTS": "Te1/0/1-12", "UPLINK": "12"})):
            for policy in ("hold", "apply"):
                with self.subTest(prefix, policy=policy), tempfile.TemporaryDirectory() as d, \
                        mock.patch.dict(os.environ, {**{f"{prefix}_{k}": v for k, v in {**LOGIN, **ports}.items()},
                                                     f"{prefix}_APPLY": "1", "INFORM_URL": OWN, "FIRST_PUSH": policy}):
                    b = cls(d)
                    b.first.release()
                    b.forgotten()
                    self.assertEqual(b.first.held, policy == "hold")
                    self.assertEqual(cls(d).first.held, policy == "hold")   # and after a restart


if __name__ == "__main__":
    unittest.main()

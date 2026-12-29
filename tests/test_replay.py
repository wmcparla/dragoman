"""Recorded controller sequences replayed through dragoman.main() (tests/replay.py, docs/testing.md)."""
import unittest
from unittest import mock

from tests import replay
import inform
import lifecycle

KEY = "6b2e1f0c9d8a7b6c5d4e3f2a1b0c9d8e"   # the made-up authkey of the replay sequences


class AdoptionReplayTest(unittest.TestCase):
    def setUp(self):
        self.r = replay.replay("adoption.jsonl", self)

    def test_pending_informs_use_the_default_key_and_say_so(self):
        first, second = self.r.informs[:2]
        self.assertEqual(self.r.keys[:2], [inform.DEFAULT_KEY] * 2)
        self.assertTrue(first["default"] and second["default"])
        self.assertEqual(first["cfgversion"], "?")
        self.assertEqual(first["ip"], replay.DEVICE_IP)

    def test_a_switch_without_a_known_parent_port_leaves_it_out(self):
        for report in self.r.informs:
            self.assertNotIn("uplink_remote_port", report["if_table"][0])

    def test_after_set_adopt_every_inform_uses_the_new_key(self):
        self.assertEqual(self.r.keys[2:], [KEY] * 4)
        self.assertFalse(self.r.informs[2]["default"])
        self.assertEqual(self.r.state["authkey"], KEY)
        self.assertTrue(self.r.state["adopted"])
        self.assertEqual(self.r.state["inform_url"], "http://192.0.2.1:8080/inform")

    def test_each_config_reaches_the_backend_once_and_its_version_is_reported(self):
        self.assertEqual(len(self.r.backend.applied), 2)
        self.assertIn("resolv.host.1.name=usw-replay", self.r.backend.applied[1])
        self.assertIn("switch.vlan.2.id=30", self.r.backend.applied[1])
        self.assertEqual([i["cfgversion"] for i in self.r.informs],
                         ["?", "?", "?", "e82c4ad39a5afa5b", "e82c4ad39a5afa5b", "c470d26132e82d27"])
        self.assertEqual(self.r.state["cfgversion"], "c470d26132e82d27")

    def test_site_credentials_replace_the_factory_login(self):
        self.assertIsNone(self.r.auth.check("ubnt", "ubnt"))
        self.assertEqual(self.r.auth.check("replay", "replay"), "site")


class ConfigChangeReplayTest(unittest.TestCase):
    def setUp(self):
        self.r = replay.replay("config-change.jsonl", self)

    def test_saved_config_is_applied_at_start_then_the_change(self):
        start, change = self.r.backend.applied
        self.assertIn("switch.port.8.name=Port 8", start)
        self.assertIn("switch.port.8.name=Office AP", change)

    def test_reported_version_follows_the_change(self):
        self.assertEqual([i["cfgversion"] for i in self.r.informs][:3],
                         ["3b47b8147d6ef115", "3b47b8147d6ef115", "6ae7eaa5899d21f6"])
        self.assertEqual(set(self.r.keys), {KEY})

    def test_a_config_a_dry_run_took_is_held_once_changes_are_on(self):
        """The version is not reported any more, so the controller shows Provisioning (issue #159)."""
        with mock.patch.object(replay.Backend, "apply", return_value=lifecycle.HELD):
            r = replay.replay("config-change.jsonl", self)
        self.assertEqual({i["cfgversion"] for i in r.informs}, {"?"})
        self.assertIn("held", r.informs[-1]["commit_errors"])

    def test_locate_reaches_the_backend_and_the_inform(self):
        self.assertEqual(self.r.backend.commands, ["set-locate", "unset-locate"])
        self.assertEqual([i["locating"] for i in self.r.informs], [False, False, False, False, True, True, False])


class ForgetReplayTest(unittest.TestCase):
    def setUp(self):
        self.r = replay.replay("forget.jsonl", self)

    def test_setdefault_returns_to_the_default_key_and_factory_login(self):
        self.assertEqual(self.r.keys, [KEY, KEY, inform.DEFAULT_KEY, inform.DEFAULT_KEY])
        after = self.r.informs[2]
        self.assertTrue(after["default"])
        self.assertEqual(after["cfgversion"], "?")
        self.assertEqual(self.r.state, {"authkey": inform.DEFAULT_KEY, "cfgversion": "?", "adopted": False,
                                        "inform_url": self.r.state["inform_url"]})
        self.assertEqual(self.r.auth.check("ubnt", "ubnt"), "factory")
        self.assertIn("forgetting the adoption", self.r.logs)


class HarnessTest(unittest.TestCase):
    def test_an_inform_under_the_wrong_key_fails_the_replay(self):
        ctl = replay.Controller([{"inform": 404}], KEY, "02:00:00:00:00:01")
        packet = inform.encode(b'{"mac": "02:00:00:00:00:01"}', "02:00:00:00:00:01", inform.DEFAULT_KEY)
        with self.assertRaisesRegex(AssertionError, "not encrypted with the key the controller expects"):
            ctl.post("http://192.0.2.1:8080/inform", packet)


if __name__ == "__main__":
    unittest.main()

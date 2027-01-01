"""Validate the optional single-device IOS XE power cycle before starting the agent."""

import unittest

from tests.test_iosxe_poe import ENV
import settings


TARGET = "401/1.8/02:00:00:00:00:0A"
BASE = dict(ENV, DEVICE_BACKEND="snmp", DEVICE_MAC="02:00:00:00:00:01")
PINNED = dict(BASE, IOSXE_POE_ACTIONS="cycle", IOSXE_POE_PORTS="1", IOSXE_POE_CYCLE_TARGET=TARGET)


class CycleSettings(unittest.TestCase):
    def test_explicit_pin_and_ordinary_unpinned_modes(self):
        # The simulated switch maps Gi3/0/1 to PSE 1.8. The two numbering systems are independent.
        self.assertEqual(settings.validate(PINNED), ([], []))
        self.assertIsNone(settings.BY_NAME["IOSXE_POE_CYCLE_TARGET"].default)
        for mode in ("mode", "cycle", "both"):
            with self.subTest(mode=mode):
                self.assertEqual(settings.validate(dict(BASE, IOSXE_POE_ACTIONS=mode)), ([], []))

    def test_refuse_invalid_or_ambiguous_target(self):
        for target in ("", TARGET + " ", TARGET + "," + TARGET, TARGET.lower()[:-1], "401/1.8",
                       "0" + TARGET, "2147483648/1.8/02:00:00:00:00:0a", TARGET.replace("1.8", "65536.8"),
                       TARGET.replace("1.8", "1.0"), "401/1.8/00:00:00:00:00:00", "401/1.8/03:00:00:00:00:0a"):
            with self.subTest(target=target):
                errors, _ = settings.validate(dict(PINNED, IOSXE_POE_CYCLE_TARGET=target))
                self.assertIn("IOSXE_POE_CYCLE_TARGET", " ".join(errors))

    def test_requires_explicit_cycle_only_and_one_mapped_edge_port(self):
        bad = {"IOSXE_POE_CONTROL": (None, "0"), "IOSXE_POE_APPLY": (None, "0"),
               "IOSXE_POE_ACTIONS": (None, "both", "mode"), "IOSXE_POE_PORTS": (None, "1,2", "3", "4"),
               "FIRST_PUSH": ("apply",), "SNMP_POE": ("0",), "IOSXE_POE_MEMBER": (None,)}
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    env = PINNED.copy()
                    if value is None:
                        del env[key]
                    else:
                        env[key] = value
                    errors, _ = settings.validate(env)
                    self.assertIn(key, " ".join(errors))

    def test_eem_is_opt_in_and_requires_a_valid_pin(self):
        self.assertEqual(settings.BY_NAME["IOSXE_POE_EEM"].default, "0")
        self.assertEqual(settings.validate(dict(BASE, IOSXE_POE_EEM="0")), ([], []))
        self.assertEqual(settings.validate(dict(PINNED, IOSXE_POE_EEM="1")), ([], []))
        for flag in ("", "true", "2"):
            with self.subTest(flag=flag):
                errors, _ = settings.validate(dict(PINNED, IOSXE_POE_EEM=flag))
                self.assertIn("IOSXE_POE_EEM", " ".join(errors))
        env = dict(BASE, IOSXE_POE_EEM="1", IOSXE_POE_ACTIONS="cycle", IOSXE_POE_PORTS="1")
        for target in (None, "", "invalid"):
            with self.subTest(target=target):
                errors, _ = settings.validate(env if target is None else dict(env, IOSXE_POE_CYCLE_TARGET=target))
                self.assertIn("IOSXE_POE_CYCLE_TARGET", " ".join(errors))

    def test_eem_cannot_relax_cycle_or_ssh_checks(self):
        for key in ("IOSXE_POE_USER", "IOSXE_POE_PASSWORD", "IOSXE_POE_HOST_KEY",
                    "IOSXE_POE_CONTROL", "IOSXE_POE_APPLY", "IOSXE_POE_PORTS", "IOSXE_POE_ACTIONS"):
            with self.subTest(key=key):
                env = dict(PINNED, IOSXE_POE_EEM="1")
                del env[key]
                self.assertIn(key, " ".join(settings.validate(env)[0]))
        for key, value in (("IOSXE_POE_ACTIONS", "mode"), ("IOSXE_POE_ACTIONS", "both"),
                           ("IOSXE_POE_PORTS", "1,2"), ("IOSXE_POE_HOST_KEY", "auto"), ("CISCO_REPIN", "1")):
            with self.subTest(key=key, value=value):
                env = dict(PINNED, IOSXE_POE_EEM="1", **{key: value})
                self.assertIn(key, " ".join(settings.validate(env)[0]))

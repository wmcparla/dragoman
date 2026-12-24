"""The hardware identity per model (agent/identity.py)."""
import glob
import os
import re
import unittest

from tests import util
import dragoman
import identity

STATE = {"adopted": True, "cfgversion": "1", "authkey": "0" * 32, "inform_url": "http://192.0.2.1:8080/inform"}


class Identity(unittest.TestCase):
    def payload(self, model):
        before, dragoman.MODEL = dragoman.MODEL, model
        try:
            return dragoman.payload(dict(STATE), dragoman.Ports(), "192.0.2.10")
        finally:
            dragoman.MODEL = before

    def test_model_read_from_a_real_unit(self):
        msg = self.payload("US24PRO2")
        self.assertEqual({k: msg[k] for k in ("bootrom_version", "board_rev", "manufacturer_id", "required_version",
                                              "required_versions", "kernel_version", "architecture")},
                         {"bootrom_version": "usw-USHR3_v1.0.14.66-g3d8dea0d", "board_rev": 9, "manufacturer_id": 4,
                          "required_version": "4.0.37", "required_versions": ["4.0.37"], "kernel_version": "3.6.5",
                          "architecture": "armv7l"})

    def test_unread_fields_are_left_out(self):
        msg = self.payload("USL8LP")
        self.assertEqual(msg["bootrom_version"], "usw-US_v1.0.38.92-gea489685")
        self.assertEqual(msg["architecture"], "mips")
        for key in ("board_rev", "manufacturer_id", "required_version", "required_versions"):
            self.assertNotIn(key, msg)

    def test_model_not_listed(self):
        msg = self.payload("NOSUCH")
        self.assertEqual(msg["bootrom_version"], "unknown")
        for key in ("board_rev", "manufacturer_id", "kernel_version", "architecture"):
            self.assertNotIn(key, msg)

    def test_every_unit_has_a_family(self):
        self.assertEqual(set(identity._UNITS) - set(identity._FAMILY_OF), set())
        self.assertEqual(set(identity._MODELS), set(identity._FAMILIES))

    def test_the_example_models_are_listed(self):
        for path in glob.glob(os.path.join(util.ROOT, "examples", "*.env")):
            with open(path) as fh:
                for model in re.findall(r"^DEVICE_MODEL=(\S+)", fh.read(), re.M):
                    with self.subTest(path=os.path.basename(path)):
                        self.assertIn(model, identity._FAMILY_OF)

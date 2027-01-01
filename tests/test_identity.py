"""The hardware identity per model (agent/identity.py)."""
import glob
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from tests import util
import discover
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
                                              "kernel_version", "architecture")},
                         {"bootrom_version": "usw-USHR3_v1.0.14.66-g3d8dea0d", "board_rev": 9, "manufacturer_id": 4,
                          "required_version": "4.0.37", "kernel_version": "3.6.5",
                          "architecture": "armv7l"})

    def test_guessed_board_and_maker_come_from_the_relative(self):
        msg = self.payload("USL8LP")
        self.assertEqual(msg["bootrom_version"], "usw-US_v1.0.38.92-gea489685")
        self.assertEqual((msg["board_rev"], msg["manufacturer_id"]), (14, 86))
        self.assertNotIn("required_version", msg)   # not guessed

    def test_a_reading_beats_a_guess(self):
        got = identity.fields("US24P250")   # board read, maker not
        self.assertEqual((got["board_rev"], got["manufacturer_id"]), (7, 71))

    def test_firmware_not_read(self):
        got = identity.fields("USWPXG24P")
        self.assertEqual((got["bootrom_version"], got["board_rev"], got["manufacturer_id"]), ("unknown", 10, 52))

    def test_every_listed_model_has_a_board_and_a_maker(self):
        for model in identity._FAMILY_OF:
            with self.subTest(model=model):
                self.assertLessEqual({"board_rev", "manufacturer_id"}, set(identity.fields(model)))
        for read in identity._GUESSED:
            self.assertNotIn(None, identity._UNITS[read])

    def test_model_not_listed(self):
        msg = self.payload("NOSUCH")
        self.assertEqual(msg["bootrom_version"], "unknown")
        for key in ("board_rev", "manufacturer_id", "kernel_version", "architecture"):
            self.assertNotIn(key, msg)

    def test_part_number_as_the_real_switch_sends_it(self):
        got = identity.fields("USL8A")
        self.assertEqual((got["bomrev"], got["bomrev_id"]), ("113-03138-14", "000c420e"))

    def test_ids_are_stable_and_the_devices_own(self):
        a, again, b = (identity.common(m, "192.0.2.10", 0, 0) for m in ("02:00:00:00:00:ff", "02:00:00:00:00:ff",
                                                                        "02:00:00:00:01:00"))
        self.assertEqual(a, again)
        for key in ("anon_id", "hash_id", "service_mac"):
            self.assertNotEqual(a[key], b[key])
        self.assertEqual(a["service_mac"], "02:00:00:00:01:00")

    def test_uptime_text(self):
        self.assertEqual(identity.uptime_text(2910295), "33d16h24m55s")
        self.assertEqual(identity.uptime_text(77712), "21h35m12s")
        self.assertEqual(identity.uptime_text(5), "5s")

    def test_network_is_read(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(identity.network(root), {"ipv6": []})
            os.makedirs(os.path.join(root, "proc/net"))
            for name, text in {"route": "Iface Dest Gw\nbr 00000000 010200C0 0003 0 0 0 00000000 0 0 0\n",
                               "arp": "IP HW Flags MAC\n192.0.2.1 0x1 0x2 02:00:00:00:00:01 * br\n",
                               "if_inet6": "20010db8000000000000000000000001 02 40 00 80 br\n"
                                           "00000000000000000000000000000001 01 80 10 80 lo\n"}.items():
                with open(os.path.join(root, "proc/net", name), "w") as fh:
                    fh.write(text)
            self.assertEqual(identity.network(root), {"gateway_ip": "192.0.2.1", "gateway_mac": "02:00:00:00:00:01",
                                                      "ipv6": ["2001:db8::1/64"]})

    def test_the_on_switch_agents_copy_is_current(self):
        with open(os.path.join(util.ROOT, "switch/internal/identity/models.json")) as fh:
            self.assertEqual(json.load(fh), {m: identity.fields(m) for m in [*identity.MODELS, ""]},
                             "run python3 tools/identity-json.py")

        with open(os.path.join(util.ROOT, "switch/internal/identity/ports.json")) as fh:
            self.assertEqual(json.load(fh), identity._COUNT, "run python3 tools/identity-json.py")

    def test_lines_about_ports_the_model_does_not_have(self):
        cfg = ("switch.vlan.2.mode=tagged\nswitch.port.26.name=a\rb\nswitch.port.27.name=b\nswitch.vlan.2.port.27.mode=exclude\n"
               "switch.stp.status=enabled\n")
        cut = "switch.vlan.2.mode=tagged\nswitch.port.26.name=a\rb\nswitch.stp.status=enabled\n"
        for model, sysid, want in (("US24PRO2", None, cut), ("made up", 60215, cut), ("US24PRO2", 60263, cfg), ("US48PRO", None, cfg),
                                   ("made up", None, cfg), ("made up", 1, cfg)):
            with self.subTest(model=model, sysid=sysid):
                self.assertEqual(identity.of_the_model(cfg, model, sysid), want)

    def test_a_backend_gets_the_config_of_its_model(self):
        for model, want in (("US24PRO2", "switch.port.26.name=a"), ("US48PRO", "switch.port.26.name=a\nswitch.port.27.name=b")):
            backend = mock.Mock(model=(model, "", 1))
            with mock.patch.dict(os.environ), self.subTest(model=model):
                for name in ("DEVICE_MODEL", "DEVICE_SYSID"):
                    os.environ.pop(name, None)
                self.assertIs(dragoman.apply_config(backend, "switch.port.26.name=a\nswitch.port.27.name=b"), backend.apply.return_value)
            backend.apply.assert_called_once_with(want)

    def test_the_models_setup_offers_have_these_ports(self):
        for count, code, _, sysid in (*discover.MODELS, *discover.TWINS.values()):
            self.assertEqual(identity.port_count(code, sysid), count, code)

    def test_every_unit_has_a_family(self):
        self.assertEqual(set(identity._UNITS) - set(identity._FAMILY_OF), set())
        self.assertEqual(set(identity._MODELS), set(identity._FAMILIES))

    def test_the_example_models_are_listed(self):
        for path in glob.glob(os.path.join(util.ROOT, "examples", "*.env")):
            with open(path) as fh:
                for model in re.findall(r"^DEVICE_MODEL=(\S+)", fh.read(), re.M):
                    with self.subTest(path=os.path.basename(path)):
                        self.assertIn(model, [*identity._FAMILY_OF, *identity.ACCESS_POINTS, "UXG"])   # and a gateway

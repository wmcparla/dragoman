"""The ICX 08.0.95 command reference and traffic guide's physical-port limits, without a switch."""
import re
import unittest

from tests.util import fixture
import fastiron_limits as limits
import portcfg


class Limits(unittest.TestCase):
    def test_packet_limits_need_support_on_the_actual_model(self):
        version = "    SW: Version 08.0.95jT211\n  HW: Stackable ICX{}-24P\n"
        for model, features in ((7150, {"storm-control", "egress-rate-limit"}), (7250, {"egress-rate-limit"}),
                                (7450, {"egress-rate-limit"}), (7550, set()), (7650, {"storm-control", "egress-rate-limit"}),
                                (7750, {"storm-control"}), (7850, {"storm-control", "egress-rate-limit"}), (6450, set())):
            with self.subTest(model=model):
                self.assertEqual(limits.supported(version.format(model)), features)
        self.assertFalse(limits.supported(fixture("fastiron/version.txt")))
        self.assertFalse(limits.supported("SW: Version 08.0.95\nSSH@ICX7150-24P#"))
        self.assertFalse(limits.supported(version.format(7150).replace("08.0.95", "09.0.10")))
        self.assertFalse(limits.supported(version.format(7150) + "SW: Version 08.0.90\n"))

    def test_the_stack_and_its_members_count_not_pluggable_modules(self):
        text = ("SW: Version 08.0.95qT213\nHW: Stackable ICX7850-32Q\n"
                "UNIT 1: SL 1: ICX7850-32Q-L3-BASE 12-port Management Module\n"
                "UNIT 1: SL 2: ICX7800-12X100G 12-port 1200G Module\n")
        self.assertEqual(limits.supported(text), {"egress-rate-limit", "storm-control"})
        self.assertFalse(limits.supported(text + "UNIT 2: SL 1: ICX7250-24P 24-port Management Module\n"))

    def test_changes_use_the_old_numbers_and_keep_other_classes(self):
        storm, egress = limits.read(["broadcast limit 1", "multicast limit 8388607", "rate-limit output shaping 1304"])
        old = portcfg.Port(storm=storm, egress=egress)
        new = old._replace(storm=frozenset({"broadcast rate 8", "multicast rate 8388607"}), egress=1408)
        self.assertEqual(limits.steps(old, new), ["no broadcast limit 1", "broadcast limit 8",
                                                 "no rate-limit output shaping 1304", "rate-limit output shaping 1408"])
        self.assertEqual(limits.steps(new, old), ["no broadcast limit 8", "broadcast limit 1",
                                                 "no rate-limit output shaping 1408", "rate-limit output shaping 1304"])

    def test_unrestorable_policies_do_not_look_like_no_limit(self):
        for line in ("broadcast limit 100 kbps", "multicast limit 96 kbps log", "unknown-unicast limit 400 pps",
                     "broadcast limit 0", "multicast limit 8388608", "broadcast limit 10\nend"):
            self.assertEqual(limits.read([line]), (None, 0))
        self.assertEqual(limits.read(["multicast limit 1", "multicast limit 2"]), (None, 0))
        self.assertEqual(limits.read(["rate-limit output shaping 8", "rate-limit output shaping 16"]), (frozenset(), None))
        for line in ("no broadcast limit", "multicast limit 96 kbps", "broadcast limit 100\nend", "unicast limit 5",
                     "rate-limit input fixed 50", "rate-limit output shaping 500 priority 7", "no rate-limit output shaping"):
            self.assertIsNone(re.fullmatch(limits.ALLOWED, line))

    def test_only_whole_packet_rates_in_range(self):
        fields = {"switch.port.1.stormctrl." + k: v for k, v in (("status", "enabled"), ("type", "rate"),
                                                                  ("ucast", "1"), ("mcast", "8388607"))}
        self.assertEqual(limits.storm(fields, 1, None, []), {"unicast rate 1", "multicast rate 8388607"})
        for value in ("0", "8388608", "1.5", "-2", "１", "42; end"):
            self.assertIsNone(limits.storm({**fields, "switch.port.1.stormctrl.bcast": value}, 1, None, []))
        self.assertIsNone(limits.storm({**fields, "switch.port.1.stormctrl.type": "level"}, 1, None, []))

    def test_missing_or_empty_rates_do_not_clear_storm_control(self):
        fields = {"switch.port.1.stormctrl.status": "enabled", "switch.port.1.stormctrl.type": "rate"}
        self.assertIsNone(limits.storm(fields, 1, frozenset(), []))
        self.assertIsNone(limits.storm({**fields, "switch.port.1.stormctrl.bcast": ""}, 1, frozenset(), []))

    def test_egress_rounds_up_in_the_ports_units_or_is_out_of_range(self):
        for fast, requested, actual in ((False, 1, 8), (False, 1300, 1304), (False, 999936, 999936), (False, 999937, None),
                                        (True, 8, 128), (True, 129, 256), (True, 10000000, 10000000), (True, 10000001, None)):
            with self.subTest(fast=fast, requested=requested):
                self.assertEqual(limits.shaping({"switch.port.1.egress_rate_limit_kbps": str(requested)}, 1, fast, 0, []), actual)

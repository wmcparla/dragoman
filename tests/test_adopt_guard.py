"""Every backend that can change its switch refuses a stranger's adoption while it applies (seed.FirstPush.refusal,
docs/seed.md, "Adoption with applying on"); the read-only ones have nothing to refuse."""
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import cisco
import edgeswitch
import fastiron
import horaco
import junos
import netgear_nsdp
import routeros
import sg350
import snmp
import swos
import tplink
import zyxel

LOGIN = {"HOST": "192.0.2.9", "USER": "u", "PW": "p"}
WRITING = {
    "CISCO": (cisco.CiscoBackend, {**LOGIN, "PORTS": "Te1/0/1-12", "UPLINK": "12"}),
    "ROUTEROS": (routeros.RouterOSBackend, {**LOGIN, "PORTS": "ether1-3"}),
    "SWOS": (swos.SwosBackend, {**LOGIN, "UPLINK": "1"}),
    "TPLINK": (tplink.TplinkBackend, {**LOGIN, "UPLINK": "8"}),
    "NETGEAR_NSDP": (netgear_nsdp.NetgearNsdpBackend, {"HOST": "192.0.2.9", "PW": "p", "UPLINK": "8"}),
    "ZYXEL": (zyxel.ZyxelBackend, {**LOGIN, "UPLINK": "8"}),
    "JUNOS": (junos.JunosBackend, {**LOGIN, "PORTS": "ge-0/0/0"}),
}
READING = {
    "EDGESWITCH": (edgeswitch.EdgeSwitchBackend, LOGIN),
    "FASTIRON": (fastiron.FastIronBackend, LOGIN),
    "HORACO": (horaco.HoracoBackend, LOGIN),
    "SG350": (sg350.SG350Backend, LOGIN),
    "SNMP": (snmp.SnmpBackend, {"HOST": "192.0.2.9", "COMMUNITY": "c"}),
}
OWN, OTHER = "http://192.0.2.5:8080/inform", "http://198.51.100.7:8080/inform"


class AdoptGuardTest(unittest.TestCase):
    def make(self, prefix, cls, settings, **env):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.dict(os.environ, {**{f"{prefix}_{k}": v for k, v in settings.items()}, "INFORM_URL": OWN, **env})
        p.start()
        self.addCleanup(p.stop)
        return cls(tmp.name)

    def test_applying(self):
        for prefix, (cls, settings) in WRITING.items():
            with self.subTest(prefix):
                b = self.make(prefix, cls, settings, **{f"{prefix}_APPLY": "1", "FIRST_PUSH": "hold"})
                for login in ("factory", "inform"):
                    self.assertIn(f"{prefix}_APPLY=0", b.adopt_guard(login, OTHER))
                    self.assertIn(f"{prefix}_APPLY=0", b.adopt_guard(login, "http://192.0.2.5:8081/inform"))
                    self.assertIsNone(b.adopt_guard(login, OWN))
                self.assertIsNone(b.adopt_guard("site", OTHER))

    def test_applying_without_the_hold(self):
        for prefix, (cls, settings) in WRITING.items():
            with self.subTest(prefix):
                b = self.make(prefix, cls, settings, **{f"{prefix}_APPLY": "1", "FIRST_PUSH": "apply"})
                for login in ("factory", "inform"):
                    self.assertIn("FIRST_PUSH", b.adopt_guard(login, OWN))

    def test_dry_run_and_read_only(self):
        for prefix, (cls, settings) in {**WRITING, **READING}.items():
            with self.subTest(prefix):
                env = {f"{prefix}_APPLY": "0"} if prefix in WRITING else {}
                b = self.make(prefix, cls, settings, FIRST_PUSH="apply", **env)
                for login in ("factory", "inform"):
                    self.assertIsNone(b.adopt_guard(login, OTHER))


if __name__ == "__main__":
    unittest.main()

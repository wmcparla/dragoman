"""Which port is taken for the uplink when no setting names it (agent/uplink.py)."""
import unittest
from unittest import mock

import tests.util  # noqa: F401
import polled
import uplink


def row(idx, macs=0, role="designated", up=True):
    return polled.row(idx, f"p{idx}", up, 1000, False, macs=[{"mac": f"02:00:00:00:{idx:02x}:{n:02x}"} for n in range(macs)], stp_role=role)


class UplinkTest(unittest.TestCase):
    def pick(self, *rows, gateway=None, **more):
        with mock.patch.object(uplink.identity, "network", return_value={"gateway_mac": gateway} if gateway else {}):
            found = uplink.Guess().pick(list(rows), **more)
        return found and found["port_idx"]

    def test_the_routers_mac_comes_first(self):
        self.assertEqual(self.pick(row(1, 9), row(2, 1), gateway="02:00:00:00:02:00"), 2)
        self.assertEqual(self.pick(row(1, 9), row(2, 1), gateways=("02:00:00:00:02:00",), kinds={1: uplink.ROUTER}), 2)
        self.assertEqual(self.pick(row(1, 9), row(2, 1), gateway="02:00:00:00:99:00"), 1)      # a container's own bridge

    def test_the_most_macs(self):
        self.assertEqual(self.pick(row(1, 2), row(2, 3), row(3, 9, up=False)), 2)
        self.assertEqual(self.pick(row(1, 1), row(2, 1, "root"), row(3, 1)), 2)
        self.assertEqual(self.pick(row(1, 2), row(2, 1, "root")), 1)
        self.assertIsNone(self.pick(row(1, up=False)))

    def test_never_an_access_point_but_a_wifi_router(self):
        self.assertEqual(self.pick(row(1, 9), row(2, 1), kinds={1: uplink.ACCESS_POINT}), 2)
        self.assertEqual(self.pick(row(1, 9, "root"), row(2, 1), kinds={1: uplink.ACCESS_POINT}), 1)
        self.assertIsNone(self.pick(row(1, 9), kinds={1: uplink.ACCESS_POINT}))

    def test_what_a_neighbour_is(self):
        """The enabled capabilities a UAP-AC-Pro and a UniFi gateway sent an ICX (fixtures/fastiron/lldp-08095.txt), and a UniFi switch."""
        self.assertEqual([uplink.kind(bytes([b])) for b in (0x38, 0x08, 0x28)], [uplink.ACCESS_POINT, uplink.ROUTER, None])
        self.assertIsNone(uplink.kind(None))

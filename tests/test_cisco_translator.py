import unittest

from tests.util import fixture
import cisco

PORTS_24 = cisco.expand_ports("Gi1/0/1-24,Te1/1/3-4")


class TranslatorTest(unittest.TestCase):
    def test_udm_config_server_port_is_trunk_with_native_20(self):
        desired, _ = cisco.render(cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt")), PORTS_24)
        lines = desired["GigabitEthernet1/0/11"]
        self.assertIn("switchport mode trunk", lines)
        self.assertIn("switchport trunk native vlan 20", lines)
        self.assertIn("description Server", lines)

    def test_second_run_sends_nothing(self):
        desired, _ = cisco.render(cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt")), PORTS_24)
        self.assertEqual(cisco.commands(desired, desired), [])

    def test_a_48_port_switch_with_gigabit_cages(self):
        # A Catalyst 3650-48TS or -48PS: 48 copper ports and four 1G cages.
        ports = cisco.expand_ports("Gi1/0/1-48,Gi1/1/1-4")
        self.assertEqual((len(ports), ports[48]), (52, "GigabitEthernet1/1/1"))
        text = "\n".join(["switch.vlan.1.id=1", "switch.vlan.1.mode=untagged", "switch.vlan.2.id=20", "switch.vlan.2.mode=tagged",
                          "switch.port.49.name=Uplink", "switch.port.50.autoneg=disabled", "switch.port.50.speed=1000"])
        desired, notes = cisco.render(cisco.parse_cfg(text), ports, uplink=49)
        self.assertIn("speed auto", desired["GigabitEthernet1/0/48"])
        for cage in ports[48:]:
            self.assertFalse([l for l in desired[cage] if l.startswith(("speed", "duplex"))], cage)
            self.assertIn("switchport trunk allowed vlan 1,20", desired[cage])
        self.assertIn("description Uplink", desired["GigabitEthernet1/1/1"])
        self.assertTrue(any("port 50: speed 1000 not translated" in n for n in notes))
        self.assertEqual(cisco.commands(desired, desired), [])

    def test_management_port_never_mapped(self):
        self.assertNotIn("GigabitEthernet0/0", PORTS_24)


if __name__ == "__main__":
    unittest.main()

import unittest

from tests.util import every_port, fixture
import cisco

PORTS_24 = cisco.expand_ports("Gi1/0/1-24,Te1/1/3-4")


class PortsTheModelDoesNotHave(unittest.TestCase):
    """28 ports posing as a USW Pro 24 (26): the controller has no line about 27 and 28, which got every network tagged."""

    NAMES = [f"GigabitEthernet1/0/{i}" for i in range(1, 29)]

    def test_they_are_neither_compared_nor_written(self):
        cfg = cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt"))
        desired, notes = cisco.render(cfg, self.NAMES, uplink=1)
        self.assertEqual([n for n in self.NAMES if n not in desired], self.NAMES[26:])
        self.assertIn("no settings for ports 27-28", "\n".join(notes))
        running = "interface GigabitEthernet1/0/28\n switchport access vlan 30\n switchport mode access\n channel-group 3 mode active\n!"
        self.assertNotIn(self.NAMES[27], cisco.drift.diff(desired, running, "1 default active"))
        before = {**desired, self.NAMES[27]: ["switchport mode trunk"]}     # what 0.26.0 wrote there stays, too
        self.assertEqual(cisco.commands(desired, before), [])

    def test_as_the_uplink(self):
        cfg = cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt") + "\nswitch.dhcp_snoop.status=enabled")
        self.assertIn("ip dhcp snooping", cisco.render(cfg, self.NAMES, uplink=1)[0]["late"])
        desired, notes = cisco.render(cfg, self.NAMES, uplink=28)
        self.assertNotIn("ip dhcp snooping", desired["late"])       # it cannot be trusted, so nobody would get an address
        self.assertIn("port 28 is the uplink", "\n".join(notes))

    def test_a_config_that_names_no_port(self):
        desired, _ = cisco.render(cisco.parse_cfg("switch.vlan.1.id=1\nswitch.vlan.1.mode=untagged"), self.NAMES)
        self.assertIn(self.NAMES[27], desired)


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
        text = every_port(52) + "\n".join([
            "switch.vlan.1.id=1", "switch.vlan.1.mode=untagged", "switch.vlan.2.id=20", "switch.vlan.2.mode=tagged",
            "switch.port.49.name=Uplink", "switch.port.50.autoneg=disabled", "switch.port.50.speed=1000"])
        desired, notes = cisco.render(cisco.parse_cfg(text), ports, uplink=49)
        self.assertIn("speed auto", desired["GigabitEthernet1/0/48"])
        for cage in ports[48:]:
            self.assertFalse([l for l in desired[cage] if l.startswith(("speed", "duplex"))], cage)
            self.assertIn("switchport trunk allowed vlan 1,20", desired[cage])
        self.assertIn("description Uplink", desired["GigabitEthernet1/1/1"])
        self.assertTrue(any("port 50: speed 1000 not translated" in n for n in notes))
        self.assertEqual(cisco.commands(desired, desired), [])

    def test_a_name_ends_no_line_of_the_config(self):
        # UniFi lets characters into a port name that splitlines() ends a line at.
        for sep in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\r":
            cfg = cisco.parse_cfg(f"switch.port.1.name=desk{sep}switch.port.3.status=disabled{sep}resolv.host.1.name=owned\n"
                                  "switch.port.2.name=printer")
            self.assertEqual((sorted(cfg["ports"]), cfg["hostname"]), ([1, 2], None), repr(sep))

    def test_management_port_never_mapped(self):
        self.assertNotIn("GigabitEthernet0/0", PORTS_24)


if __name__ == "__main__":
    unittest.main()

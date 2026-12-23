"""The OpenWrt translators: system_cfg to `uci batch` text (agent/openwrt_*.py, docs/openwrt.md). No switch needed."""
import os
import re
import unittest

from tests.util import fixture
import openwrt_cfg
import openwrt_network
import openwrt_ports
import openwrt_portstate
import openwrt_stp
import openwrt_uci
import openwrt_vlan


def cfg_with(name, *extra, drop=()):
    """A fixture system_cfg with lines added, and the lines starting with any `drop` prefix removed; the later
    line of a key wins."""
    text = "\n".join(l for l in fixture(name).splitlines() if not l.startswith(tuple(drop)))
    return openwrt_cfg.parse(text + "\n" + "\n".join(extra) + "\n")


def UDM(*extra, drop=()):
    return cfg_with("system_cfg_us24pro2_udm.txt", *extra, drop=drop)


def AGG(*extra, drop=()):
    return cfg_with("system_cfg_usaggpro_lab.txt", *extra, drop=drop)


def section(batch, name):
    """The lines of one section of a batch, `set` and `add_list`, without the config prefix."""
    return [l for l in batch.splitlines() if l.split(" ", 1)[1].startswith(f"network.unifi_{name}=")
            or l.split(" ", 1)[1].startswith(f"network.unifi_{name}.")]


def ports_of(batch, vid):
    return re.findall(rf"add_list network\.unifi_vlan{vid}\.ports='([^']+)'", batch)


class PortMapTest(unittest.TestCase):
    def test_names_and_kinds(self):
        self.assertEqual(openwrt_ports.netdev(1), "lan1")
        self.assertEqual(openwrt_ports.netdev(24), "lan24")
        self.assertEqual(openwrt_ports.netdev(26), "lan26")
        self.assertIsNone(openwrt_ports.netdev(27))
        self.assertEqual([openwrt_ports.PORTS[i][1] for i in (24, 25)], ["copper", "sfp"])
        self.assertEqual(len(openwrt_ports.netdevs()), 26)


class UciTest(unittest.TestCase):
    def test_section_replaces_whole(self):
        self.assertEqual(openwrt_uci.section("x", "device", [("a", 1), ("b", None), ("l", ["p", "q"])]), [
            "delete network.unifi_x", "set network.unifi_x=device", "set network.unifi_x.a='1'",
            "add_list network.unifi_x.l='p'", "add_list network.unifi_x.l='q'"])

    def test_quote_refuses_a_quote(self):
        with self.assertRaises(ValueError):
            openwrt_uci.quote("a'b")

    def test_stale_names_only_the_agents_own_sections(self):
        batch, _ = openwrt_network.render(UDM())
        gone = openwrt_uci.stale(batch, ["unifi_vlan20", "unifi_vlan999", "unifi_lan1", "wan", "lan"])
        self.assertEqual(gone, ["delete network.unifi_vlan999"])


class VlanTest(unittest.TestCase):
    def test_default_port_is_untagged_vlan_1_with_the_rest_tagged(self):
        native, tagged = openwrt_vlan.port_vlans(UDM(), 1)
        self.assertEqual((native, tagged), (1, [20, 25, 30, 40, 50, 70, 80]))

    def test_pvid_port_is_native_on_that_vlan(self):
        # Port 11 of the fixture: pvid 20, VLAN 1 and the rest tagged.
        native, tagged = openwrt_vlan.port_vlans(UDM(), 11)
        self.assertEqual((native, tagged), (20, [1, 25, 30, 40, 50, 70, 80]))

    def test_bridge_vlan_syntax(self):
        batch, notes = openwrt_network.render(UDM())
        self.assertEqual(notes, [])
        self.assertEqual(section(batch, "vlan20")[:5], [
            "set network.unifi_vlan20=bridge-vlan", "set network.unifi_vlan20.device='switch'",
            "set network.unifi_vlan20.vlan='20'", "add_list network.unifi_vlan20.ports='lan1:t'",
            "add_list network.unifi_vlan20.ports='lan2:t'"])
        self.assertIn("lan11:u*", ports_of(batch, 20))
        self.assertIn("lan11:t", ports_of(batch, 1))
        self.assertIn("lan1:u*", ports_of(batch, 1))
        self.assertNotIn("lan11:u*", ports_of(batch, 1))

    def test_every_port_untagged_in_exactly_one_vlan(self):
        batch, _ = openwrt_network.render(UDM())
        untagged = [p for vid in (1, 20, 25, 30, 40, 50, 70, 80) for p in ports_of(batch, vid) if p.endswith(":u*")]
        self.assertEqual(len(untagged), len({p.split(":")[0] for p in untagged}))
        self.assertEqual(len(untagged), 26)

    def test_block_all_leaves_a_port_in_no_vlan(self):
        extra = [f"switch.vlan.{i}.port.3.mode=exclude" for i in range(1, 9)]
        batch, _ = openwrt_network.render(UDM(*extra))
        self.assertFalse([l for l in batch.splitlines() if "'lan3:" in l])

    def test_allow_all_is_every_network_tagged(self):
        # Native VLAN 30, every other network tagged: what Allow All is on a port with a native network.
        extra = ["switch.port.4.pvid=30", "switch.vlan.1.port.4.mode=tagged", "switch.vlan.4.port.4.mode=untagged"]
        batch, _ = openwrt_network.render(UDM(*extra))
        self.assertIn("lan4:u*", ports_of(batch, 30))
        for vid in (1, 20, 25, 40, 50, 70, 80):
            self.assertIn("lan4:t", ports_of(batch, vid))

    def test_native_only_port(self):
        # Native VLAN 30, nothing tagged (docs/protocol.md): the controller excludes VLAN 1 and the rest.
        extra = ["switch.port.4.pvid=30", "switch.vlan.1.port.4.mode=exclude", "switch.vlan.4.port.4.mode=untagged"]
        extra += [f"switch.vlan.{i}.port.4.mode=exclude" for i in (2, 3, 5, 6, 7, 8)]
        batch, _ = openwrt_network.render(UDM(*extra))
        self.assertEqual([l for l in batch.splitlines() if "'lan4:" in l],
                         ["add_list network.unifi_vlan30.ports='lan4:u*'"])

    def test_tagged_only_port_has_no_pvid(self):
        extra = ["switch.vlan.1.port.5.mode=exclude"]
        batch, _ = openwrt_network.render(UDM(*extra))
        self.assertNotIn("lan5:u*", [p for vid in (1, 20, 25, 30, 40, 50, 70, 80) for p in ports_of(batch, vid)])
        self.assertIn("lan5:t", ports_of(batch, 20))

    def test_disabled_network_is_not_a_vlan(self):
        batch, _ = openwrt_network.render(UDM("switch.vlan.8.status=disabled"))
        self.assertNotIn("unifi_vlan80", batch)

    def test_vlan_with_no_ports_is_still_written(self):
        extra = ["switch.vlan.9.id=90", "switch.vlan.9.mode=tagged", "switch.vlan.9.status=enabled"]
        extra += [f"switch.vlan.9.port.{i}.mode=exclude" for i in range(1, 27)]
        batch, _ = openwrt_network.render(UDM(*extra))
        self.assertEqual(section(batch, "vlan90"), [
            "set network.unifi_vlan90=bridge-vlan", "set network.unifi_vlan90.device='switch'",
            "set network.unifi_vlan90.vlan='90'"])

    def test_pvid_on_an_unknown_network_still_gets_its_vlan(self):
        batch, _ = openwrt_network.render(UDM("switch.port.6.pvid=99"))
        self.assertEqual(ports_of(batch, 99), ["lan6:u*"])
        self.assertNotIn("lan6:u*", ports_of(batch, 1))

    def test_vlan_id_out_of_range_is_noted(self):
        _, notes = openwrt_network.render(UDM("switch.vlan.9.id=4095", "switch.vlan.9.mode=tagged"))
        self.assertEqual(notes, ["VLAN 4095: OpenWrt takes 1-4094; left out"])

    def test_port_outside_the_map_is_noted(self):
        _, notes = openwrt_network.render(UDM("switch.vlan.1.port.40.mode=exclude"))
        self.assertEqual(notes, ["port 40: not in the port map; VLANs not translated"])

    def test_sfp_cages_follow_the_networks_default(self):
        batch, _ = openwrt_network.render(UDM())
        self.assertIn("lan25:u*", ports_of(batch, 1))
        self.assertIn("lan26:t", ports_of(batch, 20))


class PortStateTest(unittest.TestCase):
    def device(self, *extra, port=9):
        batch, notes = openwrt_network.render(UDM(*extra))
        return [l.split(".", 1)[1] for l in section(batch, f"lan{port}")], notes

    def test_default_port_is_enabled_on_auto(self):
        lines, notes = self.device()
        self.assertEqual(lines, ["unifi_lan9=device", "unifi_lan9.name='lan9'", "unifi_lan9.enabled='1'",
                                 "unifi_lan9.autoneg='1'"])
        self.assertEqual(notes, [])

    def test_disabled_port(self):
        lines, _ = self.device("switch.port.9.status=disabled")
        self.assertIn("unifi_lan9.enabled='0'", lines)
        other, _ = self.device("switch.port.9.status=disabled", port=10)
        self.assertIn("unifi_lan10.enabled='1'", other)

    def test_forced_100_full(self):
        lines, _ = self.device("switch.port.9.speed=100", "switch.port.9.autoneg=disabled",
                               "switch.port.9.duplex=enabled")
        self.assertEqual(lines[-3:], ["unifi_lan9.autoneg='0'", "unifi_lan9.speed='100'", "unifi_lan9.duplex='1'"])

    def test_forced_half_duplex_at_10(self):
        lines, _ = self.device("switch.port.9.speed=10", "switch.port.9.autoneg=disabled",
                               "switch.port.9.duplex=disabled")
        self.assertEqual(lines[-3:], ["unifi_lan9.autoneg='0'", "unifi_lan9.speed='10'", "unifi_lan9.duplex='0'"])

    def test_forced_2500_is_an_advertised_speed(self):
        lines, notes = self.device("switch.port.9.speed=2500", "switch.port.9.autoneg=disabled",
                                   "switch.port.9.duplex=enabled")
        self.assertEqual(lines[-3:], ["unifi_lan9.autoneg='1'", "unifi_lan9.speed='2500'", "unifi_lan9.duplex='1'"])
        self.assertEqual(notes, [])

    def test_half_duplex_above_100_becomes_full(self):
        lines, notes = self.device("switch.port.9.speed=1000", "switch.port.9.autoneg=disabled",
                                   "switch.port.9.duplex=disabled")
        self.assertIn("unifi_lan9.duplex='1'", lines)
        self.assertEqual(notes, ["port 9: half duplex at 1000 is not possible; full duplex"])

    def test_speed_the_port_cannot_do_stays_on_auto(self):
        lines, notes = self.device("switch.port.9.speed=10000", "switch.port.9.autoneg=disabled")
        self.assertEqual(lines[-1], "unifi_lan9.autoneg='1'")
        self.assertFalse([l for l in lines if ".speed=" in l])
        self.assertEqual(notes, ["port 9: speed 10000 not possible on lan9; left on auto"])

    def test_sfp_forced_10g(self):
        lines, _ = self.device("switch.port.25.speed=10000", "switch.port.25.autoneg=disabled",
                               "switch.port.25.duplex=enabled", port=25)
        self.assertEqual(lines[-3:], ["unifi_lan25.autoneg='0'", "unifi_lan25.speed='10000'",
                                      "unifi_lan25.duplex='1'"])

    def test_speed_without_autoneg_off_is_ignored(self):
        lines, _ = self.device("switch.port.9.speed=100", "switch.port.9.autoneg=enabled")
        self.assertEqual(lines[-1], "unifi_lan9.autoneg='1'")
        self.assertFalse([l for l in lines if ".speed=" in l])

    def test_port_name_is_not_translated(self):
        # Port 11 is named "Server" in the fixture; nothing of it reaches the batch.
        batch, _ = openwrt_network.render(UDM())
        self.assertNotIn("Server", batch)
        self.assertNotIn("description", batch)


class StpTest(unittest.TestCase):
    def bridge(self, cfg):
        batch, notes = openwrt_network.render(cfg)
        return [l.split(".", 1)[1] for l in section(batch, "switch")], notes

    def test_enabled_with_priority(self):
        lines, notes = self.bridge(UDM())
        self.assertEqual(lines, [
            "unifi_switch=device", "unifi_switch.name='switch'", "unifi_switch.type='bridge'",
            "unifi_switch.vlan_filtering='1'"] + [f"unifi_switch.ports='lan{i}'" for i in range(1, 27)] + [
            "unifi_switch.stp='1'", "unifi_switch.stp_proto='rstp'", "unifi_switch.priority='32768'"])
        self.assertEqual(notes, [])

    def test_priority_change(self):
        lines, _ = self.bridge(UDM("switch.stp.priority=4096"))
        self.assertIn("unifi_switch.priority='4096'", lines)

    def test_priority_rstp_cannot_take(self):
        lines, notes = self.bridge(UDM("switch.stp.priority=5000"))
        self.assertFalse([l for l in lines if ".priority=" in l])
        self.assertEqual(notes, ["stp priority 5000 not possible on a bridge; left as is"])

    def test_stp_off(self):
        lines, _ = self.bridge(UDM("switch.stp.status=disabled"))
        self.assertEqual(lines[-1], "unifi_switch.stp='0'")
        self.assertFalse([l for l in lines if "priority" in l or "stp_proto" in l])

    def test_stp_status_absent_is_off(self):
        lines, _ = self.bridge(UDM(drop=("switch.stp.status",)))
        self.assertIn("unifi_switch.stp='0'", lines)

    def test_unknown_version_is_noted(self):
        lines, notes = self.bridge(UDM("switch.stp.version=mstp"))
        self.assertFalse([l for l in lines if "stp_proto" in l])
        self.assertEqual(notes, ["stp version mstp not translated; left as the bridge's default"])

    def test_priority_helper(self):
        notes = []
        self.assertEqual(openwrt_stp.priority({"stp_priority": "61440"}, notes), 61440)
        self.assertIsNone(openwrt_stp.priority({"stp_priority": "61441"}, notes))
        self.assertIsNone(openwrt_stp.priority({"stp_priority": "x"}, notes))
        self.assertIsNone(openwrt_stp.priority({}, notes))
        self.assertEqual(len(notes), 2)


class WholeStateTest(unittest.TestCase):
    def test_same_input_same_text(self):
        self.assertEqual(openwrt_network.render(UDM()), openwrt_network.render(UDM()))

    def test_every_section_is_deleted_before_it_is_set(self):
        batch, _ = openwrt_network.render(UDM())
        lines = batch.splitlines()
        for name in openwrt_uci.owned(batch):
            self.assertEqual(lines.index(f"delete network.{name}") + 1, lines.index(
                next(l for l in lines if l.startswith(f"set network.{name}="))))

    def test_owned_sections(self):
        batch, _ = openwrt_network.render(UDM())
        names = openwrt_uci.owned(batch)
        self.assertEqual(len(names), 26 + 1 + 8)   # port devices, the bridge, eight networks
        self.assertIn("unifi_switch", names)
        self.assertTrue(all(n.startswith("unifi_") for n in names))

    def test_a_removed_network_is_stale(self):
        before, _ = openwrt_network.render(UDM())
        after, _ = openwrt_network.render(UDM("switch.vlan.8.status=disabled"))
        self.assertEqual(openwrt_uci.stale(after, openwrt_uci.owned(before)), ["delete network.unifi_vlan80"])

    def test_bridge_comes_after_its_ports_and_before_its_vlans(self):
        batch, _ = openwrt_network.render(AGG())
        order = [l for l in batch.splitlines() if l.startswith("set network.") and l.count(".") == 1]
        names = [l.split(".")[1].split("=")[0] for l in order]
        self.assertLess(names.index("unifi_lan26"), names.index("unifi_switch"))
        self.assertLess(names.index("unifi_switch"), names.index("unifi_vlan1"))

    def test_batch_only_has_uci_batch_lines(self):
        batch, _ = openwrt_network.render(UDM("switch.port.9.status=disabled"))
        for line in batch.splitlines():
            self.assertRegex(line, r"^(delete network\.unifi_\w+|set network\.unifi_\w+(\.\w+)?=('[^']*'|[\w-]+)"
                                   r"|add_list network\.unifi_\w+\.\w+='[^']*')$")

    def test_a_12_port_agg_fixture(self):
        # The aggregation switch's config has ports 1-12 and one extra network; ports 13-26 follow the defaults.
        batch, notes = openwrt_network.render(AGG())
        self.assertEqual(notes, [])
        self.assertIn("lan1:u*", ports_of(batch, 1))
        self.assertIn("lan1:t", ports_of(batch, 30))
        self.assertIn("lan26:u*", ports_of(batch, 1))



class SameAsGoTest(unittest.TestCase):
    """The on-switch agent's Go port of these translators (switch/internal/openwrt, docs/switch.md) is tested against
    the same batch files, so the two give the same output."""
    GO_TESTDATA = os.path.join(os.path.dirname(__file__), "..", "switch", "internal", "openwrt", "testdata")

    def test_fixtures(self):
        for name in ("system_cfg_us24pro2_udm", "system_cfg_usaggpro_lab"):
            with open(os.path.join(self.GO_TESTDATA, name + ".batch")) as fh:
                want = fh.read()
            batch, notes = openwrt_network.render(cfg_with(name + ".txt"))
            self.assertEqual(notes, [])
            self.assertEqual(batch, want, name)


if __name__ == "__main__":
    unittest.main()

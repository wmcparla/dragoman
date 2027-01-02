"""How the agent reaches the Catalyst (agent/cisco_mgmt.py, docs/cisco.md "Management"): routing only out of band, an
SVI or `ip routing` the agent did not make never rewritten or removed, UNIFI-ACL never locking the agent out."""
import logging
import os
import tempfile
import unittest
from unittest import mock

from tests.util import every_port, fixture
import cisco
import cisco_drift as drift
import cisco_mgmt

PORTS = cisco.expand_ports("Te2/1/1-2")
VLANS = "1 default active\n10 MGMT active\n3913 VLAN3913 active\n4040 VLAN4040 active\n"
OOB = """interface GigabitEthernet0/0
 vrf forwarding Mgmt-vrf
 ip address 192.0.2.12 255.255.255.0
interface Vlan1
 ip address 198.51.100.12 255.255.255.0
"""
# Managed through an SVI, with `ip default-gateway` as its way back to an agent on another subnet.
INBAND = """interface GigabitEthernet0/0
 vrf forwarding Mgmt-vrf
 no ip address
 shutdown
interface Vlan1
 no ip address
interface Vlan3913
 ip address 198.18.13.5 255.255.255.0
ip default-gateway 198.18.13.1
"""
SERVER = "system_cfg_l3_dhcp_server.txt"     # VLAN 3913 routed with a DHCP server, the transit on 4040
RELAY_ACL = "system_cfg_l3_relay_acl_qos.txt"  # the same with relay, isolation and ACL rules
REMOVED = "system_cfg_l3_removed.txt"         # routing off again


def render(name, **kw):
    return cisco.render(cisco.parse_cfg(fixture(name)), PORTS, **kw)


class FindTest(unittest.TestCase):
    def test_out_of_band(self):
        m = cisco_mgmt.find(OOB, "192.0.2.12")
        self.assertEqual((m.kind, m.interface, m.vrf, m.keep_open), ("oob", "GigabitEthernet0/0", "Mgmt-vrf", ()))
        self.assertTrue(m.routing_ok)

    def test_in_band(self):
        m = cisco_mgmt.find(INBAND, "198.18.13.5")
        self.assertEqual((m.kind, m.interface, m.keep_open), ("inband", "Vlan3913", ("198.18.13.5",)))
        self.assertFalse(m.routing_ok)

    def test_unknown_keeps_every_global_address_open(self):
        m = cisco_mgmt.find(OOB, "203.0.113.9")   # e.g. reached through NAT
        self.assertEqual((m.kind, m.keep_open), ("unknown", ("198.51.100.12",)))
        self.assertFalse(m.routing_ok)
        self.assertEqual(cisco_mgmt.find(OOB, "switch.invalid", resolved=()).kind, "unknown")

    def test_only_a_port_outside_the_port_map_is_out_of_band(self):
        # Anything else in a VRF is reached through the front ports like any other, whatever its routing table.
        for name in ("Vlan10", PORTS[1], f"{PORTS[1]}.10", "Loopback0", "Port-channel1"):
            running = OOB + f"interface {name}\n vrf forwarding MGMT\n ip address 198.18.13.5 255.255.255.0\n"
            m = cisco_mgmt.find(running, "198.18.13.5", PORTS)
            self.assertEqual((m.kind, m.interface, m.vrf, m.keep_open), ("inband", name, "MGMT", ("198.18.13.5",)))
            self.assertIn(f"managed in band ({name}, vrf MGMT)", m.describe("198.18.13.5"))
            self.assertTrue(m.routing_ok)        # the VRF has its own routes: `ip routing` does not touch them
            self.assertEqual(cisco_mgmt.find(running, "203.0.113.9", PORTS).keep_open, ("198.51.100.12", "198.18.13.5"))
        self.assertEqual(cisco_mgmt.find(OOB, "192.0.2.12", PORTS).kind, "oob")
        self.assertEqual(cisco_mgmt.find(OOB.replace("0/0", "0/0.5"), "192.0.2.12", PORTS).kind, "oob")

    def test_hand_made(self):
        running = fixture("running_l3acl_12xs.txt")
        self.assertEqual(cisco_mgmt.hand_made(running, {}), (frozenset({1, 3913, 4040}), True))
        on, _ = render(RELAY_ACL)
        self.assertEqual(cisco_mgmt.hand_made(running, on), (frozenset({1}), False))


class HandMadeTest(unittest.TestCase):
    def test_an_existing_svi_is_not_taken_over_nor_deleted_later(self):
        # The reviewed failure: UniFi routes VLAN 3913, whose SVI the operator made (a management address).
        desired, notes = render(SERVER, hand_svis=frozenset({3913}))
        self.assertNotIn("Vlan3913", desired)
        self.assertFalse([l for l in desired["dhcp-pools"] if "3913" in l])
        self.assertIn("Vlan4040", desired)
        self.assertTrue(any("already has interface Vlan3913" in n for n in notes))
        # Never in the record, so routing off later leaves it.
        off, _ = render(REMOVED)
        running = INBAND.replace("interface GigabitEthernet0/0", "interface Vlan4040\n ip address 198.18.253.2 "
                                 "255.255.255.0\nip routing\ninterface GigabitEthernet0/0")
        cmds = cisco.commands(off, drift.live_base(off, running, VLANS, desired))
        self.assertIn("no interface Vlan4040", cmds)
        self.assertNotIn("no interface Vlan3913", cmds)
        self.assertNotIn("no vlan 3913", cmds)

    def test_hand_set_ip_routing_is_never_removed(self):
        desired, _ = render(SERVER, hand_routing=True)
        self.assertNotIn("ip routing", desired["routing"])
        self.assertIn("ip route 0.0.0.0 0.0.0.0 198.18.253.1", desired["routing"])
        off, _ = render(REMOVED)
        running = fixture("running_l3acl_12xs.txt")
        cmds = cisco.commands(off, drift.live_base(off, running, VLANS, desired))
        self.assertNotIn("no ip routing", cmds)
        self.assertIn("no interface Vlan3913", cmds)


class AclTest(unittest.TestCase):
    def test_in_band_the_list_starts_with_the_agents_own_access(self):
        desired, _ = render(RELAY_ACL, keep_open=("198.18.13.5",))
        self.assertEqual(desired["acl"][:3], ["ip access-list extended UNIFI-ACL",
                                              " permit tcp any host 198.18.13.5 eq 22",
                                              " permit tcp any host 198.18.13.5 eq 443"])
        plain, _ = render(RELAY_ACL)
        self.assertEqual(desired["acl"][3:], plain["acl"][1:])

    def test_no_rules_no_list(self):
        desired, _ = render(REMOVED, keep_open=("198.18.13.5",))
        self.assertEqual(desired["acl"], [])
        desired, _ = render(REMOVED, keep_open=("198.18.13.5",), snmp_port=161)
        self.assertEqual(desired["acl"], [])


class BackendTest(unittest.TestCase):
    def backend(self, host, running, **more):
        env = {"CISCO_HOST": host, "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/1/1-2",
               "CISCO_UPLINK": "2", "CISCO_APPLY": "0", **more}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with mock.patch.dict(os.environ, env):
            b = cisco.CiscoBackend(self.tmp.name)
        b.first.release()

        async def show(cmds):   # the running config, VLAN and keepalive reads; nothing else is asked here
            return [running, VLANS, ""] if cmds[0] == "show running-config" else [""] * len(cmds)
        b._show = show
        return b

    def test_no_uplink_in_band_is_a_warning_when_changes_are_on(self):
        for running, host, more, warned in ((INBAND, "198.18.13.5", {"CISCO_UPLINK": "", "CISCO_APPLY": "1"}, True), (INBAND, "198.18.13.5", {"CISCO_APPLY": "1"}, False),
                                            (INBAND, "198.18.13.5", {"CISCO_UPLINK": ""}, False), (OOB, "192.0.2.12", {"CISCO_UPLINK": "", "CISCO_APPLY": "1"}, False)):
            with self.subTest(host=host, **more):
                b = self.backend(host, running, **more)
                with self.assertLogs("dragoman", "INFO") as logs:
                    b._observe(running)
                    b._observe(running)
                self.assertEqual(sum("CISCO_UPLINK is not set" in l for l in logs.output), int(warned))

    def dry_run(self, b, name):
        with self.assertLogs("dragoman.cisco", logging.INFO) as logs:
            b.apply(fixture(name))
        return "\n".join(logs.output)

    def test_in_band_switch_is_not_routed(self):
        # The reviewed failure: `ip routing` would make IOS ignore `ip default-gateway`, the agent's way in.
        b = self.backend("198.18.13.5", INBAND)
        self.assertIn("l3-routing", b.features)
        text = self.dry_run(b, RELAY_ACL)
        self.assertNotIn("l3-routing", b.features)   # no longer offered by the controller
        self.assertIn("managed in band (Vlan3913", text)
        self.assertIn("layer 3 routing no longer claimed", text)
        for line in ("ip routing", "interface Vlan", "ip route 0.0.0.0"):
            self.assertNotIn(f"  {line}", text)
        self.assertIn("permit tcp any host 198.18.13.5 eq 22", text)

    def test_out_of_band_switch_routes(self):
        b = self.backend("192.0.2.12", OOB)
        text = self.dry_run(b, SERVER)
        self.assertIn("l3-routing", b.features)
        self.assertIn("managed out of band (GigabitEthernet0/0, vrf Mgmt-vrf)", text)
        self.assertIn("  ip routing", text)
        self.assertIn("  interface Vlan3913", text)

    def test_in_band_acl_keeps_just_the_active_snmp_port_open_before_a_deny(self):
        host = "198.18.13.5"
        cfg = SITE + "\nswitch.acl.ip.1.action=deny\nswitch.acl.ip.1.type=ip"
        rest = self.backend(host, INBAND, CISCO_SNMP_PORT="1161")
        rest._observe(INBAND)
        old = rest._render(cfg)[0]
        self.assertEqual(old["acl"][3:], [" deny ip any any", " permit ip any any"])
        for more, port in (({}, 161), ({"CISCO_SNMP_PORT": "1161"}, 1161)):
            b = self.backend(host, INBAND, CISCO_READ="snmp", CISCO_SNMP_COMMUNITY="reader", **more)
            b._observe(INBAND)
            desired = b._render(cfg)[0]
            permit = f" permit udp any host {host} eq {port}"
            self.assertEqual(desired["acl"], old["acl"][:3] + [permit] + old["acl"][3:])
            self.assertTrue(any(line.endswith(permit) for line in cisco.commands(desired, old)))
            self.assertEqual(cisco.commands(desired, desired), [])

    def test_snmp_out_of_band_needs_no_extra_permit(self):
        b = self.backend("192.0.2.12", OOB, CISCO_READ="snmp", CISCO_SNMP_COMMUNITY="reader")
        b._observe(OOB)
        self.assertEqual(b._render(fixture(RELAY_ACL))[0]["acl"], render(RELAY_ACL)[0]["acl"])

    def test_snmp_leaves_an_existing_acl_alone_until_the_management_interface_is_known(self):
        b = self.backend("198.18.13.5", INBAND, CISCO_READ="snmp", CISCO_SNMP_COMMUNITY="reader")
        old = render(RELAY_ACL, keep_open=("198.18.13.5",))[0]
        for running in (None, OOB):   # unread, then an address not on the switch
            if running:
                b._observe(running)
            desired = b._render(fixture(RELAY_ACL))[0]
            self.assertNotIn("acl", desired)
            self.assertFalse(any("UNIFI-ACL" in line for line in cisco.commands(desired, old)))
            self.assertEqual(b._keep_withheld(desired, old)["acl"], old["acl"])
        b._observe(INBAND)
        self.assertIn(" permit udp any host 198.18.13.5 eq 161", b._render(fixture(RELAY_ACL))[0]["acl"])


UP = "TenGigabitEthernet2/1/2"
SITE = every_port(len(PORTS)) + "\n".join(["switch.vlan.1.id=1", "switch.vlan.1.mode=untagged", "switch.vlan.2.id=3913", "switch.vlan.2.mode=tagged",
                                              "switch.vlan.3.id=30", "switch.vlan.3.mode=tagged", "switch.stp.status=enabled"])
TRUNK = ["switchport mode trunk", "switchport nonegotiate", "switchport trunk allowed vlan 1,30,3913"]
# What UniFi may set on port 2, and a word of the reason.
CUTS = {"switch.port.2.status=disabled": "disabled", "switch.port.2.stp.bpdu_guard=enabled": "BPDU guard",
        "switch.port.2.stp.port_mode=disabled": "leave spanning tree", "switch.port.2.isolation=enabled": "isolation",
        "switch.port.2.port-security=enabled\nswitch.port.2.port-security.mac.1=02:00:00:00:00:07": "port security",
        "switch.port.2.stormctrl.status=enabled\nswitch.port.2.stormctrl.bcast=0": "storm control",
        "switch.port.2.egress_rate_limit_kbps=64": "egress limit", "switch.port.2.pvid=30": "untagged VLAN from 1 to 30",
        "switch.vlan.2.port.2.mode=exclude": "lose the VLANs [3913]",
        "switch.port.2.opmode=mirror\nswitch.port.2.mirror_port=1": "mirror port",
        "switch.port.1.opmode=aggregate\nswitch.port.1.lag=1\nswitch.port.2.opmode=aggregate\nswitch.port.2.lag=1":
        "link aggregation"}
HARMLESS = ("switch.port.2.name=to the core", "switch.vlan.3.port.2.mode=exclude", "switch.vlan.4.id=40\nswitch.vlan.4.mode=tagged",
            "switch.port.1.status=disabled", "switch.port.1.stp.bpdu_guard=enabled")


def in_band(*lines, svi="Vlan3913", more="", vrf=""):
    """A switch managed through an SVI over its second port, a trunk with `lines` on it."""
    return (f"interface {svi}\n{vrf} ip address 198.18.13.5 255.255.255.0\ninterface {PORTS[0]}\n" + "".join(f" {l}\n" for l in TRUNK)
            + f"interface {UP}\n" + "".join(f" {l}\n" for l in (*TRUNK, *lines)) + more)


def refused(cfg, running, record=None, host="198.18.13.5"):
    desired, _ = cisco.render(cisco.parse_cfg(f"{SITE}\n{cfg}"), PORTS, uplink=2)
    return cisco_mgmt.refusals(desired, running, record or {}, cisco_mgmt.find(running, host), [(2, UP)])


class UplinkTest(unittest.TestCase):
    def test_what_could_cut_the_agent_off_is_refused(self):
        for cfg, word in CUTS.items():
            for host in ("198.18.13.5", "203.0.113.9"):    # behind NAT: in band as well
                no = refused(cfg, in_band(), host=host)
                self.assertEqual(len(no), 1, (cfg, no))
                self.assertTrue(no[0].startswith("port 2 is the uplink and would ") and word in no[0], no)

    def test_an_svi_in_a_vrf_is_guarded_as_well(self):
        running = in_band(vrf=" vrf forwarding MGMT\n")
        for cfg, word in CUTS.items():
            no = refused(cfg, running)
            self.assertTrue(len(no) == 1 and word in no[0], (cfg, no))
        acl = "switch.acl.ip.1.action=deny\nswitch.acl.ip.1.type=ip\nswitch.acl.ip.1.src.ip=any\nswitch.acl.ip.1.dst.ip=198.18.13.0/24"
        desired, _ = cisco.render(cisco.parse_cfg(f"{SITE}\n{acl}"), PORTS, keep_open=cisco_mgmt.find(running, "198.18.13.5").keep_open)
        self.assertEqual(desired["acl"][1], " permit tcp any host 198.18.13.5 eq 22")

    def test_a_forced_speed_is_refused(self):
        ports = cisco.expand_ports("Gi1/0/1-2")
        running = in_band().replace(PORTS[0], ports[0]).replace(UP, ports[1])
        for speed, words in (("10", 1), ("1000", 0)):
            desired, _ = cisco.render(cisco.parse_cfg(f"{SITE}\nswitch.port.2.autoneg=disabled\nswitch.port.2.speed={speed}\n"
                                                      "switch.port.2.duplex=enabled"), ports, uplink=2)
            now = running + " speed 1000\n duplex full\n"
            no = cisco_mgmt.refusals(desired, now, {}, cisco_mgmt.find(now, "198.18.13.5"), [(2, ports[1])])
            self.assertEqual(len(no), words, no)

    def test_other_changes_are_not(self):
        for cfg in HARMLESS:
            self.assertEqual(refused(cfg, in_band()), [], cfg)
        for cfg in CUTS:                                    # nothing in band
            self.assertEqual(refused(cfg, OOB + in_band(), host="192.0.2.12"), [])

    def test_what_the_switch_runs_or_ran_is_not(self):
        shown = {"switch.port.2.status=disabled": ["shutdown"],
                 "switch.port.2.stp.bpdu_guard=enabled": ["spanning-tree bpduguard enable"],
                 "switch.port.2.stp.port_mode=disabled": ["spanning-tree bpdufilter enable"],
                 "switch.port.2.isolation=enabled": ["switchport protected"],
                 "switch.port.2.port-security=enabled\nswitch.port.2.port-security.mac.1=02:00:00:00:00:07":
                 # one address in each of the trunk's three VLANs
                 ["switchport port-security mac-address 0200.0000.0007", "switchport port-security mac-address 0200.0000.0007 vlan 30",
                  "switchport port-security mac-address 0200.0000.0007 vlan 3913", "switchport port-security maximum 3",
                  "switchport port-security aging time 5", "switchport port-security"],
                 "switch.port.2.stormctrl.status=enabled\nswitch.port.2.stormctrl.bcast=2000": ["storm-control broadcast level pps 2k"],
                 "switch.port.2.egress_rate_limit_kbps=64": ["service-policy output unifi-egress-port2"],
                 "switch.port.2.pvid=30": ["switchport trunk native vlan 30"],
                 "switch.vlan.2.port.2.mode=exclude": ["switchport trunk allowed vlan 1,30"]}
        policy = "policy-map unifi-egress-port2\n class class-default\n  shape average 64000\n"
        for cfg, lines in shown.items():
            self.assertEqual(refused(cfg, in_band(*lines, more=policy)), [], cfg)
            if "vlan 30" not in lines[0]:
                self.assertEqual(refused("", in_band(*lines, more=policy)), [], cfg)      # and it may go
        for cfg in CUTS:                                    # lost in a restart: the agent had set it, and got on
            record, _ = cisco.render(cisco.parse_cfg(f"{SITE}\n{cfg}"), PORTS, uplink=2)
            self.assertEqual(refused(cfg, in_band(), record), [], cfg)

    def test_a_record_that_does_not_say_the_same_is_no_excuse(self):
        running = in_band().replace("".join(f" {l}\n" for l in TRUNK), " switchport mode access\n switchport access vlan 3913\n")

        def record(cfg):
            return cisco.render(cisco.parse_cfg(f"{SITE}\n{cfg}"), PORTS, uplink=2)[0]
        # UniFi had no untagged VLAN for the port, so the agent left its VLANs as they were: the record names none.
        none = record("switch.vlan.1.port.2.mode=exclude")
        self.assertFalse([l for l in none[UP] if "vlan" in l or "mode" in l])
        self.assertIn("untagged VLAN from 3913 to 1", refused("", running, none)[0])
        # What such a record does name is still not refused.
        guard = none | {UP: none[UP] + ["spanning-tree bpduguard enable"]}
        self.assertEqual(refused("switch.port.2.stp.bpdu_guard=enabled", running, guard), refused("", running, none))
        # The agent had set VLAN 1 untagged with 3913 tagged; now 3913 goes from the port altogether.
        self.assertIn("untagged VLAN from 3913 to 1", refused("switch.vlan.2.port.2.mode=exclude", running, record(""))[0])

    def test_a_lower_limit_is_refused_and_a_removed_one_is_not(self):
        policy = "policy-map unifi-egress-port2\n class class-default\n  shape average 5000000\n"
        running = in_band("service-policy output unifi-egress-port2", "storm-control broadcast level 10.00",
                          "storm-control multicast level 10.00", more=policy)
        storm = "switch.port.2.stormctrl.status=enabled\nswitch.port.2.stormctrl.type=level\nswitch.port.2.stormctrl.bcast="
        self.assertEqual(len(refused("switch.port.2.egress_rate_limit_kbps=64\n" + storm + "10", running)), 1)
        self.assertEqual(len(refused(storm + "1", running)), 1)
        self.assertEqual(refused(storm + "10", running), [])

    def test_a_port_without_a_mode(self):
        # As the switch leaves the factory: it settles on access or trunk with its neighbour. VLAN 1 stays untagged.
        for mode in ([], ["switchport mode dynamic desirable"]):
            running = f"interface Vlan1\n ip address 198.18.13.5 255.255.255.0\ninterface {UP}\n" + "".join(f" {l}\n" for l in mode)
            self.assertEqual(refused("", running), [])
            self.assertEqual(len(refused("switch.port.2.pvid=30", running)), 1)

    def test_the_vlan_of_the_address_on_an_access_port(self):
        running = in_band().replace("".join(f" {l}\n" for l in TRUNK), " switchport mode access\n switchport access vlan 3913\n")
        self.assertIn("untagged VLAN from 3913 to 1", refused("", running)[0])
        self.assertEqual(refused("switch.port.2.pvid=3913", running), [])
        self.assertEqual(refused("switch.vlan.1.mode=exclude", running), [])      # no untagged VLAN: the port is left as it is


class UplinkBackendTest(unittest.TestCase):
    backend = BackendTest.backend

    def live(self, running, record=None, **env):
        """An applying backend on `running`, and what it types."""
        with mock.patch.dict(os.environ, env):
            b = self.backend("198.18.13.5", running)
        b.apply_enabled, sent = True, []

        async def push(cmds, late=(), trust=()):
            sent.extend(cmds)
            return [], set(), None
        b._push = push
        if record is not None:
            b._write_record(record)
        return b, sent

    def test_nothing_is_sent_and_the_log_says_why(self):
        b, sent = self.live(in_band())
        cfg = f"{SITE}\nswitch.port.1.name=door\nswitch.port.2.stp.bpdu_guard=enabled"
        for ask in (lambda: b.apply(cfg), lambda: b.apply(cfg), lambda: b.verify() or False):
            with self.assertLogs("dragoman.cisco", logging.INFO) as logs:
                self.assertIs(ask(), False)
            self.assertIn("NOT SENT to 198.18.13.5: port 2 is the uplink and would get BPDU guard", "\n".join(logs.output))
        self.assertEqual(sent, [])
        self.assertTrue(b.apply(f"{SITE}\nswitch.port.1.name=door"))         # corrected in UniFi
        self.assertIn(" description door", sent)

    def test_a_restart_that_loses_the_setting_does_not_stop_the_config(self):
        cfg = f"{SITE}\nswitch.port.2.stp.bpdu_guard=enabled"
        b, sent = self.live(in_band(), cisco.render(cisco.parse_cfg(cfg), PORTS, uplink=2)[0])
        self.assertTrue(b.apply(cfg))
        self.assertIn(" spanning-tree bpduguard enable", sent)

    def test_after_a_config_without_an_untagged_vlan_for_the_uplink(self):
        running = in_band().replace("".join(f" {l}\n" for l in TRUNK), " switchport mode access\n switchport access vlan 3913\n")
        b, sent = self.live(running)
        self.assertTrue(b.apply(f"{SITE}\nswitch.vlan.1.port.2.mode=exclude\nswitch.port.1.name=door"))
        self.assertIn(" description door", sent)
        del sent[:]
        with self.assertLogs("dragoman.cisco", logging.INFO) as logs:
            self.assertIs(b.apply(f"{SITE}\nswitch.port.1.name=door"), False)
        self.assertIn("NOT SENT to 198.18.13.5: port 2 is the uplink and would change its untagged VLAN from 3913 to 1", "\n".join(logs.output))
        self.assertEqual(sent, [])

    def test_the_other_ports_of_the_uplinks_aggregation(self):
        lag = "".join(f"switch.port.{i}.opmode=aggregate\nswitch.port.{i}.lag=1\n" for i in (1, 2))
        running = in_band("channel-group 1 mode active", more="interface Port-channel1\n switchport mode trunk\n").replace(
            f"interface {PORTS[0]}\n", f"interface {PORTS[0]}\n channel-group 1 mode active\n")
        b, sent = self.live(running)
        with self.assertLogs("dragoman.cisco", logging.INFO) as logs:
            self.assertFalse(b.apply(f"{SITE}\n{lag}switch.port.1.status=disabled"))
        self.assertIn("port 1 is in the uplink's aggregation and would be disabled", "\n".join(logs.output))
        self.assertEqual(sent, [])
        self.assertTrue(b.apply(f"{SITE}\n{lag}"))

    def test_without_an_uplink_nothing_is_guarded(self):
        b, sent = self.live(in_band())
        b.uplink = None
        self.assertTrue(b.apply(f"{SITE}\nswitch.port.2.status=disabled"))
        self.assertIn(" shutdown", sent)

    def test_a_dry_run_says_it_and_still_lists_the_commands(self):
        b = self.backend("198.18.13.5", in_band())
        with self.assertLogs("dragoman.cisco", logging.INFO) as logs:
            self.assertTrue(b.apply(f"{SITE}\nswitch.port.2.status=disabled"))
        text = "\n".join(logs.output)
        self.assertIn("dry run: would not be sent to 198.18.13.5: port 2 is the uplink and would be disabled", text)
        self.assertIn("   shutdown", text)


if __name__ == "__main__":
    unittest.main()

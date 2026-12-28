"""Isolate Network next to interfaces the agent did not make (docs/cisco.md, "Layer 3"): an isolated network is denied to
and from every network the switch routes, whoever made its interface. Against a small IOS that keeps its running config."""
import json
import logging
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401
from tests.test_l3acl import apply_ios_acl
import cisco
import cisco_drift as drift
import cisco_mgmt
import lifecycle

LIST = "ip access-list extended UNIFI-ISOLATE-66"
ALL = "permit ip any any"
OOB = {"interface GigabitEthernet0/0": ["vrf forwarding Mgmt-vrf", "ip address 192.0.2.12 255.255.255.0"]}


def denies(*sides):
    return [e for s in sides for e in (f"deny ip any {s}", f"deny ip {s} any")]


def net(n, vid, ip, purpose="corporate", **more):
    keys = {"id": f"i{n}", "name": f"net{vid}", "vlan": vid, "ip": ip, "mask": "255.255.255.0", "type": "vlan",
            "opmode": "manual", "purpose": purpose, **more}
    return "".join(f"switch.routing_interface.{n}.{k}={v}\n" for k, v in keys.items())


TRANSIT = ("switch.routing_interface.9.id=i9\nswitch.routing_interface.9.name=Inter-VLAN routing\n"
           "switch.routing_interface.9.vlan=4040\nswitch.routing_interface.9.ip=198.18.253.2\n"
           "switch.routing_interface.9.mask=255.255.255.0\n")
GUEST = net(2, 66, "198.18.66.1", "guest")


def config(*nets):
    return ("switch.stp.status=enabled\nswitch.vlan.1.id=1\nswitch.vlan.1.mode=untagged\n"
            "switch.routing_enabled=true\n" + TRANSIT + "".join(nets))


class IOS:
    """The running config, shown as IOS 16.12 does where that matters here: numbered access list entries, ports by name."""

    def __init__(self, hand):
        self.top, self.sections, self.vlans, self.pushes = [], {**OOB, **hand}, {1}, []

    def running(self):
        out = list(self.top)
        for head, lines in self.sections.items():
            out.append(head)
            acl = head.startswith("ip access-list ")
            for i, l in enumerate(lines, start=1):
                if acl:
                    l = f"{i * 10} {l}".replace("deny ", "deny   ").replace("eq 53", "eq domain").replace("eq 67", "eq bootps")
                out.append(f" {l}")
        return "\n".join(out) + "\n"

    async def show(self, cmds):
        vlans = "\n".join(f"{v} VLAN{v} active" for v in sorted(self.vlans))
        return [{"show running-config": self.running(), "show vlan brief": vlans}.get(c, "") for c in cmds]

    async def push(self, cmds, late=(), trust=()):
        self.pushes.append(cmds)
        at = None
        for i, c in enumerate(cmds):
            words = c.split()
            if c.startswith("ip access-list resequence") and words[-1] == "1000":
                head = f"ip access-list extended {words[3]}"
                end = next(k for k in range(i + 1, len(cmds)) if cmds[k].startswith("ip access-list resequence"))
                entries = {10 * k: e for k, e in enumerate(self.sections[head], start=1)}
                self.sections[head] = apply_ios_acl(entries, cmds[i:end + 1])[-1]
                at = "written"
            elif c.startswith("ip access-list resequence"):
                at = None
            elif at == "written":
                continue
            elif c.startswith(("interface ", "ip access-list ", "ip dhcp pool ")):
                at = self.sections.setdefault(c, [])
            elif c.startswith("no ") and c[3:] in self.sections:
                del self.sections[c[3:]]
            elif c.startswith("vlan "):
                self.vlans.add(int(words[1]))
            elif c.strip() == "exit":
                at = None
            else:
                self.line(at if c[:1] == " " and at is not None else self.top, c.strip())
        return [], set(), None

    @staticmethod
    def line(lines, l):
        neg = l.startswith("no ")
        body = l[3:] if neg else l
        fam = drift.family(body)
        lines[:] = [x for x in lines if x != body and not (neg and x.startswith(body + " "))
                    and not (fam and drift.family(x) and drift.family(x)[0] == fam[0])]
        if not neg:
            lines.append(l)
        elif drift.DEFAULT_ON.fullmatch(body) and l not in lines:
            lines.append(l)


class IsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def backend(self, sw):
        env = {"CISCO_HOST": "192.0.2.12", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/1/1-2",
               "CISCO_UPLINK": "2", "CISCO_APPLY": "1", "FIRST_PUSH": "apply"}
        with mock.patch.dict(os.environ, env):
            b = cisco.CiscoBackend(self.tmp.name)
        b._show, b._push = sw.show, sw.push
        return b

    def apply(self, b, cfg):
        with self.assertLogs("dragoman.cisco", logging.INFO) as logs:
            self.assertTrue(b.apply(cfg))
        return "\n".join(logs.output)

    def assertClean(self, b, sw):
        """A drift check finds nothing and sends nothing."""
        n = len(sw.pushes)
        b.verify()
        self.assertEqual((len(sw.pushes), b._clean), (n, True))

    def entries(self, hand, *nets):
        """The isolated network's list after one push; the drift check then has nothing left to do."""
        self.sw = IOS(hand)
        b = self.backend(self.sw)
        self.log = self.apply(b, config(*nets or (GUEST,)))
        self.assertClean(b, self.sw)
        return self.sw.sections[LIST]

    def test_a_hand_made_svi_is_denied_with_the_address_it_has(self):
        # UniFi has 198.18.10.0/24 there; the switch routes something else, and a secondary network besides.
        hand = {"interface Vlan10": ["ip address 203.0.113.65 255.255.255.192",
                                     "ip address 198.51.100.1 255.255.255.0 secondary"]}
        before = list(hand["interface Vlan10"])
        got = self.entries(hand, net(1, 10, "198.18.10.1"), GUEST, net(3, 30, "198.18.30.1"))
        self.assertEqual(got, denies("198.18.30.0 0.0.0.255", "203.0.113.64 0.0.0.63", "198.51.100.0 0.0.0.255") + [ALL])
        self.assertEqual(self.sw.sections["interface Vlan10"], before)

    def test_networks_unifi_does_not_know_are_denied(self):
        got = self.entries({"interface Vlan1": ["ip address 198.51.100.12 255.255.255.0"],
                            "interface GigabitEthernet1/1/1": ["no switchport", "ip address 203.0.113.1 255.255.255.0"],
                            "interface Loopback0": ["ip address 192.0.2.99 255.255.255.255"]})
        self.assertEqual(got, denies("198.51.100.0 0.0.0.255", "203.0.113.0 0.0.0.255", "host 192.0.2.99") + [ALL])

    def test_what_the_switch_does_not_route_is_left_to_the_gateway(self):
        got = self.entries({"interface Vlan1": ["no ip address"],
                            "interface Vlan11": ["ip address 198.18.11.1 255.255.255.0", "shutdown"],
                            "interface Vlan12": ["vrf forwarding OTHER", "ip address 198.18.12.1 255.255.255.0"]},
                           net(1, 1, "198.18.1.1"), GUEST)
        self.assertEqual(got, [ALL])

    def test_the_transit_stays_open_when_its_svi_is_not_the_agents(self):
        self.assertEqual(self.entries({"interface Vlan4040": ["ip address 198.18.253.2 255.255.255.0"],
                                       "interface Vlan10": ["ip address 198.18.10.1 255.255.255.0"]}),
                         denies("198.18.10.0 0.0.0.255") + [ALL])

    def test_dhcp_and_dns_servers_on_a_hand_made_svi_stay_reachable(self):
        hand = {"interface Vlan1": ["ip address 198.51.100.12 255.255.255.0"]}
        relay = {"opmode": "dhcp_relay", "dhcp_relay.1.ip": "198.51.100.1", "dhcp_relay.2.ip": "198.18.30.5"}
        # The second server is on a network the agent routes: denied, as ever.
        got = self.entries(hand, net(2, 66, "198.18.66.1", "guest", **relay), net(3, 30, "198.18.30.1"))
        s = "host 198.51.100.1"
        self.assertEqual(got, [
            f"permit udp any {s} eq 67", f"permit udp {s} eq 67 any", f"permit udp any {s} eq 53",
            f"permit udp {s} eq 53 any", f"permit tcp any {s} eq 53", f"permit tcp {s} eq 53 any"]
            + denies("198.18.30.0 0.0.0.255", "198.51.100.0 0.0.0.255") + [ALL])

    def test_dns_server_of_the_switchs_own_dhcp_pool(self):
        pool = {"opmode": "dhcp_server", "dhcp_server.ipstart": "198.18.66.10", "dhcp_server.ipend": "198.18.66.99",
                "dhcp_server.dns.1": "198.51.100.53", "dhcp_server.dns.2": "203.0.113.53"}
        got = self.entries({"interface Vlan1": ["ip address 198.51.100.12 255.255.255.0"]},
                           net(2, 66, "198.18.66.1", "guest", **pool))
        s = "host 198.51.100.53"
        self.assertEqual(got[:4], [f"permit udp any {s} eq 53", f"permit udp {s} eq 53 any",
                                   f"permit tcp any {s} eq 53", f"permit tcp {s} eq 53 any"])
        self.assertEqual(got[4:], denies("198.51.100.0 0.0.0.255") + [ALL])

    def test_an_isolated_network_on_a_hand_made_svi_is_logged(self):
        sw = IOS({"interface Vlan66": ["ip address 198.18.66.1 255.255.255.0"]})
        log = self.apply(self.backend(sw), config(GUEST))
        self.assertIn("WARNING: routed network 'net66' is NOT isolated", log)
        self.assertEqual(sw.sections["interface Vlan66"], ["ip address 198.18.66.1 255.255.255.0"])
        self.assertNotIn(LIST, sw.sections)

    def test_an_address_by_dhcp(self):
        hand = {"interface Vlan10": ["ip address dhcp"]}
        self.assertEqual(self.entries(hand, net(1, 10, "198.18.10.1"), GUEST), denies("198.18.10.0 0.0.0.255") + [ALL])
        self.assertNotIn("NOT kept from", self.log)
        os.remove(os.path.join(self.tmp.name, "cisco-applied.json"))
        self.assertEqual(self.entries(hand), [ALL])
        self.assertIn("isolated networks are NOT kept from the network on Vlan10", self.log)

    def test_a_secondary_address_typed_on_an_svi_the_agent_made(self):
        sw = IOS({})
        b = self.backend(sw)
        self.apply(b, config(net(1, 10, "198.18.10.1"), GUEST))
        for svi, ip in (("Vlan10", "203.0.113.1"), ("Vlan66", "198.51.100.1")):   # its own is not denied to itself
            sw.sections[f"interface {svi}"].append(f"ip address {ip} 255.255.255.0 secondary")
        b.verify()
        self.assertEqual(sw.sections[LIST], denies("198.18.10.0 0.0.0.255", "203.0.113.0 0.0.0.255") + [ALL])
        self.assertClean(b, sw)

    def test_an_svi_made_by_hand_later(self):
        for find in ("drift check", "push"):
            with self.subTest(find):
                sw = IOS({})
                b = self.backend(sw)
                self.apply(b, config(GUEST))
                sw.sections["interface Vlan10"] = ["ip address 198.18.10.1 255.255.255.0"]
                b.verify() if find == "drift check" else self.apply(b, config(GUEST))
                self.assertEqual(sw.sections[LIST], denies("198.18.10.0 0.0.0.255") + [ALL])
                self.assertClean(b, sw)
                del sw.sections["interface Vlan10"]
                b.verify()
                self.assertEqual(sw.sections[LIST], [ALL])
                self.assertClean(b, sw)
                os.remove(os.path.join(self.tmp.name, "cisco-applied.json"))

    def upgraded(self):
        """A switch as an earlier version left it: Vlan1 by hand, the isolated network's list without it."""
        sw = IOS({"interface Vlan1": ["ip address 198.51.100.12 255.255.255.0"]})
        self.apply(self.backend(sw), config(GUEST))
        sw.sections[LIST] = [ALL]
        path = os.path.join(self.tmp.name, "cisco-applied.json")
        with open(path) as fh:
            record = json.load(fh)
        record["isolation"] = [LIST, f" {ALL}"]
        with open(path, "w") as fh:
            json.dump(record, fh)
        sw.pushes.clear()
        return sw, self.backend(sw)   # a restarted agent

    def test_upgrade_adds_the_entries_once_and_nothing_else(self):
        sw, b = self.upgraded()
        self.apply(b, config(GUEST))
        self.assertEqual(sw.pushes, [[
            "ip access-list resequence UNIFI-ISOLATE-66 1000 1000", LIST, " 1 deny ip any 198.51.100.0 0.0.0.255",
            " 2 deny ip 198.51.100.0 0.0.0.255 any", " exit", "ip access-list resequence UNIFI-ISOLATE-66 10 10"]])
        self.assertClean(b, sw)
        self.apply(b, config(GUEST))
        self.assertEqual(len(sw.pushes), 1)

    def test_a_held_first_push_waits_for_the_new_entries_too(self):
        # Adopted again right after the upgrade: the entries would cut traffic, so they wait like any other change.
        sw, b = self.upgraded()
        b.first.policy = "hold"
        b.adopted()
        self.assertTrue(b.first.held)
        with self.assertLogs("dragoman.cisco", logging.INFO) as logs:
            self.assertEqual(b.apply(config(GUEST)), lifecycle.HELD)
        self.assertIn("isolation: ", "\n".join(logs.output))
        self.assertEqual((sw.pushes, sw.sections[LIST]), ([], [ALL]))
        sw.sections[LIST] = denies("198.51.100.0 0.0.0.255") + [ALL]
        self.apply(b, config(GUEST))
        self.assertFalse(b.first.held)


class HandNetworksTest(unittest.TestCase):
    def test_a_mapped_port_counts_though_the_record_names_it(self):
        port = "TenGigabitEthernet2/1/1"
        nets = cisco_mgmt.hand_networks(f"interface {port}\n ip address 203.0.113.1 255.255.255.0\ninterface Vlan10\n"
                                        " ip address 198.18.10.1 255.255.255.0\n", {port: [], "Vlan10": []})
        self.assertEqual([(name, list(map(str, n))) for name, n in nets], [(port, ["203.0.113.0/24"])])


if __name__ == "__main__":
    unittest.main()

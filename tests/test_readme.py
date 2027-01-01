"""The README's switch table and docs/features.md against the code: every backend is listed, with the features it claims."""
import importlib
import os
import re
import unittest

import tests.util
import horaco_more
import settings

COLUMNS = {"Catalyst": "cisco", "RouterOS": "routeros", "SwOS Lite": "swos", "SwOS": "swos_full", "TP-Link": "tplink", "Zyxel": "zyxel", "Horaco": "horaco", "Juniper": "junos",
           "EdgeSwitch": "edgeswitch", "Dell": "dellos6", "ICX": "fastiron", "RTLPlayground": "rtlplayground", "SG350": "sg350",
           "Netgear NSDP": "netgear_nsdp"}
# Switches the snmp backend changes only when a setting of their own is on.
OPTIONS = {"Older Catalysts": "catalyst", "GS348T": "gs348t", "Aruba 1930": "aruba1930", "3850 PoE": "iosxe_poe",
           "3850 ports": "iosxe_ports"}
# What a backend claims on some of its switches only: "some" in the table.
SOME = {"horaco": horaco_more.FEATURES}
# Table row: the capabilities.FEATURES names behind it. Rows without one (port names, mirroring) are not in here.
ROWS = {
    "VLANs, tagged and untagged": {"vlan-access", "vlan-tagging"},
    "Spanning tree": {"stp"},
    "Edge ports, BPDU guard": {"stp-auto-edge", "stp-bpdu-guard"},
    "Loop protection": {"loop-protection"},
    "Link aggregation (LACP)": {"lacp"},
    "IGMP snooping": {"igmp-snooping"},
    "Port isolation": {"isolation"},
    "Storm control": {"storm-control"},
    "Egress rate limits": {"egress-rate-limit"},
    "Jumbo frames": {"jumbo"},
    "DHCP snooping": {"dhcp-snooping"},
    "Port security": {"port-security"},
    "802.1X with RADIUS": {"dot1x"},
    "Voice VLAN (LLDP-MED)": {"lldp-med"},
    "ACL rules by IP address": {"acl-ip"},
    "ACL rules by MAC address": {"acl-mac"},
    "Routing, static routes, DHCP server": {"l3-routing"},
    "QoS profiles": {"qos-profile"},
}


def read(*path):
    with open(os.path.join(tests.util.ROOT, *path)) as fh:
        return fh.read()


def section(text, title):
    return text.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def table(text):
    rows = [[c.strip() for c in line.strip("|").split("|")] for line in text.splitlines() if line.startswith("|")]
    return rows[0], rows[2:]


def features(backend):
    """The features set of the backend's class, without making one (that needs a switch's settings)."""
    module = importlib.import_module(backend)
    found = [c.features for c in vars(module).values()
             if isinstance(c, type) and c.__module__ == backend and getattr(c, "features", None)]
    # The profile-only and combined 3850 variants must make the same static claims.
    assert len(found) == (2 if backend == "iosxe_ports" else 1) and all(f == found[0] for f in found), backend
    return found[0]


class Readme(unittest.TestCase):
    def setUp(self):
        self.readme = read("README.md")

    def test_every_backend_is_in_the_switch_table(self):
        check = settings.BY_NAME["DEVICE_BACKEND"].check
        backends = [f[:-3] for f in os.listdir(os.path.join(tests.util.ROOT, "agent")) if f.endswith(".py")]
        backends = [b for b in backends if self.accepted(check, b)]
        self.assertGreaterEqual(len(backends), 8)
        rows = table(section(self.readme, "Does it work with my switch?"))[1]
        guides = {}
        for row in rows:
            guides.setdefault(re.search(r"\(docs/([\w-]+)\.md", row[-1]).group(1).replace("-", "_"), set()).add(row[2])
        self.assertEqual(set(guides), set(backends) | {"switch", "esp32"})
        for row in rows:
            self.assertIn(row[1], ("Yes", "Early"), row[0])
        # "No" and "Early, ..." are for backends that only show a switch unless a setting of its own is on.
        changes = {b for b in backends if guides[b] & {"Yes", "Early"}}
        self.assertEqual(changes, {b for b in backends if "vlan-access" in features(b)})
        self.assertEqual(changes, set(COLUMNS.values()))

    @staticmethod
    def accepted(check, value):
        try:
            check(value)
        except ValueError:
            return False
        return True

    def test_feature_table_matches_what_the_backends_claim(self):
        text = read("docs", "features.md")
        cells, names = {}, set()
        for title in ("Switches with a command line or an API", "Switches with a web page or SNMP"):
            head, rows = table(section(text, title))
            for row in rows:
                self.assertEqual(len(row), len(head), row[0])
                names.add(row[0])
                cells.update({(row[0], column): mark for column, mark in zip(head[1:], row[1:])})
        backends = COLUMNS | OPTIONS
        self.assertEqual({column for _, column in cells}, set(backends) | {"OpenWrt"})
        self.assertLessEqual(set(ROWS), names)
        for name, needs in ROWS.items():
            for column, backend in backends.items():
                with self.subTest(row=name, column=column):
                    mark = "–" if not needs <= features(backend) else "some" if needs & SOME.get(backend, set()) else "✅"
                    # A row that no switch of a table has is left out of that table.
                    self.assertEqual(cells.get((name, column), "–"), mark)

    def test_links_lead_somewhere(self):
        links = [(page, *link) for page in ("README.md", "docs/features.md")
                 for link in re.findall(r"\]\((?!https?:)([^)#]*)(?:#([^)]*))?\)", read(page))]
        for page, target, anchor in links:
            with self.subTest(page=page, target=target, anchor=anchor):
                path = os.path.normpath(os.path.join(os.path.dirname(page), target)) if target else page
                self.assertTrue(os.path.exists(os.path.join(tests.util.ROOT, path)))
                if anchor:
                    heads = re.findall(r"^#+ (.*)$", read(path), re.M)
                    self.assertIn(anchor, [re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in heads])


if __name__ == "__main__":
    unittest.main()

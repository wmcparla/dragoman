"""One Catalyst 3850 member, all copper ports followed by four explicitly named network module cages."""

import re
from typing import NamedTuple

import portcfg

LONG = {"Gi": "GigabitEthernet", "Te": "TenGigabitEthernet"}
PROFILES = (("Gi", "Gi", "Gi", "Gi"), ("Gi", "Gi", "Te", "Te"), ("Te", "Te", "Te", "Te"))
SFP_1G_CAPS = 1048608     # as in cisco.py, a gigabit cage


def names(spec):
    """The four native ifNames in physical order. A 1G optic can still use a Te interface."""
    cages = tuple(spec.split(","))
    if (tuple(p[:2] for p in cages) not in PROFILES or not re.fullmatch(r"(Gi|Te)[1-8]/1/1", cages[0])
            or any(p[2:] != f"{cages[0][2]}/1/{n}" for n, p in enumerate(cages, 1))):
        raise ValueError("list four native ifNames on one member in cage order, e.g. Gi1/1/1,Gi1/1/2,Te1/1/3,Te1/1/4")
    return cages


def long_name(name):
    return LONG[name[:2]] + name[2:]


class PortMap(NamedTuple):
    indices: tuple
    cages: tuple

    @property
    def member(self):
        return self.cages[0][2]

    @property
    def copper(self):
        return len(self.indices) - len(self.cages)

    def ifname(self, n):
        if type(n) is not int or not 1 <= n <= len(self.indices):
            raise ValueError("port outside IOS XE map")
        return f"Gi{self.member}/0/{n}" if n <= self.copper else self.cages[n - self.copper - 1]

    def interface(self, n):
        """The long IOS name for this UniFi port. Call validate on a fresh IF-MIB before a write."""
        return long_name(self.ifname(n))

    def validate(self, ifs):
        """Never substitute a similar name, another member or a second ifIndex for a cage."""
        from snmp import ETHERNET, label

        wanted = {}
        for n, i in enumerate(self.indices, 1):
            name, descr = self.ifname(n), self.interface(n)
            if (ifs["type"].get(i) not in ETHERNET or ifs["name"].get(i) != name.encode()
                    or ifs["descr"].get(i) != descr.encode()):
                raise ValueError(f"SNMP_PORTS: expected Ethernet {name} ({descr}) at ifIndex {i}")
            wanted[name] = wanted[descr] = i

        # Some modules expose both Gi and Te rows for a physical cage. The unused
        # personality must be down, absent or lower-layer-down, even after a reload.
        others = {("Te" if p.startswith("Gi") else "Gi") + p[2:] for p in self.cages}
        alternate = others | {long_name(p) for p in others}
        for key in ("name", "descr"):
            for i, raw in ifs[key].items():
                name = label(raw)
                copper = re.fullmatch(rf"(?:Gi|GigabitEthernet){self.member}/0/([1-9][0-9]?)", name)
                if copper and int(copper[1]) > self.copper:
                    raise ValueError("SNMP_PORTS: incomplete copper bank before the four cages")
                if name in wanted and wanted[name] != i:
                    raise ValueError(f"SNMP_PORTS: duplicate {name} in IF-MIB")
                if name in alternate and ifs["oper"].get(i) not in (2, 6, 7):
                    raise ValueError(f"IOSXE_SFP_PORTS: conflicting interface {name} on the same cage")


def from_env(env):
    """None leaves ordinary SNMP discovery and other backends alone."""
    spec = env.get("IOSXE_SFP_PORTS")
    if not spec:
        return None
    mapping = PortMap(tuple(env.get("SNMP_PORTS", "auto").split(",")), names(spec))
    if (mapping.copper not in (24, 48) or len(set(mapping.indices)) != len(mapping.indices)
            or any(not re.fullmatch(r"[1-9][0-9]{0,9}", i) or int(i) > 2147483647 for i in mapping.indices)):
        raise ValueError("SNMP_PORTS: list each distinct ifIndex separately, 24 or 48 copper ports then four IOSXE_SFP_PORTS")
    if not 0 <= int(env.get("SNMP_UPLINK") or 0) <= len(mapping.indices):
        raise ValueError("SNMP_UPLINK: outside the IOSXE_SFP_PORTS map")
    for name in ("GS348T_CONTROL", "CATALYST_CONTROL", "ARUBA1930_CONTROL"):
        if env.get(name) == "1":
            raise ValueError(f"IOSXE_SFP_PORTS is incompatible with {name}")
    if env.get("IOSXE_POE_MEMBER", mapping.member) != mapping.member:
        raise ValueError("IOSXE_POE_MEMBER must match IOSXE_SFP_PORTS")
    if any(n > mapping.copper for n in portcfg.port_numbers(env.get("IOSXE_POE_PORTS", ""))):
        raise ValueError("IOSXE_POE_PORTS must contain only mapped copper ports")
    return mapping

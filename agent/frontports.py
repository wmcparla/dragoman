"""Which ports a Catalyst or a Juniper has, for discover.py. Both name more or fewer interfaces than there are holes in the front.

  Catalyst   lists the ports of every uplink module it could have. Those of a module that is not fitted, or that the fitted one
             has under another name, are "not present"; a cage without a module in it is only "down"
  Juniper    has no interface for an empty cage at all. The status of its port blocks says how many ports each has

Pure functions of the switch's answers. Unsure raises with the reason; the ports can always be named by hand.
"""

import re


class Unsure(ValueError):
    """The answers do not say which ports the switch has."""


def catalyst(interfaces):
    """(CISCO_PORTS, names left out) from Cisco-IOS-XE-interfaces-oper's list."""
    found, left = {}, []
    for i in interfaces:
        name = i.get("name") or ""
        m = re.fullmatch(r"([A-Za-z]+)(\d+)/(\d+)/(\d+)", name)
        if not m or i.get("oper-status") == "if-oper-state-not-present" or m[1].startswith("AppGig"):
            continue
        place = tuple(int(n) for n in m.groups()[1:])
        if m[1] not in ("GigabitEthernet", "TenGigabitEthernet"):
            left.append(name)
        elif place in found:
            raise Unsure(f"the switch has both {found[place]} and {name}, and only one of them is a port")
        else:
            found[place] = name
    if len({member for member, _, _ in found}) > 1:
        raise Unsure("the switch is a stack; name one member's ports")
    if not found:
        raise Unsure("the switch lists no gigabit or 10 gigabit port")
    parts = []
    for (member, slot, n), name in sorted(found.items()):
        head = f"{name[:2]}{member}/{slot}/"
        if parts and parts[-1][0] == head and parts[-1][2] == n - 1:
            parts[-1][2] = n
        else:
            parts.append([head, n, n])
    return ",".join(f"{h}{a}" if a == b else f"{h}{a}-{b}" for h, a, b in parts), left


def juniper(names, blocks):
    """The front ports in order. `names` are the physical interfaces there are; `blocks` {(fpc, pic): type} from `show chassis fpc
    pic-status`, such as "24x10/100/1000 Base-T" or "4x10G SFP/SFP+"."""
    there = {}
    for name in names:
        m = re.fullmatch(r"(ge|mge|xe|et)-(\d+)/(\d+)/(\d+)", name)
        if m:
            there[tuple(int(n) for n in m.groups()[1:])] = name
        elif re.fullmatch(r"(xe|et|ge)-\d+/\d+/\d+:\d+", name):
            raise Unsure(f"a port is split into channels ({name})")
    if len({fpc for fpc, _ in blocks} | {fpc for fpc, _, _ in there}) > 1:
        raise Unsure("the switch is a virtual chassis; name one member's ports")
    for (fpc, pic), words in blocks.items():
        m = re.match(r"\s*(\d+)\s*x\s*(.+)", words)
        # An empty SFP+ cage is named for the faster module it takes. A QSFP port without an interface may be a stacking port.
        if m and "SFP" in m[2] and "QSFP" not in m[2]:
            for n in range(min(int(m[1]), 64)):
                there.setdefault((fpc, pic, n), f"xe-{fpc}/{pic}/{n}")
    if not there:
        raise Unsure("the switch lists no port")
    return [there[place] for place in sorted(there)]

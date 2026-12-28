"""What to send to a MikroTik on full SwOS so that it runs the controller's config (docs/swos_full.md, "Changing the switch").

Every page is sent with the fields, and in the order, that the switch's own web page sends (index.html of SwOS 2.20 for the
CSS328 and CRS328-24P-4S+). Only ports that differ are changed: for every other port the values go back as they were read.
No connection is made here.
"""

from typing import NamedTuple

import portcfg
import swos
from swos import ANY, ONLY_TAGGED, ONLY_UNTAGGED, bit

STRICT = 3
POE_OFF, POE_ON, POE_AUTO = 0, 1, 2
STATIC = 2                      # lacp.b mode
NAME_MAX = 16                   # characters in a port name
VLAN_MAX = 250                  # rows in the VLAN table
# The web page is built for one switch, and others leave out or add fields (combo ports, 40G).
MODELS = ("CRS328-24P-4S+", "CSS328-24P-4S+")
LINK = ("en", "nm", "an", "spdc", "dpxc", "fctc", "fctr", "sfpr")
FWD = ("vlan", "vlni", "dvid", "fvid")
VLAN = ("vid", "nm", "piso", "lrn", "mrr", "igmp", "mbr")
RSTP = ("ena",)
POE = ("poe", "prio", "lvl", "lldp")
PAGES = ("vlan.b", "fwd.b", "link.b", "rstp.b", "poe.b")
NEW_VLAN = {"nm": "", "piso": 1, "lrn": 1, "mrr": 0, "igmp": 0}   # what the web page fills a new row with
LISTS = {"nm", "spdc", "sfpr", "vlan", "vlni", "dvid", "poe", "prio", "lvl"}


class Raw(NamedTuple):
    """The pages as read; `poe` is None where PoE is not the agent's."""
    fwd: dict
    vlan: list
    link: dict
    rstp: dict
    lacp: dict
    model: str = ""
    poe: dict | None = None
    closed: frozenset = frozenset()     # the uplink and the ports in SWOS_PROTECT

    @property
    def count(self):
        return self.link["prt"]

    @property
    def sfp(self):
        return self.link["sfp"]


def unknown(raw):
    """Why nothing can be written to a switch with these pages, in words; empty when it can."""
    if raw.model not in MODELS:
        return [f"writing is known for {' and '.join(MODELS)} only, and this is {raw.model or 'an unknown model'}"]
    if raw.link.get("comb") or raw.link.get("qsfp"):
        return ["the switch has combo or QSFP ports, whose settings the agent does not know"]
    out = []
    for page, value, fields, count in (("link.b", raw.link, LINK, raw.count), ("fwd.b", raw.fwd, FWD, raw.count),
                                       ("rstp.b", raw.rstp, RSTP, raw.count), ("lacp.b", raw.lacp, ("mode", "grp"), raw.count),
                                       ("poe.b", raw.poe, POE, raw.count - raw.sfp)):
        for name in fields if value is not None else ():
            v = value.get(name)
            if not (isinstance(v, list) and len(v) == count if name in LISTS | {"mode", "grp"} else isinstance(v, int)):
                out.append(f"{page}: {name} is not as expected")
    if any(set(v) != set(VLAN) for v in raw.vlan):
        out.append("vlan.b: a VLAN has other settings than expected")
    return out


def changed(want, live):
    """The ports a push of `want` changes."""
    return {where for where, _, _ in portcfg.diff(want, live) if where != "switch"}


def _only_own_vlans(idx, want, live, raw, fwd, own, gone):
    """Whether all that changes on a port is that it gets, tagged, a VLAN the switch did not have or the agent made (`own`),
    or loses one the agent made and the controller no longer has (`gone`). What the port carried before is not touched."""
    p, have, i = want.ports[idx], live.ports[idx], idx - 1
    if p._replace(tagged=have.tagged) != have:
        return False
    theirs = {v["vid"] for v in raw.vlan} - own | {1}
    same = all(fwd[k][i] == raw.fwd[k][i] for k in ("vlan", "vlni", "dvid")) and bit(fwd["fvid"], i) == bit(raw.fwd["fvid"], i)
    return same and not (p.tagged - have.tagged) & theirs and have.tagged - p.tagged <= gone


def _cut_by_vlan_1(want, live, raw, closed):
    """Why VLAN 1 must not be added to the table: a port in `closed` has it as its default VLAN without being a member. Whether
    its untagged frames still get through next to a row that leaves it out is not known (docs/swos_full.md)."""
    if 1 not in added(want, live, raw):
        return []
    members = _members(want, live, raw)[1]
    ports = [i for i in sorted(closed) if i <= raw.count and raw.fwd["dvid"][i - 1] == 1 and not bit(members, i - 1)]
    return [f"VLAN 1 would be added to the switch's table without ports {ports} (SWOS_UPLINK, SWOS_PROTECT), whose default VLAN it is: "
            "that may cut them off. Choose another untagged VLAN, or add VLAN 1 with these ports on the switch first"] if ports else []


def refusals(want, live, raw, uplink, protect=frozenset(), own=frozenset(), gone=frozenset()):
    """Why `want` must not be sent, in words; empty when it may be. Nothing on SwOS undoes a change that cuts the agent
    off, so the uplink is not the controller's to change, but for the VLANs the agent itself adds (_only_own_vlans)."""
    out = unknown(raw)
    if out:
        return out
    if not uplink:
        out.append("SWOS_UPLINK is not set, so the port that must stay reachable is not known")
    else:
        out += portcfg.no_link(uplink, {i + 1 for i in range(raw.count) if bit(raw.link.get("lnk", 0), i)}, "SWOS_UPLINK")
    fwd = _pages(want, live, raw)["fwd.b"]
    kept = {i for i in frozenset(protect) | {uplink} - {0, None} if not _only_own_vlans(i, want, live, raw, fwd, own, gone)}
    out += portcfg.protected(want, live, kept & {uplink}, "SWOS_UPLINK")
    out += portcfg.protected(want, live, kept - {uplink}, "SWOS_PROTECT")
    out += _cut_by_vlan_1(want, live, raw, (frozenset(protect) | {uplink}) - {0, None})
    for idx in sorted(changed(want, live)):
        if raw.lacp["grp"][idx - 1] or raw.lacp["mode"][idx - 1] == STATIC:
            out.append(f"port {idx} is in a link aggregation: take it out on the switch first")
        if want.ports[idx].native is None and 1 in want.ports[idx].tagged:
            out.append(f"port {idx}: VLAN 1 tagged without an untagged VLAN is not translated")
    rows = {v["vid"] for v in raw.vlan} | set(_members(want, live, raw))
    if len(rows) > VLAN_MAX:
        out.append(f"{len(rows)} VLANs: the switch holds {VLAN_MAX}")
    return out


def moved(want, live):
    """The ports whose VLANs change, or are to be written again: read_config() left `odd` on such a port."""
    return [i for i, p in want.ports.items() if (p.native, p.tagged) != (live.ports[i].native, live.ports[i].tagged) or live.ports[i].odd]


def _members(want, live, raw):
    """{VLAN: mask of its members} with `want`."""
    out = {v["vid"]: v["mbr"] for v in raw.vlan}
    for idx in moved(want, live):
        p, one = want.ports[idx], 1 << idx - 1
        wanted = p.tagged | ({p.native} if p.native else set())
        for v in set(out) | wanted:
            out[v] = out.get(v, 0) | one if v in wanted else out[v] & ~one
    return out


def _posted(page, fields):
    return {k: page[k] for k in fields}


def _table(members, raw):
    """vlan.b with these members. A VLAN that loses its last port keeps its row, name and settings."""
    rows = {v["vid"]: v for v in raw.vlan}
    return [_posted({**rows.get(vid, NEW_VLAN), "vid": vid, "mbr": mbr}, VLAN) for vid, mbr in sorted(members.items())]


def added(want, live, raw):
    """The VLANs a push of `want` adds to the switch's table."""
    return set(_members(want, live, raw)) - {v["vid"] for v in raw.vlan}


def unused(raw, gone):
    """The VLANs of `gone` that no port uses and whose row is still as the agent made it."""
    return {v["vid"] for v in raw.vlan if v["vid"] in gone and not v["mbr"] and v["vid"] not in raw.fwd["dvid"]
            and all(v[k] == x for k, x in NEW_VLAN.items())}


def without(vids, raw):
    """vlan.b as read, less the rows of `vids`."""
    return _table({v["vid"]: v["mbr"] for v in raw.vlan if v["vid"] not in vids}, raw)


def _pages(want, live, raw):
    """{page: value} that make the switch run `want`, for the pages that hold one value per port."""
    fwd, link = ({k: list(v) if isinstance(v, list) else v for k, v in _posted(page, fields).items()}
                 for page, fields in ((raw.fwd, FWD), (raw.link, LINK)))
    for idx in moved(want, live):
        i, p, have = idx - 1, want.ports[idx], live.ports[idx]
        if p.native != have.native:
            fwd["vlni"][i] = ONLY_TAGGED if p.native is None else ANY
            fwd["dvid"][i] = p.native or 1
        elif p.native is None and fwd["dvid"][i] in p.tagged:
            fwd["dvid"][i] = 1            # its default VLAN would leave the port untagged
        if p.native and not p.tagged:     # an access port ("Block All"): what comes in with a tag is dropped
            if idx not in raw.closed or p.native != have.native:   # there only a VLAN of the agent's own can have gone
                fwd["vlni"][i] = ONLY_UNTAGGED
        elif fwd["vlni"][i] == ONLY_UNTAGGED:
            fwd["vlni"][i] = ANY
        fwd["vlan"][i] = STRICT
        fwd["fvid"] &= ~(1 << i)
    rstp, poe = _posted(raw.rstp, RSTP), None if raw.poe is None else {**_posted(raw.poe, POE), "poe": list(raw.poe["poe"])}
    for idx, p in want.ports.items():
        i, have = idx - 1, live.ports[idx]
        if p.name != have.name:
            link["nm"][i] = (p.name or swos.default_name(i, raw.count, raw.sfp)).encode("ascii").hex()
        if p.enabled != have.enabled:
            link["en"] ^= 1 << i
        if p.stp != have.stp:
            rstp["ena"] ^= 1 << i
        if poe and None not in (p.poe, have.poe) and p.poe != have.poe:
            poe["poe"][i] = POE_AUTO if p.poe else POE_OFF
    return {"fwd.b": fwd, "link.b": link, "rstp.b": rstp, **({"poe.b": poe} if poe else {})}


def before(page, raw):
    """What puts the settings of `page` back as they were read."""
    if page == "vlan.b":
        return _table({v["vid"]: v["mbr"] for v in raw.vlan}, raw)
    value, fields = {"fwd.b": (raw.fwd, FWD), "link.b": (raw.link, LINK), "rstp.b": (raw.rstp, RSTP), "poe.b": (raw.poe, POE)}[page]
    return _posted(value, fields)


def operations(want, live, raw):
    """[(page, value)] in an order that never leaves a port in a VLAN it is not a member of: the VLANs are widened before
    the ports move and narrowed after."""
    pages, now, goal, ops = _pages(want, live, raw), {v["vid"]: v["mbr"] for v in raw.vlan}, _members(want, live, raw), []
    if pages["fwd.b"] != before("fwd.b", raw):
        wide = swos.merged(now, goal)
        if wide != now:
            ops.append(("vlan.b", _table(wide, raw)))
            now = wide
        ops.append(("fwd.b", pages["fwd.b"]))
    if goal != now:
        ops.append(("vlan.b", _table(goal, raw)))
    return ops + [(p, v) for p, v in pages.items() if p != "fwd.b" and v != before(p, raw)]


def restore(sent, want, live, raw):
    """[(page, value)] that put back the pages in `sent`, whatever became of them. A VLAN the push added stays, without
    members, until the last step takes it out."""
    out = []
    if "fwd.b" in sent:
        out = [("vlan.b", _table(swos.merged({v["vid"]: v["mbr"] for v in raw.vlan}, _members(want, live, raw)), raw)),
               ("fwd.b", before("fwd.b", raw))]
    if "vlan.b" in sent or out:
        out.append(("vlan.b", before("vlan.b", raw)))
    return out + [(p, before(p, raw)) for p in ("link.b", "rstp.b", "poe.b") if p in sent]

"""What to send to a MikroTik on full SwOS so that it runs the controller's config (docs/swos_full.md, "Changing the switch").

Every page is sent with the fields, and in the order, that the switch's own web page sends (index.html of SwOS 2.20 for the
CSS328 and CRS328-24P-4S+, and of SwOS 2.16 for the CSS106-5G-1S). Only ports that differ are changed: for every other port the
values go back as they were read.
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
LISTS = {"nm", "spdc", "sfpr", "vlan", "vlni", "dvid", "vlnh", "poe", "prio", "lvl"}
AS_IS, STRIP, ADD, OUT = 0, 1, 2, 3     # vlan.b prt on a CSS106: what a port does with the tag of frames that leave in the VLAN


class Layout(NamedTuple):
    """The fields one kind of switch has on the pages the agent writes."""
    models: tuple
    link: tuple
    fwd: tuple
    vlan: tuple
    new_vlan: dict


FULL = Layout(MODELS, LINK, FWD, VLAN, NEW_VLAN)
# An older switch chip: a VLAN has a value per port (prt) in place of a mask of members, and there is no lacp.b.
CSS106 = Layout(("CSS106-5G-1S",), ("en", "nm", "an", "spdc", "dpxc", "fct"), (*FWD, "vlnh"), ("vid", "ivl", "igmp", "prt"),
                {"ivl": 0, "igmp": 0})


def layout(link):
    return CSS106 if "prt" not in link and "fct" in link else FULL


def full_link(link):
    """A CSS106's link.b with what the others say of their ports: how many there are, and which one is the cage."""
    count = len(link["nm"])
    return {**link, "prt": count, "sfp": 1, "sfpo": count - 1}


def full_vlan(rows):
    """A CSS106's vlan.b with the mask of members the others have."""
    return [{**v, "mbr": swos.mask_of(i for i, how in enumerate(v["prt"]) if how != OUT)} for v in rows]


def default_name(i, link):
    """SwOS's own name of port index `i`. The CSS106 does not number its one cage."""
    return "SFP" if "fct" in link and i == link["sfpo"] else swos.default_name(i, link["prt"], link["sfp"])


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

    @property
    def layout(self):
        return CSS106 if "fct" in self.link else FULL     # full_link() has given it a "prt"


def unknown(raw):
    """Why nothing can be written to a switch with these pages, in words; empty when it can."""
    kind = raw.layout
    if raw.model not in kind.models:
        return [f"writing is known for {', '.join(FULL.models + CSS106.models)} only, and this is {raw.model or 'an unknown model'}"]
    if raw.link.get("comb") or raw.link.get("qsfp"):
        return ["the switch has combo or QSFP ports, whose settings the agent does not know"]
    out = []
    for page, value, fields, count in (("link.b", raw.link, kind.link, raw.count), ("fwd.b", raw.fwd, kind.fwd, raw.count),
                                       ("rstp.b", raw.rstp, RSTP, raw.count), ("lacp.b", raw.lacp, ("mode", "grp"), raw.count),
                                       ("poe.b", raw.poe, POE, raw.count - raw.sfp)):
        for name in fields if value is not None else ():
            v = value.get(name)
            if not (isinstance(v, list) and len(v) == count if name in LISTS | {"mode", "grp"} else isinstance(v, int)):
                out.append(f"{page}: {name} is not as expected")
    if any(set(v) != {*kind.vlan, "mbr"} for v in raw.vlan) or kind is CSS106 and any(
            len(v["prt"]) != raw.count or not set(v["prt"]) <= {AS_IS, STRIP, ADD, OUT} for v in raw.vlan):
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


def _table(members, raw, fwd=None, ports=()):
    """vlan.b with these members. A VLAN that loses its last port keeps its row, name and settings. `ports` are the ones that
    change, and `fwd` is the fwd.b that goes with them."""
    rows, kind = {v["vid"]: v for v in raw.vlan}, raw.layout
    full = [{**rows.get(vid, kind.new_vlan), "vid": vid, "mbr": mbr} for vid, mbr in sorted(members.items())]
    if kind is CSS106:
        full = [{**v, "prt": _egress(v, rows.get(v["vid"]), raw, fwd or raw.fwd, ports)} for v in full]
    return [_posted(v, kind.vlan) for v in full]


def _egress(row, was, raw, fwd, ports):
    """A CSS106's prt for this row: without a tag where it is the port's default VLAN, with one elsewhere. A port that does not
    change keeps its value, and so does one that is in the VLAN as before: "leave as is" does the same (docs/swos_full.md, "CSS106").
    The uplink and the ports in SWOS_PROTECT keep whatever they had: another value there can cut the agent off."""
    out = []
    for i in range(raw.count):
        native, had = fwd["dvid"][i] == row["vid"], was["prt"][i] if was else OUT
        wanted = STRIP if native else ADD
        if not bit(row["mbr"], i):
            out.append(OUT)
        elif had != OUT and (i + 1 not in ports or i + 1 in raw.closed or had == wanted or had == AS_IS and native == (raw.fwd["dvid"][i] == row["vid"])):
            out.append(had)
        else:
            out.append(wanted)
    return out


def added(want, live, raw):
    """The VLANs a push of `want` adds to the switch's table."""
    return set(_members(want, live, raw)) - {v["vid"] for v in raw.vlan}


def unused(raw, gone):
    """The VLANs of `gone` that no port uses and whose row is still as the agent made it."""
    return {v["vid"] for v in raw.vlan if v["vid"] in gone and not v["mbr"] and v["vid"] not in raw.fwd["dvid"]
            and all(v[k] == x for k, x in raw.layout.new_vlan.items())}


def without(vids, raw):
    """vlan.b as read, less the rows of `vids`."""
    return _table({v["vid"]: v["mbr"] for v in raw.vlan if v["vid"] not in vids}, raw)


def _pages(want, live, raw):
    """{page: value} that make the switch run `want`, for the pages that hold one value per port."""
    fwd, link = ({k: list(v) if isinstance(v, list) else v for k, v in _posted(page, fields).items()}
                 for page, fields in ((raw.fwd, raw.layout.fwd), (raw.link, raw.layout.link)))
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
        if raw.layout is CSS106 and idx in raw.closed and p.native == have.native and fwd["vlan"][i]:
            continue        # it comes with no port strict: the uplink takes a new VLAN as it is. On "disabled" it ignores the table: refused
        fwd["vlan"][i] = STRICT
        fwd["fvid"] &= ~(1 << i)
    rstp, poe = _posted(raw.rstp, RSTP), None if raw.poe is None else {**_posted(raw.poe, POE), "poe": list(raw.poe["poe"])}
    for idx, p in want.ports.items():
        i, have = idx - 1, live.ports[idx]
        if p.name != have.name:
            link["nm"][i] = (p.name or default_name(i, raw.link)).encode("ascii").hex()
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
        return [_posted(v, raw.layout.vlan) for v in sorted(raw.vlan, key=lambda v: v["vid"])]
    value, fields = {"fwd.b": (raw.fwd, raw.layout.fwd), "link.b": (raw.link, raw.layout.link), "rstp.b": (raw.rstp, RSTP),
                     "poe.b": (raw.poe, POE)}[page]
    return _posted(value, fields)


def operations(want, live, raw):
    """[(page, value)] in an order that never leaves a port in a VLAN it is not a member of: the VLANs are widened before
    the ports move and narrowed after."""
    pages, have, ops, ports = _pages(want, live, raw), before("vlan.b", raw), [], moved(want, live)
    goal = _members(want, live, raw)
    if pages["fwd.b"] != before("fwd.b", raw):
        wide = _table(swos.merged({v["vid"]: v["mbr"] for v in raw.vlan}, goal), raw, pages["fwd.b"], ports)
        if wide != have:
            ops.append(("vlan.b", wide))
            have = wide
        ops.append(("fwd.b", pages["fwd.b"]))
    narrow = _table(goal, raw, pages["fwd.b"], ports)
    if narrow != have:
        ops.append(("vlan.b", narrow))
    return ops + [(p, v) for p, v in pages.items() if p != "fwd.b" and v != before(p, raw)]


def restore(sent, want, live, raw):
    """[(page, value)] that put back the pages in `sent`, whatever became of them. A VLAN the push added stays, without
    members, until the last step takes it out."""
    out = []
    if "fwd.b" in sent:
        out = [("vlan.b", _table(swos.merged({v["vid"]: v["mbr"] for v in raw.vlan}, _members(want, live, raw)), raw,
                                   _pages(want, live, raw)["fwd.b"], moved(want, live))),
               ("fwd.b", before("fwd.b", raw))]
    if "vlan.b" in sent or out:
        out.append(("vlan.b", before("vlan.b", raw)))
    return out + [(p, before(p, raw)) for p in ("link.b", "rstp.b", "poe.b") if p in sent]

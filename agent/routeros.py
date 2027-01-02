"""MikroTik backend: a RouterOS 7 switch behind the UniFi controller, over its REST API (docs/routeros.md).

  read     /interface, /interface/ethernet/monitor, the bridge's ports, MAC table and spanning-tree root,
           /ip/neighbor/lldp, /system/resource
  LAG      a UniFi aggregation is an LACP bond dragoman-lag<N>, which takes its ports' place in the bridge
  PoE      only with ROUTEROS_POE set: written from MikroTik's manual, never run on a switch
  write    each port's pvid, frame types, edge and BPDU guard on the bridge, its comment (the UniFi name) and whether
           it is disabled, the bridge VLAN table, and the bridge's VLAN filtering and priority
  safety   RouterOS has no transaction, and every change is saved at once. So a scheduler entry is armed on the switch
           first: unless the agent reads its config back over a new connection and removes the entry, the switch puts
           the old settings back by itself (ROUTEROS_ROLLBACK seconds). A config that would change a port in
           ROUTEROS_PROTECT is not sent at all

  read-only  with ROUTEROS_READ_ONLY=1 none of the writes: ReadOnly lets no request through that could change the switch,
           the controller is offered no feature, and its config is taken without being looked at

Only what is on ROUTEROS_PORTS is changed: other bridge ports, and the bridge's own place in a VLAN (how the switch is
managed in band), stay as they are. The password goes over HTTPS only, to the pinned certificate (pin.py).
"""

import base64
import http.client
import json
import logging
import os
import re
import time

from backend import POE_8023AF, POE_8023AT
from cisco_lagmirror import annotate
import polled
import portcfg
import webread
from polled import PolledBackend

log = logging.getLogger("dragoman.routeros")

TIMEOUT = 20
PAUSE = 0.5                      # seconds between the requests of a reading, with ROUTEROS_READ_EVERY set
# What a reading uses of /interface, whose full answer is several times as long.
INTERFACE = (".id,name,type,default-name,running,disabled,rx-byte,tx-byte,rx-packet,tx-packet,rx-drop,tx-drop,rx-error,"
             "tx-error,link-downs")
HOST = "mac-address,interface,on-interface,vid,local,invalid,dynamic"
LLDP = "interface,mac-address,lldp-chassis-id,lldp-port-id,lldp-port-description"
_SFP_ID = {"sfp-vendor-name": "sfp_vendor", "sfp-vendor-part-number": "sfp_part",
           "sfp-vendor-serial": "sfp_serial", "sfp-vendor-revision": "sfp_rev"}
_SFP_READINGS = {"sfp-temperature": ("sfp_temperature", "C"), "sfp-tx-bias-current": ("sfp_current", "mA"),
                 "sfp-tx-power": ("sfp_txpower", "dBm"), "sfp-rx-power": ("sfp_rxpower", "dBm")}
_MONITOR = ",".join(("name", "rate", "full-duplex", "sfp-module-present", *_SFP_ID, *_SFP_READINGS))
ROLLBACK = "dragoman-rollback"   # the scheduler entry's name
OURS = "dragoman"                # the comment of a VLAN table entry the agent made
READ_BACK = 10                   # seconds kept at the end of ROUTEROS_ROLLBACK to read the change back
LAG = "dragoman-lag"             # the start of the name of a bond the agent made
ONLY_TAGGED = "admit-only-vlan-tagged"
ROLES = {"root-port": "root", "designated-port": "designated", "alternate-port": "alternate",
         "backup-port": "backup", "disabled-port": "disabled"}


class Refused(ValueError):
    """RouterOS answered a request with an error."""


class Rest:
    """The switch's REST API. Each request has a connection of its own, except inside `with rest:`, where they share one:
    on a small switch's CPU the TLS handshake costs more than most answers. An answer has webread.ANSWER_TIME to be complete."""

    def __init__(self, host, port, user, password, pins):
        self.connect = lambda: pins.https(host, port, TIMEOUT)
        self.headers = {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode(),
                        "Content-Type": "application/json"}
        self.shared, self.timeout = None, TIMEOUT

    def __enter__(self):
        self.shared = self.connect()   # opened by the first request
        return self

    def __exit__(self, *exc):
        self.shared.close()
        self.shared = None

    def __call__(self, method, path, body=None):
        """One request; the decoded answer. Raises Refused, or OSError for no answer."""
        conn, done = self.shared or self.connect(), False
        conn.timeout = self.timeout    # for a connection still to be opened; an open one has its own
        if conn.sock:
            conn.sock.settimeout(self.timeout)
        try:
            if not conn.sock:
                conn.connect()
            with webread.within([conn.sock]):   # the timeout counts from the last byte only
                conn.request(method, "/rest" + path, None if body is None else json.dumps(body).encode(), self.headers)
                answer = conn.getresponse()
                status, raw = answer.status, webread.read(answer)
            done = True
        except http.client.HTTPException as exc:
            raise ConnectionError(f"{method} {path}: {type(exc).__name__} {exc}".rstrip()) from None
        finally:
            if conn is not self.shared or not done:
                conn.close()           # a shared one connects again at the next request
        if status >= 300:
            try:
                why = json.loads(raw)
                why = why.get("detail") or why.get("message")
            except (ValueError, AttributeError):
                why = None
            raise Refused(f"{method} {path}: HTTP {status} {why or ''}".rstrip())
        return json.loads(raw) if raw.strip() else None


class ReadOnly:
    """A Rest that refuses, before anything is sent, every request but a read: GET, and the POSTs that are RouterOS's way
    to ask for a monitor command's answer."""

    def __init__(self, rest):
        self.rest = rest

    def __enter__(self):
        self.rest.__enter__()
        return self

    def __exit__(self, *exc):
        self.rest.__exit__(*exc)

    def __call__(self, method, path, body=None):
        if method != "GET" and not (method == "POST" and path.endswith("/monitor")):
            raise Refused(f"{method} {path}: not sent (ROUTEROS_READ_ONLY=1)")
        return self.rest(method, path, body)


# --- values --------------------------------------------------------------------------------------------------------

def yes(value):
    return value in ("true", "yes", True)


def names(value):
    return {n for n in (value or "").split(",") if n}


def vlan_ids(value):
    """The ids of a "10,20-22" list. ValueError for what is no VLAN id: an answer may name more than fit in the memory."""
    out = set()
    for part in names(value):
        lo, _, hi = part.partition("-")
        lo, hi = int(lo), int(hi or lo)
        if not 1 <= lo <= hi <= portcfg.VLAN_MAX:
            raise ValueError(f"vlan-ids {part[:24]!r}: not VLAN ids (1-{portcfg.VLAN_MAX})")
        out |= set(range(lo, hi + 1))
    return out


def seconds(value):
    """RouterOS's "1w2d3h4m5s" in seconds."""
    unit = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * unit[u] for n, u in re.findall(r"(\d+)([wdhms])(?![a-z])", value or ""))


def mbps(rate):
    """"1Gbps", "2.5Gbps", "100Mbps" in Mbit/s; 0 when the port reports none."""
    m = re.fullmatch(r"([0-9.]+)([MG])bps", rate or "")
    return int(float(m[1]) * (1000 if m[2] == "G" else 1)) if m else 0


def lag_numbers(bonds):
    """{bond name: UniFi's number for it}: the agent's own carry it in their name, one made by hand takes a free one."""
    out = {b["name"]: int(b["name"][len(LAG):]) for b in bonds if b["name"].startswith(LAG)}
    for name in sorted(b["name"] for b in bonds if b["name"] not in out):
        out[name] = next(n for n in range(1, len(bonds) + 1) if n not in out.values())
    return out


def quote(value):
    """A RouterOS script string: everything but letters, digits and a few safe signs as \\XX, so no value can end the
    string or start a command."""
    return '"' + "".join(chr(b) if re.fullmatch(rb"[A-Za-z0-9_.,:/ -]", bytes([b])) else f"\\{b:02X}"
                         for b in str(value).encode()) + '"'


# --- the switch's configuration ------------------------------------------------------------------------------------

class Raw:
    """What read_config() read, kept for the push and its rollback."""

    def __init__(self, bridge, ports, interfaces, vlans, routed, bonds=(), loops=None):
        self.bonds = {b["name"]: b for b in bonds if b["name"].startswith(LAG)}   # the agent's own
        self.loops = loops or {}   # {port: its /interface/ethernet entry}
        self.bridge, self.ports, self.interfaces = bridge, ports, interfaces
        self.vlans = [v for v in vlans if not yes(v.get("dynamic")) and v.get("bridge") == bridge["name"]]
        self.routed = routed       # VLAN ids with a VLAN interface on the bridge: the bridge itself must carry them

    def bond_of(self, name):
        """The agent's bond a port is in, or None."""
        return next((b for b, e in self.bonds.items() if name in names(e.get("slaves"))), None)

    def members(self, kind):
        """{VLAN id: interfaces} of the static VLAN table, `kind` "tagged" or "untagged". A disabled entry has none."""
        out = {}
        for v in self.vlans:
            if not yes(v.get("disabled")):
                for vid in vlan_ids(v["vlan-ids"]):
                    out.setdefault(vid, set()).update(names(v.get(kind)))
        return out


def config(raw, ports):
    """The switch's configuration as a portcfg.Config."""
    tagged, untagged = raw.members("tagged"), raw.members("untagged")
    filtering = yes(raw.bridge.get("vlan-filtering"))
    out = {}
    for idx, name in enumerate(ports, start=1):
        bond = raw.bond_of(name)
        carrier = bond or name       # what stands in the bridge for this port
        b, i = raw.ports.get(carrier), raw.interfaces.get(name)
        if b is None or i is None:
            continue
        pvid = int(b.get("pvid") or 1)
        native = None if b.get("frame-types") == ONLY_TAGGED else pvid
        also = sorted(v for v, m in untagged.items() if carrier in m and v != pvid)
        edge = b.get("edge", "auto")
        out[idx] = portcfg.Port(
            enabled=not yes(i.get("disabled")), name=portcfg.clean_name(i.get("comment")), native=native,
            tagged=frozenset(v for v, m in tagged.items() if carrier in m and v != native),
            edge={"yes": "enabled", "no": "disabled"}.get(edge, "auto" if edge == "auto" else f"set to {edge}"),
            guard=yes(b.get("bpdu-guard")), lag=int(bond[len(LAG):]) if bond else None,
            loop=raw.loops.get(name, {}).get("loop-protect") == "on",
            odd=f"also untagged in VLAN {also}" if also else "")
    other = () if filtering else (f"VLAN filtering is off on {raw.bridge['name']}, so every port carries every VLAN",)
    return portcfg.Config(out, None, raw.bridge.get("protocol-mode") != "none",
                          int(raw.bridge.get("priority", "0x8000"), 0), yes(raw.bridge.get("igmp-snooping")), other)


def groups(config_, ports):
    """{bond name: its member interfaces} of a Config."""
    out = {}
    for idx, p in config_.ports.items():
        if p.lag:
            out.setdefault(f"{LAG}{p.lag}", []).append(ports[idx - 1])
    return out


def bridge_port(p):
    """The bridge port settings of a portcfg.Port."""
    return {"pvid": str(p.native or 1), "frame-types": "admit-all" if p.native else ONLY_TAGGED,
            "ingress-filtering": "yes", "bpdu-guard": "yes" if p.guard else "no",
            "edge": {"enabled": "yes", "disabled": "no"}.get(p.edge, "auto")}


def regroup(new, old, raw):
    """([operations], [interfaces that need a bridge port added]) that turn the bonds `old` into `new`. A port must
    leave the bridge before a bond takes it, and a bond before another does."""
    ops, free = [], []
    joining = {m for g in new.values() for m in g} - {m for g in old.values() for m in g}
    for name in sorted(joining):
        ops.append(("DELETE", f"/interface/bridge/port/{raw.ports[name]['.id']}", None))
    for bond in sorted(set(old) - set(new)):
        ops += [("DELETE", f"/interface/bridge/port/{raw.ports[bond]['.id']}", None),
                ("DELETE", f"/interface/bonding/{raw.bonds[bond]['.id']}", None)]
    changed = [b for b in sorted(set(old) & set(new)) if set(old[b]) != set(new[b])]
    for bond in sorted(changed, key=lambda b: len(new[b]) - len(old[b])):   # the ones that give ports up first
        ops.append(("PATCH", f"/interface/bonding/{raw.bonds[bond]['.id']}", {"slaves": ",".join(new[bond])}))
    for bond in sorted(set(new) - set(old)):
        ops.append(("PUT", "/interface/bonding", {"name": bond, "mode": "802.3ad", "slaves": ",".join(new[bond]),
                                                  "comment": OURS}))
        free.append(bond)
    return ops, free + sorted({m for g in old.values() for m in g} - {m for g in new.values() for m in g})


def operations(want, live, raw, ports):
    """[(method, path, body)] that make the switch run `want`. VLAN table first, then the ports, then the bridge:
    a port is moved into a VLAN that is already there."""
    bridge, new, old = raw.bridge["name"], groups(want, ports), groups(live, ports)
    mapped = set(ports) | set(new) | set(old)
    inside = {m: b for b, g in new.items() for m in g}
    carrier = {i: inside.get(ports[i - 1], ports[i - 1]) for i in want.ports}   # what stands in the bridge for port i
    ops, added = regroup(new, old, raw)
    for name in added:
        p = next(want.ports[i] for i, c in carrier.items() if c == name)
        ops.append(("PUT", "/interface/bridge/port", {"bridge": bridge, "interface": name, **bridge_port(p)}))
    now = {k: raw.members(k) for k in ("tagged", "untagged")}
    target = {}
    for vid in set(now["tagged"]) | set(now["untagged"]) | {v for p in want.ports.values() for v in p.tagged} \
            | raw.routed:
        tag = now["tagged"].get(vid, set()) - mapped | {carrier[i] for i, p in want.ports.items() if vid in p.tagged}
        plain = now["untagged"].get(vid, set()) - mapped
        if vid in raw.routed and bridge not in plain:
            tag.add(bridge)
        target[vid] = (tag, plain)
    own = own_vlans(raw)
    for v in raw.vlans:
        if yes(v.get("disabled")):
            continue   # switched off by hand: it stays off; a VLAN of it that UniFi wants is refused in refusals()
        vids = vlan_ids(v["vlan-ids"])
        alike = {}   # {(tagged, untagged): the VLANs of this entry that get them}
        for x in sorted(vids):
            if any(target.get(x, ())):
                alike.setdefault(tuple(map(frozenset, target[x])), set()).add(x)
        if not alike:   # no VLAN of it has a port left
            ops.append(("DELETE", f"/interface/bridge/vlan/{v['.id']}", None))
            continue
        # RouterOS takes no second entry for a VLAN. Where the VLANs of one no longer get the same ports, the largest group
        # stays in it, one the switch itself may be reached in before any other; the rest leave it and are written below.
        to = max(alike, key=lambda k: (bool(alike[k] & own), len(alike[k]), -min(alike[k])))
        body = {} if alike[to] == vids else {"vlan-ids": portcfg.ranges(alike[to])}
        if to != (names(v.get("tagged")), names(v.get("untagged"))):
            body.update({"tagged": ",".join(sorted(to[0])), "untagged": ",".join(sorted(to[1]))})
        if body:
            ops.append(("PATCH", f"/interface/bridge/vlan/{v['.id']}", body))
        for x in alike[to]:
            target.pop(x)
    for vid, (tag, plain) in sorted(target.items()):
        if tag or plain:
            ops.append(("PUT", "/interface/bridge/vlan",
                        {"bridge": bridge, "vlan-ids": str(vid), "tagged": ",".join(sorted(tag)),
                         "untagged": ",".join(sorted(plain)), "comment": OURS}))
    done = set(added)
    for idx, w in want.ports.items():
        have, name = live.ports[idx], ports[idx - 1]
        if (w.native, w.edge, w.guard) != (have.native, have.edge, have.guard) and carrier[idx] not in done:
            done.add(carrier[idx])
            ops.append(("PATCH", f"/interface/bridge/port/{raw.ports[carrier[idx]]['.id']}", bridge_port(w)))
        if w.loop != have.loop:
            ops.append(("PATCH", f"/interface/ethernet/{raw.loops[name]['.id']}",
                        {"loop-protect": "on" if w.loop else "default"}))
        if (w.name, w.enabled) != (have.name, have.enabled):
            ops.append(("PATCH", f"/interface/{raw.interfaces[name]['.id']}",
                        {"comment": w.name or "", "disabled": "no" if w.enabled else "yes"}))
    body = _spanning_tree(want, live)
    if not yes(raw.bridge.get("vlan-filtering")):
        body["vlan-filtering"] = "yes"
    if None not in (want.igmp, live.igmp) and want.igmp != live.igmp:
        body["igmp-snooping"] = "yes" if want.igmp else "no"
    if body:
        ops.append(("PATCH", f"/interface/bridge/{raw.bridge['.id']}", body))
    return ops


def _spanning_tree(want, live):
    body = {}
    if want.stp and not live.stp:
        body["protocol-mode"] = "rstp"
    if want.stp and want.priority is not None and want.priority != live.priority:
        body["priority"] = f"0x{want.priority:04X}"
    return body


def places(table, carrier, port):
    """The VLANs `carrier`, with the bridge port settings `port`, is (tagged, untagged) in with the VLAN table of vlan_table().
    RouterOS adds a port to its pvid's VLAN by itself, unless the port takes only tagged frames."""
    tagged, plain = ({v for v, m in kind.items() if carrier in m} for kind in table)
    if port.get("frame-types") != ONLY_TAGGED:
        plain.add(int(port.get("pvid") or 1))
    return tagged, plain - tagged


def refusals(want, live, raw, ports, protect):
    """Why `want` must not be sent, in words; empty when it may be. The rollback does not help where the agent still
    reaches the switch while what is behind a port no longer does: such a port is named in ROUTEROS_PROTECT."""
    out = portcfg.protected(want, live, protect, "ROUTEROS_PROTECT")
    ops = [] if out else operations(want, live, raw, ports)
    if protect and not out:   # what the comparison with `want` cannot show
        now, then = vlan_table(raw), vlans_after(raw, ops)
        old, new = groups(live, ports), groups(want, ports)
        for i in sorted(protect):
            bond = raw.bond_of(ports[i - 1])
            carrier = bond or ports[i - 1]
            if places(now, carrier, raw.ports[carrier]) != places(then, carrier, raw.ports[carrier]):
                out.append(f"port {i} is in ROUTEROS_PROTECT and its place in the VLAN table would change: it is tagged in its pvid's VLAN, "
                           "or untagged there while it takes only tagged frames, which the controller cannot express")
            if bond and set(old[bond]) != set(new[bond]):
                out.append(f"port {i} is in ROUTEROS_PROTECT and the ports of its aggregation would change")
    off = {x for v in raw.vlans if yes(v.get("disabled")) for x in vlan_ids(v["vlan-ids"])}
    twice = off & {x for method, path, body in ops if (method, path) == ("PUT", "/interface/bridge/vlan")
                   for x in vlan_ids(body["vlan-ids"])}
    if twice:   # RouterOS takes no second entry for a VLAN beside a disabled one either ("vlan already added")
        out.append(f"VLAN {portcfg.ranges(twice)} is wanted on a port, and its entry in the VLAN table is disabled: RouterOS takes no "
                   "second entry for it. Enable or remove that entry on the switch, or take the VLAN off the ports in the controller")
    apart = missing(raw, ops)
    if apart:
        out.append(f"VLAN {portcfg.ranges(apart)} would be out of the VLAN table for a moment, and the switch itself may be reached in it: "
                   "its entry there names several VLANs, which would no longer all have the same ports. Give each of them an entry of its own")
    if protect and not yes(raw.bridge.get("vlan-filtering")):
        out.append(f"VLAN filtering would be turned on, which changes what ports {sorted(protect)} (ROUTEROS_PROTECT) carry: "
                   "turn it on yourself first")
    return out


def own_vlans(raw):
    """The VLANs the switch itself may be reached in: those with a VLAN interface on the bridge, and the bridge's own pvid."""
    return raw.routed | {int(raw.bridge.get("pvid") or 1)}


def missing(raw, ops):
    """The VLANs of own_vlans() that are, after one of `ops`, without an interface they have before and after them all.
    The agent would lose the switch there, and the rest of `ops` with it."""
    menu, own, out = "/interface/bridge/vlan/", own_vlans(raw), set()
    kept = [{v: m & b.get(v, set()) for v, m in a.items() if v in own}
            for a, b in zip(vlan_table(raw), vlans_after(raw, ops))]
    for n, (method, path, body) in enumerate(ops, start=1):
        if path.startswith(menu) and (method == "DELETE" or "vlan-ids" in body):
            for keep, then in zip(kept, vlans_after(raw, ops[:n])):
                out |= {v for v, m in keep.items() if m - then.get(v, set())}
    return out


def vlans_after(raw, ops):
    """The static VLAN table once every one of `ops` is done, as (tagged, untagged) of Raw.members(). The comparison with
    `want` covers the mapped ports only; this one covers every other port in the table too."""
    menu, table = "/interface/bridge/vlan", {v[".id"]: dict(v) for v in raw.vlans}
    for n, (method, path, body) in enumerate(ops):
        if path == menu:
            table[f"new {n}"] = body
        elif path.startswith(menu + "/"):
            key = path.rpartition("/")[2]
            table.pop(key) if method == "DELETE" else table[key].update(body)
    return vlan_table(Raw(raw.bridge, {}, {}, table.values(), ()))


def vlan_table(raw):
    """{VLAN id: its interfaces}, tagged and untagged; a VLAN without any is as good as none."""
    return [{v: m for v, m in raw.members(kind).items() if m} for kind in ("tagged", "untagged")]


def restore(raw, ports, new=()):
    """The RouterOS script that puts back everything operations() can change, whatever part of it was done. Each line
    stands alone, so one that fails does not stop the rest; the entry removes itself last. `new` names the bonds the
    change makes: with those, or with any there already, the bonds and bridge ports are built again."""
    bridge = quote(raw.bridge["name"])
    lines = [f"/interface/bridge/set [find where name={bridge}] "
             f"vlan-filtering={quote('yes' if yes(raw.bridge.get('vlan-filtering')) else 'no')} "
             f"protocol-mode={quote(raw.bridge.get('protocol-mode', 'rstp'))} "
             f"priority={quote(raw.bridge.get('priority', '0x8000'))} "
             f"igmp-snooping={'yes' if yes(raw.bridge.get('igmp-snooping')) else 'no'}"]
    lines.append(f"/interface/bridge/vlan/remove [find where bridge={bridge} and !dynamic]")
    bonds = sorted(set(new) | set(raw.bonds))
    for bond in bonds:
        lines += [f"/interface/bridge/port/remove [find where interface={quote(bond)}]",
                  f"/interface/bonding/remove [find where name={quote(bond)}]"]
    for bond, b in raw.bonds.items():
        # A bond takes no port that is in a bridge, and a dissolved one's ports went back there.
        lines += [f"/interface/bridge/port/remove [find where interface={quote(m)}]" for m in sorted(names(b.get("slaves")))]
        lines.append(f"/interface/bonding/add name={quote(bond)} mode={quote(b.get('mode', '802.3ad'))} "
                     f"slaves={quote(b.get('slaves', ''))} comment={quote(b.get('comment', ''))}")
    for name in ports:
        i = raw.interfaces[name]
        lines.append(f"/interface/set [find where name={quote(name)}] comment={quote(i.get('comment', ''))} "
                     f"disabled={'yes' if yes(i.get('disabled')) else 'no'}")
        if name in raw.loops:
            lines.append(f"/interface/ethernet/set [find where name={quote(name)}] "
                         f"loop-protect={quote(raw.loops[name].get('loop-protect', 'default'))}")
    for name in [p for p in ports if p in raw.ports] + list(raw.bonds):
        b = raw.ports[name]
        if bonds:
            lines.append(f"/interface/bridge/port/add bridge={bridge} interface={quote(name)}")   # fails when it is there
        lines.append(f"/interface/bridge/port/set [find where interface={quote(name)}] "
                     + " ".join(f"{k}={quote({'true': 'yes', 'false': 'no'}.get(b[k], b[k]))}" for k in
                                ("pvid", "frame-types", "ingress-filtering", "edge", "bpdu-guard") if k in b))
    for v in raw.vlans:
        lines.append(f"/interface/bridge/vlan/add bridge={bridge} vlan-ids={quote(v['vlan-ids'])} "
                     f"tagged={quote(v.get('tagged', ''))} untagged={quote(v.get('untagged', ''))} "
                     f"comment={quote(v.get('comment', ''))} disabled={'yes' if yes(v.get('disabled')) else 'no'}")
    return _rollback(lines)


def _rollback(lines):
    lines.append('/log/warning "dragoman: the agent did not confirm its change; the settings before it are back"')
    lines.append(f"/system/scheduler/remove [find where name={quote(ROLLBACK)}]")
    return "\n".join(f":do {{{line}}} on-error={{}}" for line in lines)


def _transparent_plan(want, live, raw, ports):
    """Only patch existing interfaces and spanning tree. The rollback must not rebuild the VLAN table or bridge either."""
    ops, undo = [], []

    def patch(menu, row, key, body):
        ops.append(("PATCH", f"{menu}/{row['.id']}", body))
        old = []
        for field in body:
            if field not in row and field not in ("comment", "priority"):
                raise ValueError(f"cannot roll back {menu}: no {field} in the switch's answer")
            # With protocol-mode=none RouterOS can omit priority. Use the same default as config().
            value = row.get(field, "0x8000" if field == "priority" else "")
            if field in ("disabled", "bpdu-guard"):
                value = "yes" if yes(value) else "no"
            old.append(f"{field}={quote(value)}")
        undo.append(f"{menu}/set [find where {key}={quote(row[key])}] " + " ".join(old))

    for idx, w in want.ports.items():
        have, name = live.ports[idx], ports[idx - 1]
        if (w.edge, w.guard) != (have.edge, have.guard):
            settings = bridge_port(w)
            fields = {}
            if w.edge != have.edge:
                fields["edge"] = settings["edge"]
            if w.guard != have.guard:
                fields["bpdu-guard"] = settings["bpdu-guard"]
            patch("/interface/bridge/port", raw.ports[name], "interface", fields)
        if w.loop != have.loop:
            patch("/interface/ethernet", raw.loops[name], "name", {"loop-protect": "on" if w.loop else "default"})
        body = {}
        if w.name != have.name:
            body["comment"] = w.name or ""
        if w.enabled != have.enabled:
            body["disabled"] = "no" if w.enabled else "yes"
        if body:
            patch("/interface", raw.interfaces[name], "name", body)
    if body := _spanning_tree(want, live):
        patch("/interface/bridge", raw.bridge, "name", body)
    return ops, _rollback(undo)


# --- the port table ------------------------------------------------------------------------------------------------

def _sfp(row, monitor):
    """The module can be present without a link. Older answers without presence keep the link-based indication."""
    if "sfp-module-present" in monitor:
        row["sfp_found"] = row["up"] or yes(monitor["sfp-module-present"])
    if not row["sfp_found"]:
        return
    for field, key in _SFP_ID.items():
        if value := (monitor.get(field) or "").strip():
            row[key] = value
    for field, (key, unit) in _SFP_READINGS.items():
        value = (monitor.get(field) or "").removesuffix(unit).strip()
        if re.fullmatch(r"[+-]?[0-9]{1,3}(?:\.[0-9]+)?", value):
            row[key] = round(float(value), 2)


def table(ports, interfaces, links, stp, hosts, bonds=(), members=()):
    """`bonds` is /interface/bonding/monitor of the bonds to show with their `name` and `slaves`, `members` the bridge
    ports (a port BPDU guard closed says so there)."""
    bond_of = {m: b["name"] for b in bonds for m in names(b.get("slaves"))}
    first = {b["name"]: min((n for n in ports if n in names(b.get("slaves"))), key=ports.index, default=None) for b in bonds}
    closed = {p.get("interface") for p in members if "bpdu" in p.get(".about", "").lower()}
    ifs, links = {i["name"]: i for i in interfaces}, {m.get("name"): m for m in links}
    trees, macs = {p.get("interface"): p for p in stp}, {}
    for h in hosts:
        if yes(h.get("local")) or yes(h.get("invalid")) or not yes(h.get("dynamic")):
            continue
        where = h.get("on-interface") or h.get("interface")
        macs.setdefault(first.get(where, where), []).append(
            {"mac": h["mac-address"].lower(), "vlan": int(h.get("vid") or 1), "static": False, "age": 0})
    rows = []
    for idx, name in enumerate(ports, start=1):
        i, m, t = ifs.get(name, {}), links.get(name, {}), trees.get(bond_of.get(name, name), {})
        sfp = "sfp" in i.get("default-name", name)
        up = yes(i.get("running")) and not yes(i.get("disabled"))
        # A virtual RouterOS reports no link rate.
        speed = mbps(m.get("rate")) or (10000 if sfp else 1000)
        counters = {k: int(i[r]) for k, r in (
            ("rx_bytes", "rx-byte"), ("tx_bytes", "tx-byte"), ("rx_packets", "rx-packet"), ("tx_packets", "tx-packet"),
            ("rx_dropped", "rx-drop"), ("tx_dropped", "tx-drop"), ("rx_errors", "rx-error"), ("tx_errors", "tx-error"),
            ("link_down_count", "link-downs")) if r in i}
        state = "forwarding" if yes(t.get("forwarding")) else "learning" if yes(t.get("learning")) else "discarding"
        rows.append(polled.row(
            idx, name, up, speed, sfp, yes(m.get("full-duplex")) or "rate" not in m, not yes(i.get("disabled")),
            macs.get(name, []), counters,
            **polled.stp_fields(ROLES.get(t.get("role")), state, int(t.get("actual-path-cost") or 0),
                                yes(t.get("edge-port")), up)))
        if sfp:
            _sfp(rows[-1], m)
        # UniFi's own reasons: 1 loop protection, 2 BPDU guard (docs/protocol.md); its Re-enable is port_recovery().
        reason = 1 if i.get("loop-protect-status") == "disabled" else 2 if bond_of.get(name, name) in closed else None
        if reason:
            rows[-1].update(error_disabled=True, error_disabled_reason=reason)
    number = {n: i for i, n in enumerate(ports, start=1)}
    lag_of = lag_numbers(bonds)
    lags = {lag_of[b["name"]]: b for b in bonds}
    return annotate(rows, {k: [number[m] for m in names(b.get("slaves")) if m in number] for k, b in lags.items()},
                    {k: {"bundled": {number[m] for m in names(b.get("active-ports")) if m in number},
                         "partner": b.get("lacp-partner-system-id")} for k, b in lags.items()})


def device_mac(mac, known):
    """The MAC a neighbour goes by, on RouterOS before 7.23. That gives the one its LLDP frames come from, which on UniFi
    switches is one above the device's own; the controller links devices by their own. `known` is the switch's learned
    MACs, upper case: the MAC one below counts only when the switch has seen it."""
    mac = mac.upper()
    below = f"{(int(mac.replace(':', ''), 16) - 1) % (1 << 48):012X}"
    below = ":".join(below[i:i + 2] for i in range(0, 12, 2))
    return below if below in known else mac


def own_chassis(ethernet):
    """The chassis ID RouterOS sends in its own LLDP frames, from /interface/ethernet: the lowest of its ports' factory MACs.
    A MAC set by hand, on a port or on the bridge, does not change it (docs/routeros.md, "Neighbours")."""
    return min((e["orig-mac-address"].lower() for e in ethernet if e.get("orig-mac-address")), default=None)


def neighbours(entries, ports, hosts=()):
    """The inform's lldp_table from /ip/neighbor/lldp, or from the LLDP neighbours in /ip/neighbor, which come without
    their chassis ID. `hosts` is the bridge's MAC table."""
    known = {h["mac-address"].upper() for h in hosts if h.get("mac-address") and not yes(h.get("local"))}
    out = []
    for n in entries:
        name = next((p for p in (n.get("interface") or "").split(",") if p in ports), None)
        if name is None or not n.get("mac-address"):
            continue
        idx, chassis = ports.index(name) + 1, n.get("lldp-chassis-id") or ""
        if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", chassis):   # or it may be a name
            chassis = device_mac(n["mac-address"], known)
        port = n.get("interface-name") or n.get("lldp-port-description") or n.get("lldp-port-id") or ""
        out.append({"chassis_id": chassis.upper(), "is_wired": True, "local_port_idx": idx,
                    "local_port_name": f"Port {idx}", "port_id": port, "port_descr": ""})
    return out


class RouterOSBackend(PolledBackend):
    label, docs = "routeros", "docs/routeros.md"
    # Each undone when it is set back to default in the controller (docs/routeros.md).
    features = frozenset({"device-ssh", "stp", "stp-bpdu-guard", "stp-auto-edge", "vlan-access", "vlan-tagging",
                          "lacp", "igmp-snooping", "loop-protection"})
    optional = frozenset({"igmp-snooping"})

    def __init__(self, state_dir, mac=None):
        self.read_only = os.environ.get("ROUTEROS_READ_ONLY", "0") == "1"
        self.transparent = not self.read_only and os.environ.get("ROUTEROS_TRANSPARENT") == "1"
        self.can_seed = not self.transparent   # a seeded port override would also set VLANs
        self.read_every = int(os.environ.get("ROUTEROS_READ_EVERY", "0"))
        super().__init__(state_dir, mac, os.environ["ROUTEROS_HOST"], portcfg.expand_ports(os.environ["ROUTEROS_PORTS"], bare=True),
                         int(os.environ.get("ROUTEROS_UPLINK", "0") or 0), os.environ.get("ROUTEROS_APPLY", "0") == "1" and not self.read_only,
                         os.environ.get("ROUTEROS_REPIN", "0") == "1", "ROUTEROS_REPIN")
        self.bridge = os.environ.get("ROUTEROS_BRIDGE", "bridge")
        self.rollback = int(os.environ.get("ROUTEROS_ROLLBACK", "60"))
        self.protect = portcfg.port_numbers(os.environ.get("ROUTEROS_PROTECT", ""))
        self.rest = Rest(self.host, int(os.environ.get("ROUTEROS_PORT", "443")), os.environ["ROUTEROS_USER"],
                         os.environ["ROUTEROS_PW"], self.pins)
        if self.read_only:
            self.rest, self.features = ReadOnly(self.rest), frozenset()
            # Offered no feature, the controller sends a config without VLANs, which is kept and applied at the next
            # start: with ROUTEROS_APPLY=1 by then, it has to match the switch first.
            self.first.forgotten()
        if self.transparent:
            self.features -= {"vlan-access", "vlan-tagging", "lacp", "igmp-snooping"}
        # On leaving transparent mode a saved config can lack VLANs, even when its port settings already matched.
        marker = os.path.join(state_dir, "routeros-transparent")
        if self.transparent != os.path.exists(marker):
            self.first.forgotten()
            if self.transparent:
                os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            else:
                os.remove(marker)
        self.limits["max_aggregate_sessions"] = len(self.ports) // 2
        self.allow_reboot = os.environ.get("ROUTEROS_ALLOW_REBOOT", "0") == "1" and not self.read_only
        # The budget in watts; 0: PoE left alone. The controller cannot show PoE without offering to change it.
        self.poe = 0 if self.read_only else int(os.environ.get("ROUTEROS_POE", "0") or 0)
        self._raw, self._poe, self._chassis_ids, self._missing = None, {}, True, []

    # --- read ---------------------------------------------------------------------------------------------------
    def read_state(self):
        with self.rest:
            return self._read_state(self._paced)

    def _paced(self, method, path, body=None):
        """A request of a reading. READ_EVERY is for a switch with a slow CPU: a pause before each leaves the CPU free for
        the switch's own work in between."""
        if self.read_every:
            time.sleep(PAUSE)
        return self.rest(method, path, body)

    def _read_state(self, rest):
        interfaces = rest("GET", "/interface?.proplist=" + INTERFACE)
        ids = {i["name"]: i[".id"] for i in interfaces}
        missing = [n for n in self.ports if n not in ids]
        if missing and missing != self._missing:   # once, not at every reading
            log.warning("ROUTEROS_PORTS: %s has no interface %s; shown as a port without a link", self.host,
                        ", ".join(missing))
        self._missing = missing
        # Ask about unlinked cages too, but not unlinked copper ports.
        monitor = {i["name"] for i in interfaces if i.get("type") == "ether" and
                   (yes(i.get("running")) or "sfp" in i.get("default-name", i["name"]))}
        ether = ",".join(ids[n] for n in self.ports if n in monitor)
        links = rest("POST", "/interface/ethernet/monitor",
                     {".id": ether, "once": "", ".proplist": _MONITOR}) if ether else []
        ethernet = rest("GET", "/interface/ethernet?.proplist=name,loop-protect-status,orig-mac-address")
        loops = {e["name"]: e.get("loop-protect-status") for e in ethernet}
        self.chassis = own_chassis(ethernet) or self.chassis
        for i in interfaces:
            i["loop-protect-status"] = loops.get(i["name"])
        # A bond made by hand is only shown when nothing is written: the write side knows the agent's own alone.
        bonds = [b for b in rest("GET", "/interface/bonding") if b["name"].startswith(LAG) or
                 self.read_only and b.get("mode") == "802.3ad" and names(b.get("slaves")) & set(self.ports)]
        for b in bonds:
            b.update((rest("POST", "/interface/bonding/monitor", {".id": b[".id"], "once": ""}) or [{}])[0])
        in_bridge = rest("GET", "/interface/bridge/port")   # in full: `.about` tells of a port BPDU guard closed
        carriers = set(self.ports) | {b["name"] for b in bonds}
        members = [p[".id"] for p in in_bridge if p.get("interface") in carriers]
        self._poe = self._read_poe(ids) if self.poe else {}
        stp = rest("POST", "/interface/bridge/port/monitor", {".id": ",".join(members), "once": ""}) if members else []
        hosts = rest("GET", "/interface/bridge/host?.proplist=" + HOST)
        rows = table(self.ports, interfaces, links, stp, hosts, bonds, in_bridge)
        r = rest("GET", "/system/resource")
        self._hardware = r.get("board-name"), "RouterOS " + (r.get("version") or "?")
        system = {"uptime": seconds(r.get("uptime")), "cpu": r.get("cpu-load"), "mem_total": int(r["total-memory"]),
                  "mem_used": int(r["total-memory"]) - int(r["free-memory"])}
        return rows, system, neighbours(self._lldp_entries(rest), self.ports, hosts), \
            {**self._temperature(rest), **self._root(rest)}

    def _lldp_entries(self, rest):
        if self._chassis_ids:
            try:
                return rest("GET", "/ip/neighbor/lldp?.proplist=" + LLDP)
            except Refused as exc:
                if "no such command" in str(exc):
                    self._chassis_ids = False   # not asked again
                    log.info("RouterOS before 7.23 on %s: no LLDP chassis IDs; neighbours go by their frames' MAC",
                             self.host)
        # MNDP and CDP neighbours are not LLDP.
        return [n for n in rest("GET", "/ip/neighbor") if "lldp" in (n.get("discovered-by") or "")]

    def _root(self, rest):
        """The spanning tree's root and the bridge's own priority. The agent's MAC stays the root while the bridge is it:
        the bridge's MAC may be another of the switch's. Without spanning tree there is nothing to say."""
        try:
            m = (rest("POST", "/interface/bridge/monitor", {".id": self.bridge, "once": ""}) or [{}])[0]
        except Refused:
            return {}
        out, (own, root) = {}, [re.fullmatch(r"0x([0-9A-Fa-f]+)\.([0-9A-Fa-f:]{17})", m.get(k) or "")
                                for k in ("bridge-id", "root-bridge-id")]
        if own:
            out["stp_priority"] = int(own[1], 16)
        if root and not yes(m.get("root-bridge")):
            out["root_switch"] = root[2].lower()
        return out

    def _temperature(self, rest):
        try:
            health = rest("GET", "/system/health")
        except Refused:
            return {}
        for h in health if isinstance(health, list) else []:   # a virtual RouterOS answers an object with no sensor
            if h.get("name") in ("temperature", "board-temperature1", "cpu-temperature", "switch-temperature"):
                try:
                    return {"has_temperature": True, "general_temperature": int(float(h["value"]))}
                except (KeyError, ValueError):
                    pass
        return {}

    def read_config(self):
        bridge = next((b for b in self.rest("GET", "/interface/bridge") if b["name"] == self.bridge), None)
        if bridge is None:
            raise ValueError(f"no bridge named {self.bridge!r} (ROUTEROS_BRIDGE)")
        interfaces = {i["name"]: i for i in self.rest("GET", "/interface")}
        members = {p["interface"]: p for p in self.rest("GET", "/interface/bridge/port")
                   if p.get("bridge") == self.bridge and not yes(p.get("dynamic"))}
        routed = {int(v["vlan-id"]) for v in self.rest("GET", "/interface/vlan") if v.get("interface") == self.bridge}
        bonds = self.rest("GET", "/interface/bonding")
        ours = {m for b in bonds if b["name"].startswith(LAG) for m in names(b.get("slaves"))}
        missing = [n for n in self.ports if n not in members and n not in ours]
        if missing:
            # Never added by the agent: a port outside the bridge may be a router's way to the internet.
            raise ValueError(f"{', '.join(missing)} not a port of bridge {self.bridge!r}: add it on the switch, or "
                             "leave it out of ROUTEROS_PORTS")
        self._raw = Raw(bridge, members, interfaces, self.rest("GET", "/interface/bridge/vlan"), routed, bonds,
                        {e["name"]: e for e in self.rest("GET", "/interface/ethernet") if e["name"] in self.ports})
        live = config(self._raw, self.ports)
        if self.transparent:
            if bridge.get("vlan-filtering") not in ("false", "no", False):
                raise ValueError("ROUTEROS_TRANSPARENT requires VLAN filtering off on the bridge")
            if ours.intersection(self.ports):
                raise ValueError("ROUTEROS_TRANSPARENT needs individual bridge ports, not bond members")
            # The only switch-level difference config() adds is that filtering is off. Keep the dormant VLAN settings.
            self._transparent_ports = live.ports
            return live._replace(other=())
        return live

    def fit(self, want, notes):
        off = [i for i, p in want.ports.items() if not p.stp]
        if off:
            notes.append(f"ports {off}: RouterOS has no spanning tree switch per port; it stays on")
        if not want.stp:
            notes.append("spanning tree is off in UniFi; left as it is on the switch")
        for i, p in want.ports.items():
            if p.loop and self._raw is not None and self.ports[i - 1] not in self._raw.loops:
                notes.append(f"port {i}: no loop protection on this kind of interface")
                want.ports[i] = p._replace(loop=False)
        if self.transparent:
            if want.vlans:
                notes.append("ROUTEROS_TRANSPARENT: VLAN settings are left to the switch")
            for i, p in want.ports.items():
                if i in self._transparent_ports:
                    have = self._transparent_ports[i]
                    want.ports[i] = p._replace(native=have.native, tagged=have.tagged, odd=have.odd)
            want = want._replace(vlans=frozenset())
        return want._replace(ports={i: p._replace(stp=True) for i, p in want.ports.items()})

    # --- write --------------------------------------------------------------------------------------------------
    def _reconcile(self, drift=False):
        # Read-only: the config counts as taken, or the controller would show the switch as Provisioning for good.
        return True if self.read_only else super()._reconcile(drift)

    def _armed(self):
        return [s for s in self.rest("GET", "/system/scheduler") if s.get("name") == ROLLBACK]

    def unsettled(self):
        return bool(self._armed())

    def refused(self, want, live):
        if self.transparent:
            return portcfg.protected(want, live, self.protect, "ROUTEROS_PROTECT")
        return refusals(want, live, self._raw, self.ports, self.protect)

    def push(self, want, live):
        raw, no = self._raw, self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        if self.transparent:
            try:
                ops, script = _transparent_plan(want, live, raw, self.ports)
            except ValueError as exc:
                log.info("translator: NOT SENT to %s: %s", self.host, exc)
                return False
        else:
            ops = operations(want, live, raw, self.ports)
            script = restore(raw, self.ports, groups(want, self.ports))
        try:
            if self._armed():
                log.info("translator: an earlier change on %s is still waiting to be undone; later", self.host)
                return None
            end = time.monotonic() + self.rollback   # from before the entry is made: never later than the switch's own
            self.rest("PUT", "/system/scheduler", {"name": ROLLBACK, "interval": f"{self.rollback}s",
                                                   "policy": "read,write,test", "on-event": script})
        except polled.ERRORS as exc:
            log.info("translator: cannot arm the rollback on %s (%s); nothing changed", self.host, exc)
            return None
        log.info("translator: %d changes for %s, undone by the switch in %d s unless confirmed", len(ops), self.host,
                 self.rollback)
        slowest = 0
        for n, (method, path, body) in enumerate(ops):
            began = time.monotonic()
            left = end - READ_BACK - began
            if left <= slowest:   # nothing may still be written when the switch puts its old settings back
                log.info("translator: %s is too slow: %d of %d changes in %d s; putting the old settings back. Raise "
                         "ROUTEROS_ROLLBACK (%s)", self.host, n, len(ops), began - end + self.rollback, self.docs)
                return self._undo(script, end)
            log.info("  %s %s %s", method, path, json.dumps(body) if body else "")
            try:
                self.rest.timeout = min(TIMEOUT, left)
                self.rest(method, path, body)
            except Refused as exc:
                log.info("translator: %s refused a change (%s); putting the old settings back", self.host, exc)
                return self._undo(script, end)
            except OSError as exc:   # perhaps this change cut the agent off: the checks below, or the switch, decide
                log.info("translator: no answer from %s (%s)", self.host, exc)
                break
            finally:
                self.rest.timeout, slowest = TIMEOUT, max(slowest, time.monotonic() - began)
        left, vlans = ["never read back"], vlans_after(raw, ops)
        while time.monotonic() < end - 5:
            try:
                left = self._left(want, vlans)
                if not left:
                    for s in self._armed():
                        self.rest("DELETE", f"/system/scheduler/{s['.id']}")
                        return True
                    break
            except polled.ERRORS as exc:
                log.info("translator: %s not readable yet (%s)", self.host, exc)
            time.sleep(2)
        if left:
            log.info("translator: NOT CONFIRMED on %s (%s); the switch puts its old settings back", self.host, "; ".join(left))
        return self._undone(end, (want, vlans))

    def _left(self, want, vlans):
        """What the switch's config, read now, lacks of `want` and of the VLAN table `vlans`, in words."""
        left = [t for _, t, _ in portcfg.diff(want, self.read_config())]
        if vlan_table(self._raw) != vlans:
            left.append("the VLAN table is not what was written")
        return left

    def _undo(self, script, end):
        try:
            self.rest("POST", "/execute", {"script": script, "as-string": ""})
        except polled.ERRORS as exc:
            log.info("translator: %s did not take the undo (%s); its scheduler does it", self.host, exc)
        return self._undone(end)

    def _undone(self, end, written=None):
        """Wait for the rollback entry to be gone, which is the script's last act; False. With `written`, (want, vlans) of
        the change, the switch is read once more then: an entry that went because the agent removed it, with the answer
        lost, leaves the switch running the change, and that is True."""
        while time.monotonic() < end + 30:
            try:
                if not self._armed():
                    if written and not self._left(*written):
                        log.info("translator: %s runs the change: the answer to its confirmation was lost", self.host)
                        return True
                    log.info("translator: %s runs its settings from before the change again", self.host)
                    return False
            except polled.ERRORS:
                pass
            time.sleep(2)
        log.info("WARNING: the rollback on %s is not confirmed: check /system/scheduler and /log there", self.host)
        return False

    # --- commands -----------------------------------------------------------------------------------------------
    def _port_id(self, command, port):
        """The interface name of a command's port, or None with a line in the log."""
        if self.apply_enabled and 1 <= port <= len(self.ports):
            return self.ports[port - 1]
        log.info("%s port %d: not done (dry run, or no such port)", command, port)
        return None

    def port_recovery(self, port):
        """The controller's Re-enable: a port BPDU guard closed stays down until it is disabled and enabled on the
        bridge, one loop protection closed until the interface is."""
        name = self._port_id("port-recovery", port)
        if name is None:
            return
        if self.first.held:
            log.info("port-recovery port %d: not done (the first config is held)", port)
            return
        bond, members = next(((b["name"], names(b.get("slaves"))) for b in self.rest("GET", "/interface/bonding")
                              if b["name"].startswith(LAG) and name in names(b.get("slaves"))), (None, {name}))
        if any(self.ports[i - 1] in members for i in self.protect):   # a bond is disabled and enabled as a whole
            log.info("port-recovery port %d: not done (it, or a port of its aggregation, is in ROUTEROS_PROTECT)", port)
            return
        paths = [f"/interface/bridge/port/{p['.id']}" for p in self.rest("GET", "/interface/bridge/port")
                 if p.get("interface") == (bond or name)]
        paths += [f"/interface/{e['.id']}" for e in self.rest("GET", "/interface/ethernet")
                  if e["name"] == name and e.get("loop-protect-status") == "disabled"]
        for path in paths:
            for value in ("yes", "no"):
                self.rest("PATCH", path, {"disabled": value})
        log.info("port-recovery port %d: enabled again", port)

    def clear_counters(self, port):
        if port is None:
            targets = self.ports
        else:
            name = self._port_id("clear-counters", port)
            targets = [name] if name else []
        if targets and self.apply_enabled:
            ids = [i[".id"] for i in self.rest("GET", "/interface") if i["name"] in targets]
            self.rest("POST", "/interface/reset-counters", {".id": ",".join(ids)})
            log.info("clear-counters: %s", ", ".join(targets))

    def reboot(self, reply):
        if not self.allow_reboot:
            log.info("restart requested: not done (ROUTEROS_ALLOW_REBOOT=0)")
            return False
        self.rest("POST", "/system/reboot", {})
        log.info("restart requested: %s is restarting", self.host)
        return True

    # --- PoE (ROUTEROS_POE) --------------------------------------------------------------------------------------
    def _read_poe(self, ids):
        """{UniFi port: its /interface/ethernet/poe/monitor answer} of the ports that supply power. A port forced on
        (passive PoE for one device) has no equivalent in UniFi and is left alone."""
        wanted = [ids[e["name"]] for e in self.rest("GET", "/interface/ethernet/poe") if e.get("name") in self.ports
                  and e.get("poe-out") in ("auto-on", "off")]
        if not wanted:
            return {}
        answer = self.rest("POST", "/interface/ethernet/poe/monitor", {".id": ",".join(wanted), "once": ""})
        return {self.ports.index(m["name"]) + 1: m for m in answer}

    def poe_ports(self):
        return dict.fromkeys(self._poe, POE_8023AF | POE_8023AT)

    def poe_budget(self):
        return self.poe if self._poe else 0

    def poe_status(self):
        out = {}
        for idx, m in self._poe.items():
            on = m.get("poe-out-status") == "powered-on"
            unit = lambda key: re.sub(r"[^0-9.].*", "", m.get(key, "")) if on else ""   # "24.2V", "3.1W", "120mA"
            out[idx] = {"poe_mode": "off" if m.get("poe-out") == "off" else "auto", "poe_enable": on, "poe_good": on,
                        "poe_class": "Unknown", "poe_power": unit("poe-out-power") or "0.00",
                        "poe_voltage": unit("poe-out-voltage") or "0.00", "poe_current": unit("poe-out-current") or "0.00"}
        return out

    def _poe_entry(self, port):
        return next(e[".id"] for e in self.rest("GET", "/interface/ethernet/poe") if e["name"] == self.ports[port - 1])

    def set_poe_mode(self, port, mode):
        if port in self.protect:
            log.info("PoE port %d: left as it is (in ROUTEROS_PROTECT)", port)
            return True
        if mode == "off" and port == self.uplink:
            log.info("PoE port %d: stays on, as it is the uplink (ROUTEROS_UPLINK)", port)
            return True
        self.rest("PATCH", f"/interface/ethernet/poe/{self._poe_entry(port)}",
                  {"poe-out": "off" if mode == "off" else "auto-on"})
        self._poe[port]["poe-out"] = "off" if mode == "off" else "auto-on"
        log.info("PoE port %d: %s", port, mode)
        return True

    def power_cycle(self, port):
        if port not in self._poe or port == self.uplink or port in self.protect or not self.apply_enabled:
            log.info("power-cycle port %d: not done (dry run, no PoE there, the uplink, or in ROUTEROS_PROTECT)", port)
            return
        if self.first.held:
            log.info("power-cycle port %d: not done (the first config is held)", port)
            return
        self.rest("POST", "/interface/ethernet/poe/power-cycle", {".id": self._poe_entry(port), "duration": "5s"})
        log.info("power-cycle port %d: power off for 5 s", port)

    def apply(self, system_cfg):
        result = super().apply(system_cfg)
        if result is True and self.poe and self.apply_enabled and not self.first.held:
            kv = dict(line.split("=", 1) for line in system_cfg.split("\n") if "=" in line)
            try:
                return self.apply_poe(kv)
            except polled.ERRORS as exc:
                log.info("PoE: %s did not take the change (%s)", self.host, exc)
                return False
        return result

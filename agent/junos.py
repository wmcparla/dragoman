"""Juniper backend: an EX or QFX switch with the ELS command line behind the UniFi controller, over NETCONF
(docs/junos.md).

  read     operational RPCs in one SSH session: interfaces, MAC table, LLDP, spanning tree, uptime, routing engine
  write    each port's description, disable, access or trunk mode, native VLAN and VLAN members, its RSTP state and
           edge setting, BPDU guard, the VLANs that are missing, and the RSTP bridge priority
  safety   Junos's own transaction: the changes are loaded into a locked candidate and committed with `commit
           confirmed`. Unless the agent reads its config back over a new connection and confirms, Junos goes back to
           the old configuration by itself (JUNOS_ROLLBACK minutes)

Everything else in the configuration stays as it is. The SSH host key is pinned on first use (pin.py).
"""

import asyncio
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

import asyncssh

import frontports
import backend
import polled
import portcfg
import webread
from cisco_lagmirror import annotate
from polled import PolledBackend

log = logging.getLogger("dragoman.junos")

END = "]]>]]>"                    # NETCONF 1.0 message separator
SSH_TIMEOUT, RPC_TIMEOUT, COMMIT_TIMEOUT = 20, 60, 180
# Seconds for the login and all RPCs of one read. RPC_TIMEOUT counts for one answer, and a read is 12 RPCs and one more for each
# port with a neighbour, so a switch that answers each just in time could hold the agent for an hour. 48 such ports may take 4 s
# for each answer. And it is less than HEARTBEAT_MAX_AGE (300), after which the agent counts as stuck.
READ_TIME = 240
MARGIN = 15                       # seconds before Junos undoes a commit in which it is no longer confirmed
UNDO_TIME = 120                   # seconds Junos may take to undo it (a vQFX took one minute longer than asked)
AF_MOST = 15.4      # watts an 802.3af port gives at most
READ_EVERY = 30                   # seconds: a small EX answers these reads slowly
PORT_ID_EVERY = 600               # seconds before a neighbour's port ID is asked for again
# Switches whose Junos has the older, non-ELS command line (port-mode, ethernet-switching-options).
OLD = re.compile(r"ex(2200|3200|3300|4200|4500|4550|6210|82\d\d)", re.I)
# A trunk needs a VLAN. A port UniFi blocks from every network is a trunk of this one alone, which nothing else uses.
BLOCKED = "unifi-blocked"
ROLES = {"ROOT": "root", "DESG": "designated", "ALT": "alternate", "BKUP": "backup", "MSTR": "master"}
STATES = {"FWD": "forwarding", "LRN": "learning", "BLK": "discarding", "DIS": "disabled"}
CONFIG = ("<get-configuration database='committed' inherit='inherit'><configuration><interfaces/><vlans/>"
          "<protocols/></configuration></get-configuration>")
STATE = {
    "interfaces": "<get-interface-information><extensive/></get-interface-information>",
    "macs": "<get-ethernet-switching-table-information/>",
    "lldp": "<get-lldp-neighbors-information/>",
    "local": "<get-lldp-local-info/>",
    "stp": "<get-stp-interface-information/>",
    "bridge": "<get-stp-bridge-information/>",
    "uptime": "<get-system-uptime-information/>",
    "engine": "<get-route-engine-information/>",
    "lacp": "<get-lacp-interface-information/>",
}
POE = {"poe": "<get-poe-interface-information/>", "poe-controller": "<get-poe-controller-information/>"}   # JUNOS_POE


class RpcError(ValueError):
    """Junos answered an RPC with an error."""


# --- XML ------------------------------------------------------------------------------------------------------------

def parse(reply):
    """An RPC reply as an element tree without namespaces. Raises RpcError when it carries an error (a warning is
    not one)."""
    if "<!DOCTYPE" in reply:   # never in a Junos reply; entities would be expanded here
        raise RpcError("reply with a document type refused")
    root = ET.fromstring(reply.strip())
    for e in root.iter():
        e.tag = e.tag.rpartition("}")[2]
        e.attrib = {k.rpartition("}")[2]: v for k, v in e.attrib.items()}
    errors = [e for e in root.iter() if e.tag in ("rpc-error", "error")
              and (e.findtext("error-severity") or "error").strip() == "error"]
    if errors:
        raise RpcError("; ".join(" ".join(filter(None, (
            (e.findtext("error-path") or "").strip(), (e.findtext("error-message") or e.findtext("message") or
                                                       "error").strip()))) for e in errors)[:500])
    return root


def text(e, path, default=""):
    return (e.findtext(path) or default).strip()


def number(e, path):
    raw = text(e, path)
    return int(raw) if raw.isdigit() else None


# --- the switch's configuration ------------------------------------------------------------------------------------

def vlan_table(cfg):
    """{VLAN name: id} of the configured VLANs; every switch has "default", VLAN 1 unless it says otherwise."""
    out = {"default": 1}
    for v in cfg.iterfind("vlans/vlan"):
        if number(v, "vlan-id"):
            out[text(v, "name")] = number(v, "vlan-id")
    return out


def members(es, names):
    """The VLAN ids of an ethernet-switching family's member list, or ALL. ValueError for a number that is no VLAN id:
    an answer may name more than fit in the memory."""
    out = set()
    for m in es.iterfind("vlan/members"):
        raw = (m.text or m.findtext("name") or "").strip()
        if raw == "all":
            return portcfg.ALL
        if raw == BLOCKED:
            continue
        if raw in names:
            out.add(names[raw])
        elif re.fullmatch(r"\d+(-\d+)?", raw):
            lo, _, hi = raw.partition("-")
            lo, hi = int(lo), int(hi or lo)
            if not 1 <= lo <= hi <= portcfg.VLAN_MAX:
                raise ValueError(f"vlan members {raw[:24]!r}: not VLAN ids (1-{portcfg.VLAN_MAX})")
            out |= set(range(lo, hi + 1))
    return out


def rstp_ports(cfg):
    """{interface: its element} under protocols rstp, unit suffix dropped."""
    return {re.sub(r"\.0$", "", text(i, "name")): i for i in cfg.iterfind("protocols/rstp/interface")}


def guarded(cfg):
    """The interfaces BPDU guard closes. One that only drops BPDUs is not guarded in UniFi's sense."""
    return {re.sub(r"\.0$", "", text(i, "name")) for i in cfg.iterfind("protocols/layer2-control/bpdu-block/interface")
            if i.find("drop") is None and i.find("disable") is None}


def other_stp(cfg):
    return next((p for p in ("mstp", "vstp") if cfg.find(f"protocols/{p}") is not None), None)


def bundle(i):
    """The aggregated interface a configured interface is a member of, or ""."""
    return next((text(o, "ieee-802.3ad/bundle") for o in i if o.find("ieee-802.3ad/bundle") is not None), "")

def config(root, ports, read_only=False):
    """The switch's configuration as a portcfg.Config. A member of a link aggregation has the VLANs of its aggregated
    interface; unless the agent only reads, it is marked as one the agent does not manage."""
    cfg = root.find(".//configuration")
    if cfg is None:
        raise ValueError("no configuration in the answer (does the login's class allow `view-configuration`?)")
    names, found = vlan_table(cfg), {text(i, "name"): i for i in cfg.iterfind("interfaces/interface")}
    rstp, other, guard = rstp_ports(cfg), other_stp(cfg), guarded(cfg)
    out = {}
    for idx, name in enumerate(ports, start=1):
        i = found.get(name)
        lag = bundle(i) if i is not None else ""
        top = found.get(lag) if lag else i      # what stands in the VLANs and in spanning tree for this port
        unit = next((u for u in top.iterfind("unit") if text(u, "name") == "0"), None) if top is not None else None
        es = unit.find("family/ethernet-switching") if unit is not None else None
        native, tagged, odd = None, frozenset(), ""
        if es is None:
            odd = "not a switch port (no family ethernet-switching)"
        else:
            vids = members(es, names)
            if text(es, "interface-mode") == "trunk":
                own = number(top, "native-vlan-id")
                native = own if own and (vids == portcfg.ALL or own in vids) else None
                tagged = vids if vids == portcfg.ALL else frozenset(vids - {native})
            elif vids == portcfg.ALL or len(vids) > 1:
                odd = "an access port with several VLANs"
            else:
                native = min(vids) if vids else 1
        if lag and not read_only:
            odd = f"in the link aggregation {lag}, which the agent does not manage"
        s = rstp.get(lag or name, rstp.get("all"))
        out[idx] = portcfg.Port(
            enabled=i is None or i.find("disable") is None, name=portcfg.clean_name(text(i, "description")) if i is not None else None,
            native=native, tagged=tagged, guard=(lag or name) in guard, odd=odd,
            # Under MSTP or VSTP spanning tree is not the agent's: both sides then say UniFi's default (fit()).
            edge="auto" if other else "enabled" if s is not None and s.find("edge") is not None else "disabled",
            stp=other is not None or (s is not None and s.find("disable") is None))
    prio = re.fullmatch(r"(\d+)(k?)", text(cfg, "protocols/rstp/bridge-priority", "32k"))
    priority = int(prio[1]) * (1024 if prio[2] and int(prio[1]) < 64 else 1) if prio else None
    return portcfg.Config(out, frozenset(v for n, v in names.items() if n != BLOCKED), True, None if other else priority)


def commands(want, live, root, ports):
    """The `set` and `delete` lines that make the switch run `want`. Raises ValueError for a port that routes: its
    address would be lost."""
    cfg = root.find(".//configuration")
    names = vlan_table(cfg)
    have = set(names.values())
    found = {text(i, "name"): i for i in cfg.iterfind("interfaces/interface")}
    rstp, managed = rstp_ports(cfg), other_stp(cfg) is None
    out = [f"set vlans unifi-{v} vlan-id {v}" for v in sorted(want.vlans - have)]
    if BLOCKED not in names and any(p.native is None and not p.tagged for p in want.ports.values()):
        out.append(f"set vlans {BLOCKED} vlan-id {max(set(range(1, 4095)) - have - want.vlans)}")
    for idx, w in want.ports.items():
        old, name = live.ports[idx], ports[idx - 1]
        top, sw = f"interfaces {name}", f"interfaces {name} unit 0 family ethernet-switching"
        if w.enabled != old.enabled:
            out.append(f"{'delete' if w.enabled else 'set'} {top} disable")
        if w.name != old.name:
            out.append(f'set {top} description "{w.name}"' if w.name else f"delete {top} description")
        if (w.native, w.tagged, w.odd) != (old.native, old.tagged, old.odd):
            i = found.get(name)
            if i is not None and bundle(i):
                raise ValueError(f"port {idx} ({name}) is in the link aggregation {bundle(i)}; leave it out of JUNOS_PORTS, "
                                 "or show the switch with JUNOS_READ_ONLY=1")
            for u in i.iterfind("unit") if i is not None else ():
                inet = u.find("family/inet")
                if u.find("family/inet6") is not None or (inet is not None and any(e.tag != "dhcp" for e in inet)):
                    raise ValueError(f"port {idx} ({name}) is a routed port; make it a switch port on the switch, or "
                                     "leave it out of JUNOS_PORTS")
                if inet is not None:   # the factory default: a DHCP client on every port
                    out.append(f"delete {top} unit {text(u, 'name')} family inet")
            if i is not None and i.find("unit/family/ethernet-switching/vlan") is not None:
                out.append(f"delete {sw} vlan")
            if i is not None and i.find("native-vlan-id") is not None:
                out.append(f"delete {top} native-vlan-id")
            trunk = bool(w.tagged) or w.native is None
            out.append(f"set {sw} interface-mode {'trunk' if trunk else 'access'}")
            if trunk and w.native:
                out.append(f"set {top} native-vlan-id {w.native}")
            out += [f"set {sw} vlan members {v}" for v in sorted(w.tagged | ({w.native} if w.native else set()))
                    or [BLOCKED]]
        if managed and (w.stp, w.edge) != (old.stp, old.edge):
            s, line = rstp.get(name), f"protocols rstp interface {name}"
            if s is None:
                out.append(f"set {line}")
            if w.stp != (s is None or s.find("disable") is None):
                out.append(f"{'delete' if w.stp else 'set'} {line} disable")
            if (w.edge == "enabled") != (s is not None and s.find("edge") is not None):
                out.append(f"{'set' if w.edge == 'enabled' else 'delete'} {line} edge")
        if w.guard != old.guard:
            line = f"protocols layer2-control bpdu-block interface {name}"
            out += [f"delete {line}", f"set {line}"] if w.guard and any(
                re.sub(r"\.0$", "", text(i, "name")) == name
                for i in cfg.iterfind("protocols/layer2-control/bpdu-block/interface")) else [
                f"{'set' if w.guard else 'delete'} {line}"]
    if want.stp and managed and want.priority is not None and want.priority != live.priority:
        out.append(f"set protocols rstp bridge-priority {want.priority // 1024}k" if want.priority else
                   "set protocols rstp bridge-priority 0")
    return out


# --- the port table ------------------------------------------------------------------------------------------------

def mbps(raw):
    m = re.fullmatch(r"([0-9.]+)\s*([mg])bps", (raw or "").strip().lower())
    return int(float(m[1]) * (1000 if m[2] == "g" else 1)) if m else 0


def either(e, *paths):
    """The first of several fields that is there: their names differ with the platform and the Junos release."""
    return next((v for v in (text(e, p) for p in paths) if v), "")


def bare(e, path):
    """An interface name without its unit."""
    return re.sub(r"\.\d+$", "", text(e, path))


def by_port(interfaces, macs, stp, vlans):
    """({port: its interface}, {port: spanning-tree entry}, {port: [(MAC, VLAN id)]}). Entries are found by the fields
    they carry, because their wrapping differs with the Junos release and the level of detail."""
    learned = {}
    for e in macs.iter():
        if e.find("l2ng-l2-mac-address") is not None:
            vid = number(e, "l2ng-l2-vlan-id") or vlans.get(text(e, "l2ng-l2-mac-vlan-name"), 1)
            learned.setdefault(bare(e, "l2ng-l2-mac-logical-interface"), []).append(
                (text(e, "l2ng-l2-mac-address").lower(), vid))
    return ({text(i, "name"): i for i in interfaces.iter("physical-interface")},
            {bare(e, "interface-name"): e for e in stp.iter() if either(e, "port-state", "interface-state")}, learned)


def aggregates(ports, ifs, lacp):
    """({aggregated interface: its member ports' numbers}, {the same: annotate()'s live state}) of the mapped ports. The
    state is there only where LACP runs: a static aggregation has none."""
    lags, live = {}, {}
    for idx, name in enumerate(ports, start=1):
        ae = next((bare(e, ".") for e in ifs[name].iter("ae-bundle-name")), "") if name in ifs else ""
        if re.fullmatch(r"ae\d+", ae):
            lags.setdefault(ae, []).append(idx)
    for e in lacp.iter("lacp-interface-information"):
        ae = text(e, "lag-lacp-header/aggregate-name")
        if ae in lags:
            carrying = {bare(p, "name") for p in e.iterfind("lag-lacp-protocol")
                        if "distributing" in text(p, "lacp-mux-state").lower()}
            live[ae] = {"bundled": {i for i in lags[ae] if ports[i - 1] in carrying}}
    return lags, live

def rows(ports, interfaces, macs, stp, vlans, lacp=ET.Element("nothing")):
    """The port table. Junos names an aggregated interface in the MAC table and in spanning tree, never its members: its
    clients are shown on its lowest port, its spanning-tree state on each."""
    ifs, trees, learned = by_port(interfaces, macs, stp, vlans)
    lags, live = aggregates(ports, ifs, lacp)
    ae_of = {i: ae for ae, members in lags.items() for i in members}
    out = []
    for idx, name in enumerate(ports, start=1):
        ae = ae_of.get(idx)
        i, t = ifs.get(name), trees.get(ae or name)
        sfp = name.startswith("xe-") or name.startswith("et-")
        if i is None:   # a cage without a module has no interface at all
            out.append(polled.row(idx, name, False, 0, sfp, **polled.stp_fields(None, None, 0, False, False)))
            continue
        up = text(i, "oper-status") == "up"
        found = [{"mac": m, "vlan": v, "static": False, "age": 0} for m, v in
                 learned.get(name, []) + (learned.get(ae, []) if ae and idx == lags[ae][0] else [])]
        counters = {k: v for k, v in (
            ("rx_bytes", number(i, "traffic-statistics/input-bytes")),
            ("tx_bytes", number(i, "traffic-statistics/output-bytes")),
            ("rx_packets", number(i, "traffic-statistics/input-packets")),
            ("tx_packets", number(i, "traffic-statistics/output-packets")),
            ("rx_errors", number(i, "input-error-list/input-errors")),
            ("tx_errors", number(i, "output-error-list/output-errors")),
            ("rx_dropped", number(i, "input-error-list/input-drops")),
            ("tx_dropped", number(i, "output-error-list/output-drops")),
            ("rx_multicast", number(i, "ethernet-mac-statistics/input-multicasts")),
            ("tx_multicast", number(i, "ethernet-mac-statistics/output-multicasts")),
            ("rx_broadcast", number(i, "ethernet-mac-statistics/input-broadcasts")),
            ("tx_broadcast", number(i, "ethernet-mac-statistics/output-broadcasts")))
            if v is not None}
        speed = mbps(text(i, "speed")) or mbps(text(i, "ethernet-autonegotiation/local-info/local-link-speed")) or (10000 if sfp else 1000)
        out.append(polled.row(
            idx, name, up, speed, sfp, "half" not in either(i, "duplex", "link-mode").lower(), text(i, "admin-status") != "down",
            found, counters, **(polled.stp_fields(
                ROLES.get(either(t, "port-role", "interface-role")),
                STATES.get(either(t, "port-state", "interface-state"), "discarding"),
                number(t, "port-cost") or number(t, "interface-cost") or 0, False, up) if t is not None
                else polled.stp_fields(None, None, 0, False, up))))
        if text(i, "bpdu-error", "none").lower() != "none":   # BPDU guard shut it: UniFi's reason 2 (docs/protocol.md)
            out[-1].update(error_disabled=True, error_disabled_reason=2)
    number_of = {ae: int(ae[2:]) + 1 for ae in lags}     # UniFi counts aggregations from 1, Junos from ae0
    return annotate(out, {number_of[ae]: m for ae, m in lags.items()}, {number_of[ae]: s for ae, s in live.items()})

def watts(raw):
    m = re.match(r"\s*([0-9.]+)\s*W", raw)
    return float(m[1]) if m else 0.0

def power(ports, interfaces, controller):
    """({UniFi port: PoE readings}, {UniFi port: poe_caps}, the budget in watts)."""
    found, caps = {}, {}
    for e in interfaces.iter("interface-information"):
        name = bare(e, "interface-name")
        if name not in ports:
            continue
        idx, on, kind = ports.index(name) + 1, text(e, "interface-status").upper() == "ON", text(e, "interface-class")
        found[idx] = {"poe_mode": "off" if text(e, "interface-enabled").lower() == "disabled" else "auto",
                      "poe_enable": on, "poe_good": on, "poe_class": f"Class {kind}" if on and kind.isdigit() else "Unknown",
                      "poe_power": f"{watts(text(e, 'interface-power')) if on else 0:.2f}"}
        plus = "AT" in text(e, "interface-fourpair-enabled").upper() or watts(text(e, "interface-power-limit")) > AF_MOST
        caps[idx] = backend.POE_8023AF | (backend.POE_8023AT if plus else 0)
    return found, caps, int(sum(watts(text(c, "controller-maxpower")) for c in controller.iter("controller-information")))


def lldp_entries(root, ports):
    """(interface, chassis ID in upper case, entry) of each LLDP neighbour on one of the ports."""
    for n in root.iter("lldp-neighbor-information"):
        name = bare(n, "lldp-local-port-id") or bare(n, "lldp-local-interface")
        mac = text(n, "lldp-remote-chassis-id")
        if name in ports and re.fullmatch(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", mac):
            yield name, mac.upper(), n


def without_port_id(root, ports):
    """(interface, chassis ID) of the neighbours the brief list gives no port ID for. It leaves the ID out when the
    neighbour also sends a port description; get-lldp-interface-neighbors has both."""
    return [(name, mac) for name, mac, n in lldp_entries(root, ports) if not text(n, "lldp-remote-port-id")]


def port_ids(detail):
    """{chassis ID: port ID} of the neighbours in a get-lldp-interface-neighbors answer."""
    return {text(n, "lldp-remote-chassis-id").upper(): text(n, "lldp-remote-port-id")
            for n in detail.iter("lldp-neighbor-information")}


def neighbours(root, ports, known=None):
    """The LLDP table; `known` {(interface, chassis ID): port ID} fills in the port IDs the brief list leaves out."""
    out = []
    for name, mac, n in lldp_entries(root, ports):
        idx = ports.index(name) + 1
        out.append({"chassis_id": mac, "is_wired": True, "local_port_idx": idx, "local_port_name": f"Port {idx}",
                    "port_id": text(n, "lldp-remote-port-id") or (known or {}).get((name, mac))
                    or text(n, "lldp-remote-port-description"),
                    "port_descr": text(n, "lldp-remote-port-description")})
    return out


def own_chassis(local):
    """The chassis ID the switch sends in its own LLDP frames, lower case: None if it is not a MAC, or LLDP is off."""
    mac = text(local, ".//lldp-local-chassis-id").lower()
    return mac if re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", mac) else None


def stp_root(bridge):
    """The spanning tree's root and the switch's own priority, from get-stp-bridge-information. The agent's MAC stays
    the root while the switch is it: the bridge MAC is not the one the controller knows. Without spanning tree there is
    nothing to say."""
    b = next(bridge.iter("cist-bridge-parameters"), None)
    if b is None:
        return {}
    out, mac = {}, re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
    priority = number(b, "this-bridge/bridge-priority")
    if priority is not None:
        out["stp_priority"] = priority
    own, root = (text(b, f"{k}/bridge-mac").lower() for k in ("this-bridge", "root-bridge"))
    if mac.fullmatch(root) and root != own:
        out["root_switch"] = root
    return out


def system(uptime, engine):
    """(system(), environment()) as far as Junos reports them; a virtual one reports only its uptime."""
    out, env = {}, {}
    for e in uptime.iter("system-booted-time"):
        for t in e.iter("time-length"):
            if t.get("seconds", "").isdigit():
                out["uptime"] = int(t.get("seconds"))
    e = next(engine.iter("route-engine"), None)
    if e is not None:
        idle = number(e, "cpu-idle")
        if idle is not None:
            out["cpu"] = str(100 - idle)
        size = re.match(r"(\d+)\s*MB", text(e, "memory-dram-size") or text(e, "memory-system-total"))
        used = number(e, "memory-buffer-utilization") or number(e, "memory-system-total-util")
        if size and used is not None:
            out["mem_total"] = int(size[1]) << 20
            out["mem_used"] = out["mem_total"] * used // 100
        t = e.find("temperature")
        if t is not None and t.get("celsius", "").isdigit():
            env = {"has_temperature": True, "general_temperature": int(t.get("celsius"))}
    return out, env


class Session:
    """One NETCONF session on an SSH connection of its own."""

    def __init__(self, connect):
        self.connect, self.buf = connect, ""

    async def __aenter__(self):
        self.ssh = self.connect()
        conn = await self.ssh.__aenter__()
        try:
            self.w, self.r, _ = await asyncio.wait_for(conn.open_session(subsystem="netconf"), SSH_TIMEOUT)
            await self._answer(SSH_TIMEOUT)
            self.w.write("<hello xmlns='urn:ietf:params:xml:ns:netconf:base:1.0'><capabilities><capability>"
                         f"urn:ietf:params:netconf:base:1.0</capability></capabilities></hello>{END}")
        except BaseException:
            await self.ssh.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exc):
        await self.ssh.__aexit__(*exc)

    async def _answer(self, timeout):
        return await asyncio.wait_for(self._until_end(), timeout)

    async def _until_end(self):
        # Not readuntil(): it gives up on an answer larger than the SSH window, 2 MB, as a big MAC table is.
        parts, size, tail = [], 0, ""
        chunk = self.buf
        while True:
            at = (tail + chunk).find(END)
            if at >= 0:
                text = "".join(parts) + chunk
                at += len(text) - len(chunk) - len(tail)
                self.buf = text[at + len(END):]
                return text[:at]
            parts.append(chunk)
            size += len(chunk)
            if size > webread.MAX_ANSWER:
                raise webread.AnswerTooBig(f"answer over {webread.MAX_ANSWER} bytes")
            tail = (tail + chunk)[1 - len(END):]
            chunk = await self.r.read(1 << 16)
            if not chunk:
                raise ConnectionError("the NETCONF session ended")

    async def rpc(self, body, timeout=RPC_TIMEOUT):
        self.w.write(f"<rpc>{body}</rpc>{END}")
        return parse(await self._answer(timeout))


class JunosBackend(PolledBackend):
    label, docs = "junos", "docs/junos.md"
    # Each undone when it is set back to default in the controller (docs/junos.md).
    features = frozenset({"device-ssh", "stp", "stp-auto-edge", "stp-bpdu-guard", "vlan-access", "vlan-tagging"})
    read_every = READ_EVERY

    def __init__(self, state_dir, mac=None):
        self.read_only = os.environ.get("JUNOS_READ_ONLY", "0") == "1"
        if self.read_only:
            self.features = frozenset({"device-ssh"})
        self.poe, self._poe, self._caps, self._budget = os.environ.get("JUNOS_POE", "0") == "1", {}, {}, 0
        super().__init__(state_dir, mac, os.environ["JUNOS_HOST"], portcfg.expand_ports(os.environ["JUNOS_PORTS"]),
                         int(os.environ.get("JUNOS_UPLINK", "0") or 0),
                         os.environ.get("JUNOS_APPLY", "0") == "1" and not self.read_only,
                         os.environ.get("JUNOS_REPIN", "0") == "1", "JUNOS_REPIN")
        self.port = int(os.environ.get("JUNOS_PORT", "22"))
        self.user, self.password = os.environ["JUNOS_USER"], os.environ["JUNOS_PW"]
        self.rollback = int(os.environ.get("JUNOS_ROLLBACK", "2"))
        self.allow_reboot = os.environ.get("JUNOS_ALLOW_REBOOT", "0") == "1"
        self._model = self._root = None
        self._vlans = {"default": 1}
        self._port_ids = {}   # {(interface, chassis ID): (the neighbour's port ID, when it was asked for)}
        self._pending = 0   # until then an unconfirmed commit may still be waiting for Junos to undo it
        self._pending_file = os.path.join(state_dir, "junos-pending.json")   # the same over a restart, by the wall clock
        try:
            with open(self._pending_file) as fh:
                left = json.load(fh)["until"] - time.time()
            self._pending = time.monotonic() + min(left, COMMIT_TIMEOUT + 60 * self.rollback + UNDO_TIME)
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _session(self):
        return Session(lambda: self.pins.ssh(self.host, self.port, username=self.user, password=self.password,
                                             client_keys=[], agent_path=None, connect_timeout=SSH_TIMEOUT))

    def _run(self, coroutine):
        try:
            return asyncio.run(coroutine)
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None
        except ET.ParseError as exc:
            raise ValueError(f"answer is not XML ({exc})") from None

    # --- read ---------------------------------------------------------------------------------------------------
    async def _get(self, rpcs):
        try:
            async with asyncio.timeout(READ_TIME) as limit:
                return await self._answers(rpcs)
        except TimeoutError:
            if limit.expired():
                raise TimeoutError(f"the switch's answers take longer than {READ_TIME} s") from None
            raise

    async def _answers(self, rpcs):
        out = {}
        async with self._session() as s:
            if self._model is None:
                info = await s.rpc("<get-software-information/>")
                self._model = next((text(e, ".") for e in info.iter("product-model")), "unknown")
                version = next((text(e, ".") for e in info.iter("junos-version")), "unknown")
                self._hardware = self._model, "Junos " + version
                log.info("junos: %s is a %s, Junos %s", self.host, self._model, version)
            if OLD.search(self._model):
                raise ValueError(f"a {self._model} has the older, non-ELS command line; not supported (docs/junos.md)")
            for key, body in rpcs.items():
                try:
                    out[key] = await s.rpc(body)
                except RpcError as exc:   # LLDP or spanning tree not configured, say
                    if key in ("interfaces", "config"):
                        raise
                    log.debug("junos: %s: %s", key, exc)
                    out[key] = ET.Element("nothing")
            if "lldp" in out:
                out["port-ids"] = await self._ask_port_ids(s, out["lldp"])
        return out

    async def _ask_port_ids(self, s, lldp):
        """{(interface, chassis ID): port ID} for the neighbours the brief list gives none for. One RPC for an interface,
        whatever the number of neighbours on it, when one first shows and then every PORT_ID_EVERY seconds."""
        now, kept, answers = time.monotonic(), {}, {}
        for name, mac in without_port_id(lldp, self.ports):
            found, at = self._port_ids.get((name, mac), (None, 0))
            if found is None or now - at > PORT_ID_EVERY:
                if name not in answers:
                    try:
                        answers[name] = port_ids(await s.rpc("<get-lldp-interface-neighbors><interface-device>"
                                                             f"{escape(name)}</interface-device></get-lldp-interface-neighbors>"))
                    except RpcError as exc:
                        log.debug("junos: LLDP neighbours of %s: %s", name, exc)
                        answers[name] = {}
                found, at = answers[name].get(mac) or found or "", now   # a failed read keeps the ID it had
            kept[(name, mac)] = found, at
        self._port_ids = kept
        return {k: found for k, (found, _) in kept.items() if found}

    def front_ports(self):
        """The ports there are (frontports.py)."""
        a = self._run(self._get({"interfaces": "<get-interface-information><terse/></get-interface-information>",
                                 "blocks": "<get-pic-information/>"}))
        blocks = {(number(fpc, "slot"), number(pic, "pic-slot")): text(pic, "pic-type")
                  for fpc in a["blocks"].iter("fpc") for pic in fpc.iterfind("pic") if None not in (number(fpc, "slot"), number(pic, "pic-slot"))}
        return frontports.juniper([text(i, "name") for i in a["interfaces"].iter("physical-interface")], blocks)

    def read_state(self):
        a = self._run(self._get({**STATE, **(POE if self.poe else {})}))
        if self.poe:
            self._poe, self._caps, self._budget = power(self.ports, a["poe"], a["poe-controller"])
        sys, env = system(a["uptime"], a["engine"])
        env.update(stp_root(a["bridge"]))
        self.chassis = own_chassis(a["local"]) or self.chassis
        return rows(self.ports, a["interfaces"], a["macs"], a["stp"], self._vlans, a["lacp"]), sys, \
            neighbours(a["lldp"], self.ports, a.get("port-ids")), env

    def read_config(self):
        self._root = self._run(self._get({"config": CONFIG}))["config"]
        live = config(self._root, self.ports, self.read_only)
        self._vlans = vlan_table(self._root.find(".//configuration"))
        return live

    def fit(self, want, notes):
        if not want.stp:
            notes.append("spanning tree is off in UniFi; left as it is on the switch")
        other = other_stp(self._root.find(".//configuration")) if self._root is not None else None
        if other:
            notes.append(f"the switch runs {other.upper()}: its spanning tree is left alone")
            return want._replace(ports={i: p._replace(edge="auto", stp=True) for i, p in want.ports.items()})
        ports = {}
        for i, p in want.ports.items():
            # "auto" as the Catalyst backend has it: an access port is an edge (and stops being one when it hears a
            # BPDU), a trunk is not.
            edge = p.edge if p.edge != "auto" else "disabled" if p.tagged or p.native is None else "enabled"
            ports[i] = p._replace(edge=edge if p.stp else "disabled")
        return want._replace(ports=ports)

    # --- PoE, shown only (JUNOS_POE) ----------------------------------------------------------------------------
    def poe_ports(self):
        return self._caps

    def poe_budget(self):
        return self._budget

    def poe_status(self):
        return self._poe

    def power_cycle(self, port):
        log.info("power-cycle port %d: not done, PoE is only shown", port)

    def set_poe_mode(self, port, mode):
        log.info("PoE mode %s on port %d: not done, PoE is only shown", mode, port)
        return False

    # --- commands -----------------------------------------------------------------------------------------------
    async def _clear(self, names):
        async with self._session() as s:
            for n in names:
                try:
                    await s.rpc(f"<clear-interfaces-statistics><interface-name>{n}</interface-name>"
                                "</clear-interfaces-statistics>")
                except RpcError as exc:   # a cage without a module has no interface
                    log.debug("junos: clear-counters %s: %s", n, exc)

    def clear_counters(self, port):
        if not self.apply_enabled or (port is not None and not 1 <= port <= len(self.ports)):
            log.info("clear-counters port %s: not done (dry run, or no such port)", port)
            return
        names = self.ports if port is None else [self.ports[port - 1]]
        self._run(self._clear(names))
        log.info("clear-counters: %s", ", ".join(names))

    async def _restart(self):
        async with self._session() as s:
            await s.rpc("<request-reboot/>")

    def reboot(self, reply):
        if self.read_only or not self.allow_reboot:
            log.info("restart requested: not done (%s)", "JUNOS_READ_ONLY=1" if self.read_only else "JUNOS_ALLOW_REBOOT=0")
            return False
        self._run(self._restart())
        log.info("restart requested: %s is restarting", self.host)
        return True

    # --- write --------------------------------------------------------------------------------------------------
    def unsettled(self):
        return time.monotonic() < self._pending

    def _wait(self, seconds):
        """Compare and send nothing for so long; 0: nothing is waiting any more."""
        self._pending = time.monotonic() + seconds if seconds else 0
        if seconds:
            with open(os.open(self._pending_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                json.dump({"until": int(time.time() + seconds)}, fh)
        elif os.path.exists(self._pending_file):
            os.remove(self._pending_file)

    def push(self, want, live):
        if self.read_only:
            return False
        try:
            lines = commands(want, live, self._root, self.ports)
        except ValueError as exc:
            log.info("translator: REFUSED on %s: %s", self.host, exc)
            return False
        if not lines:
            log.info("translator: %s differs in a way the agent does not change (see above)", self.host)
            return False
        log.info("translator: %d lines for %s, undone by Junos in %d min unless confirmed", len(lines), self.host,
                 self.rollback)
        for line in lines:
            log.info("  %s", line)
        self._wait(COMMIT_TIMEOUT + 60 * self.rollback + UNDO_TIME)   # should the agent stop before it is settled
        try:
            self._run(self._load(lines))
        except RpcError as exc:
            self._wait(0)
            log.info("translator: %s refused the change (%s); nothing was committed", self.host, exc)
            return False
        except (OSError, ValueError, TimeoutError) as exc:   # perhaps it was committed: the check below finds out
            log.info("translator: the session with %s broke off (%s)", self.host, exc or type(exc).__name__)
        end = time.monotonic() + 60 * self.rollback   # Junos counts from the end of the commit, which can take minutes
        why = "never read back"
        while time.monotonic() < end - MARGIN:
            try:
                why = self._run(self._confirm(want))
                if why is None:
                    self._wait(0)
                    return True
            except polled.ERRORS as exc:
                why = str(exc) or type(exc).__name__
            time.sleep(5)
        # Never undone from here: `rollback 1` after Junos has undone the change itself would bring it back. Until
        # Junos has, any further commit would confirm it, so nothing is sent (_pending).
        self._wait(max(end - time.monotonic(), 0) + UNDO_TIME)
        log.info("translator: NOT CONFIRMED on %s (%s); Junos goes back to the configuration before it", self.host, why)
        return False

    async def _load(self, lines):
        async with self._session() as s:
            await s.rpc("<lock><target><candidate/></target></lock>")   # refused while somebody else is editing
            try:
                await s.rpc("<load-configuration action='set' format='text'><configuration-set>"
                            f"{escape(chr(10).join(lines))}</configuration-set></load-configuration>")
                await s.rpc(f"<commit-configuration><confirmed/><confirm-timeout>{self.rollback}</confirm-timeout>"
                            "<log>dragoman: UniFi config</log></commit-configuration>", COMMIT_TIMEOUT)
            except RpcError:
                await s.rpc("<discard-changes/>")
                raise
            try:
                await s.rpc("<unlock><target><candidate/></target></unlock>")
            except RpcError as exc:   # it is committed all the same, and the lock goes with the session
                log.debug("junos: unlock: %s", exc)

    async def _confirm(self, want):
        """Read the committed config over a new connection and confirm it when it is what was wanted: None, or what
        still differs. A plain commit is what confirms."""
        async with self._session() as s:
            left = [t for _, t, _ in portcfg.diff(want, config(await s.rpc(CONFIG), self.ports))]
            if left:
                return "; ".join(left)
            await s.rpc("<commit-configuration/>", COMMIT_TIMEOUT)
            return None

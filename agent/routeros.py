"""MikroTik backend: a RouterOS 7 switch behind the UniFi controller, over its REST API (docs/routeros.md).

  read     /interface, /interface/ethernet/monitor, the bridge's ports and MAC table, /ip/neighbor, /system/resource
  write    each port's pvid, frame types, edge and BPDU guard on the bridge, its comment (the UniFi name) and whether
           it is disabled, the bridge VLAN table, and the bridge's VLAN filtering and priority
  safety   RouterOS has no transaction, and every change is saved at once. So a scheduler entry is armed on the switch
           first: unless the agent reads its config back over a new connection and removes the entry, the switch puts
           the old settings back by itself (ROUTEROS_ROLLBACK seconds)

Only what is on ROUTEROS_PORTS is changed: other bridge ports, and the bridge's own place in a VLAN (how the switch is
managed in band), stay as they are. The password goes over HTTPS only, to the pinned certificate (pin.py).
"""

import base64
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request

import polled
import portcfg
from polled import PolledBackend

log = logging.getLogger("dragoman.routeros")

TIMEOUT = 20
ROLLBACK = "dragoman-rollback"   # the scheduler entry's name
OURS = "dragoman"                # the comment of a VLAN table entry the agent made
ONLY_TAGGED = "admit-only-vlan-tagged"
ROLES = {"root-port": "root", "designated-port": "designated", "alternate-port": "alternate",
         "backup-port": "backup", "disabled-port": "disabled"}


class Refused(ValueError):
    """RouterOS answered a request with an error."""


class Rest:
    def __init__(self, host, port, user, password, pins):
        self.base = f"https://{host}:{port}/rest"
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.opener = urllib.request.build_opener(pins.https_handler())

    def __call__(self, method, path, body=None):
        """One request on a connection of its own; the decoded answer. Raises Refused, or OSError for no answer."""
        req = urllib.request.Request(self.base + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": self.auth, "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=TIMEOUT) as r:
                raw = r.read()
        except urllib.error.HTTPError as exc:
            try:
                why = json.loads(exc.read())
                why = why.get("detail") or why.get("message")
            except (ValueError, AttributeError):
                why = None
            raise Refused(f"{method} {path}: HTTP {exc.code} {why or ''}".rstrip()) from None
        return json.loads(raw) if raw.strip() else None


# --- values --------------------------------------------------------------------------------------------------------

def yes(value):
    return value in ("true", "yes", True)


def names(value):
    return {n for n in (value or "").split(",") if n}


def vlan_ids(value):
    """The ids of a "10,20-22" list."""
    out = set()
    for part in names(value):
        lo, _, hi = part.partition("-")
        out |= set(range(int(lo), int(hi or lo) + 1))
    return out


def seconds(value):
    """RouterOS's "1w2d3h4m5s" in seconds."""
    unit = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * unit[u] for n, u in re.findall(r"(\d+)([wdhms])(?![a-z])", value or ""))


def mbps(rate):
    """"1Gbps", "2.5Gbps", "100Mbps" in Mbit/s; 0 when the port reports none."""
    m = re.fullmatch(r"([0-9.]+)([MG])bps", rate or "")
    return int(float(m[1]) * (1000 if m[2] == "G" else 1)) if m else 0


def quote(value):
    """A RouterOS script string: everything but letters, digits and a few safe signs as \\XX, so no value can end the
    string or start a command."""
    return '"' + "".join(chr(b) if re.fullmatch(rb"[A-Za-z0-9_.,:/ -]", bytes([b])) else f"\\{b:02X}"
                         for b in str(value).encode()) + '"'


# --- the switch's configuration ------------------------------------------------------------------------------------

class Raw:
    """What read_config() read, kept for the push and its rollback."""

    def __init__(self, bridge, ports, interfaces, vlans, routed):
        self.bridge, self.ports, self.interfaces = bridge, ports, interfaces
        self.vlans = [v for v in vlans if not yes(v.get("dynamic")) and v.get("bridge") == bridge["name"]]
        self.routed = routed       # VLAN ids with a VLAN interface on the bridge: the bridge itself must carry them

    def members(self, kind, skip_disabled=True):
        """{VLAN id: interfaces} of the static VLAN table, `kind` "tagged" or "untagged"."""
        out = {}
        for v in self.vlans:
            if not (skip_disabled and yes(v.get("disabled"))):
                for vid in vlan_ids(v["vlan-ids"]):
                    out.setdefault(vid, set()).update(names(v.get(kind)))
        return out


def config(raw, ports):
    """The switch's configuration as a portcfg.Config."""
    tagged, untagged = raw.members("tagged"), raw.members("untagged")
    filtering = yes(raw.bridge.get("vlan-filtering"))
    out = {}
    for idx, name in enumerate(ports, start=1):
        b, i = raw.ports.get(name), raw.interfaces.get(name)
        if b is None or i is None:
            continue
        pvid = int(b.get("pvid") or 1)
        native = None if b.get("frame-types") == ONLY_TAGGED else pvid
        also = sorted(v for v, m in untagged.items() if name in m and v != pvid)
        edge = b.get("edge", "auto")
        out[idx] = portcfg.Port(
            enabled=not yes(i.get("disabled")), name=i.get("comment") or None, native=native,
            tagged=frozenset(v for v, m in tagged.items() if name in m and v != native),
            edge={"yes": "enabled", "no": "disabled"}.get(edge, "auto" if edge == "auto" else f"set to {edge}"),
            guard=yes(b.get("bpdu-guard")), odd=f"also untagged in VLAN {also}" if also else "")
    other = () if filtering else (f"VLAN filtering is off on {raw.bridge['name']}, so every port carries every VLAN",)
    return portcfg.Config(out, None, raw.bridge.get("protocol-mode") != "none",
                          int(raw.bridge.get("priority", "0x8000"), 0), other)


def operations(want, live, raw, ports):
    """[(method, path, body)] that make the switch run `want`. VLAN table first, then the ports, then the bridge:
    a port is moved into a VLAN that is already there."""
    ops, bridge, mapped = [], raw.bridge["name"], set(ports)
    now = {k: raw.members(k, skip_disabled=False) for k in ("tagged", "untagged")}
    target = {}
    for vid in set(now["tagged"]) | set(now["untagged"]) | {v for p in want.ports.values() for v in p.tagged} \
            | raw.routed:
        tag = now["tagged"].get(vid, set()) - mapped | {ports[i - 1] for i, p in want.ports.items() if vid in p.tagged}
        plain = now["untagged"].get(vid, set()) - mapped
        if vid in raw.routed and bridge not in plain:
            tag.add(bridge)
        target[vid] = (tag, plain)
    for v in raw.vlans:
        vids = vlan_ids(v["vlan-ids"])
        have = (names(v.get("tagged")), names(v.get("untagged")))
        if all(target.get(x) == have for x in vids) and not yes(v.get("disabled")):
            for x in vids:
                target.pop(x)
        elif len(vids) == 1 and next(iter(vids)) in target and any(target[next(iter(vids))]):
            tag, plain = target.pop(next(iter(vids)))
            ops.append(("PATCH", f"/interface/bridge/vlan/{v['.id']}",
                        {"tagged": ",".join(sorted(tag)), "untagged": ",".join(sorted(plain)), "disabled": "no"}))
        else:   # one entry for several VLANs (written again one by one below), or a VLAN with no port left
            ops.append(("DELETE", f"/interface/bridge/vlan/{v['.id']}", None))
    for vid, (tag, plain) in sorted(target.items()):
        if tag or plain:
            ops.append(("PUT", "/interface/bridge/vlan",
                        {"bridge": bridge, "vlan-ids": str(vid), "tagged": ",".join(sorted(tag)),
                         "untagged": ",".join(sorted(plain)), "comment": OURS}))
    for idx, w in want.ports.items():
        have, name = live.ports[idx], ports[idx - 1]
        if (w.native, w.edge, w.guard) != (have.native, have.edge, have.guard):
            ops.append(("PATCH", f"/interface/bridge/port/{raw.ports[name]['.id']}",
                        {"pvid": str(w.native or 1), "frame-types": "admit-all" if w.native else ONLY_TAGGED,
                         "ingress-filtering": "yes", "bpdu-guard": "yes" if w.guard else "no",
                         "edge": {"enabled": "yes", "disabled": "no"}.get(w.edge, "auto")}))
        if (w.name, w.enabled) != (have.name, have.enabled):
            ops.append(("PATCH", f"/interface/{raw.interfaces[name]['.id']}",
                        {"comment": w.name or "", "disabled": "no" if w.enabled else "yes"}))
    body = {}
    if not yes(raw.bridge.get("vlan-filtering")):
        body["vlan-filtering"] = "yes"
    if want.stp and not live.stp:
        body["protocol-mode"] = "rstp"
    if want.stp and want.priority is not None and want.priority != live.priority:
        body["priority"] = f"0x{want.priority:04X}"
    if body:
        ops.append(("PATCH", f"/interface/bridge/{raw.bridge['.id']}", body))
    return ops


def restore(raw, ports):
    """The RouterOS script that puts back everything operations() can change, whatever part of it was done. Each line
    stands alone, so one that fails does not stop the rest; the entry removes itself last."""
    bridge = quote(raw.bridge["name"])
    lines = [f"/interface/bridge/set [find where name={bridge}] "
             f"vlan-filtering={quote('yes' if yes(raw.bridge.get('vlan-filtering')) else 'no')} "
             f"protocol-mode={quote(raw.bridge.get('protocol-mode', 'rstp'))} "
             f"priority={quote(raw.bridge.get('priority', '0x8000'))}"]
    for name in ports:
        i = raw.interfaces[name]
        lines.append(f"/interface/set [find where name={quote(name)}] comment={quote(i.get('comment', ''))} "
                     f"disabled={'yes' if yes(i.get('disabled')) else 'no'}")
        b = raw.ports[name]
        lines.append(f"/interface/bridge/port/set [find where interface={quote(name)}] "
                     + " ".join(f"{k}={quote({'true': 'yes', 'false': 'no'}.get(b[k], b[k]))}" for k in
                                ("pvid", "frame-types", "ingress-filtering", "edge", "bpdu-guard") if k in b))
    lines.append(f"/interface/bridge/vlan/remove [find where bridge={bridge} and !dynamic]")
    for v in raw.vlans:
        lines.append(f"/interface/bridge/vlan/add bridge={bridge} vlan-ids={quote(v['vlan-ids'])} "
                     f"tagged={quote(v.get('tagged', ''))} untagged={quote(v.get('untagged', ''))} "
                     f"comment={quote(v.get('comment', ''))} disabled={'yes' if yes(v.get('disabled')) else 'no'}")
    lines.append('/log/warning "dragoman: the agent did not confirm its change; the settings before it are back"')
    lines.append(f"/system/scheduler/remove [find where name={quote(ROLLBACK)}]")
    return "\n".join(f":do {{{line}}} on-error={{}}" for line in lines)


# --- the port table ------------------------------------------------------------------------------------------------

def table(ports, interfaces, links, stp, hosts):
    ifs, links = {i["name"]: i for i in interfaces}, {m.get("name"): m for m in links}
    trees, macs = {p.get("interface"): p for p in stp}, {}
    for h in hosts:
        if yes(h.get("local")) or yes(h.get("invalid")) or not yes(h.get("dynamic")):
            continue
        macs.setdefault(h.get("on-interface") or h.get("interface"), []).append(
            {"mac": h["mac-address"].lower(), "vlan": int(h.get("vid") or 1), "static": False, "age": 0})
    rows = []
    for idx, name in enumerate(ports, start=1):
        i, m, t = ifs.get(name, {}), links.get(name, {}), trees.get(name, {})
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
    return rows


def neighbours(entries, ports):
    """The inform's lldp_table from /ip/neighbor (MNDP and CDP neighbours are not LLDP and are left out)."""
    out = []
    for n in entries:
        name = next((p for p in (n.get("interface") or "").split(",") if p in ports), None)
        if name is None or "lldp" not in (n.get("discovered-by") or "") or not n.get("mac-address"):
            continue
        idx = ports.index(name) + 1
        out.append({"chassis_id": n["mac-address"].upper(), "is_wired": True, "local_port_idx": idx,
                    "local_port_name": f"Port {idx}", "port_id": n.get("interface-name", ""), "port_descr": ""})
    return out


class RouterOSBackend(PolledBackend):
    label, docs = "routeros", "docs/routeros.md"
    # Each undone when it is set back to default in the controller (docs/routeros.md).
    features = frozenset({"device-ssh", "stp", "stp-bpdu-guard", "stp-auto-edge", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ["ROUTEROS_HOST"], portcfg.expand_ports(os.environ["ROUTEROS_PORTS"]),
                         int(os.environ.get("ROUTEROS_UPLINK", "0") or 0), os.environ.get("ROUTEROS_APPLY", "0") == "1",
                         os.environ.get("ROUTEROS_REPIN", "0") == "1", "ROUTEROS_REPIN")
        self.bridge = os.environ.get("ROUTEROS_BRIDGE", "bridge")
        self.rollback = int(os.environ.get("ROUTEROS_ROLLBACK", "60"))
        self.rest = Rest(self.host, int(os.environ.get("ROUTEROS_PORT", "443")), os.environ["ROUTEROS_USER"],
                         os.environ["ROUTEROS_PW"], self.pins)
        self._raw = None

    # --- read ---------------------------------------------------------------------------------------------------
    def read_state(self):
        interfaces = self.rest("GET", "/interface")
        ids = {i["name"]: i[".id"] for i in interfaces}
        ether = ",".join(ids[n] for n in self.ports if n in ids and
                         next(i for i in interfaces if i["name"] == n).get("type") == "ether")
        links = self.rest("POST", "/interface/ethernet/monitor", {".id": ether, "once": ""}) if ether else []
        members = [p[".id"] for p in self.rest("GET", "/interface/bridge/port") if p.get("interface") in self.ports]
        stp = self.rest("POST", "/interface/bridge/port/monitor", {".id": ",".join(members), "once": ""}) \
            if members else []
        rows = table(self.ports, interfaces, links, stp, self.rest("GET", "/interface/bridge/host"))
        r = self.rest("GET", "/system/resource")
        system = {"uptime": seconds(r.get("uptime")), "cpu": r.get("cpu-load"), "mem_total": int(r["total-memory"]),
                  "mem_used": int(r["total-memory"]) - int(r["free-memory"])}
        return rows, system, neighbours(self.rest("GET", "/ip/neighbor"), self.ports), self._temperature()

    def _temperature(self):
        try:
            health = self.rest("GET", "/system/health")
        except Refused:
            return {}
        for h in health if isinstance(health, list) else []:   # a virtual RouterOS answers an object with no sensor
            if h.get("name") in ("temperature", "board-temperature1", "cpu-temperature"):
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
        missing = [n for n in self.ports if n not in members]
        if missing:
            # Never added by the agent: a port outside the bridge may be a router's way to the internet.
            raise ValueError(f"{', '.join(missing)} not a port of bridge {self.bridge!r}: add it on the switch, or "
                             "leave it out of ROUTEROS_PORTS")
        self._raw = Raw(bridge, members, interfaces, self.rest("GET", "/interface/bridge/vlan"), routed)
        return config(self._raw, self.ports)

    def fit(self, want, notes):
        off = [i for i, p in want.ports.items() if not p.stp]
        if off:
            notes.append(f"ports {off}: RouterOS has no spanning tree switch per port; it stays on")
        if not want.stp:
            notes.append("spanning tree is off in UniFi; left as it is on the switch")
        return want._replace(ports={i: p._replace(stp=True) for i, p in want.ports.items()})

    # --- write --------------------------------------------------------------------------------------------------
    def _armed(self):
        return [s for s in self.rest("GET", "/system/scheduler") if s.get("name") == ROLLBACK]

    def push(self, want, live):
        raw = self._raw
        ops = operations(want, live, raw, self.ports)
        script = restore(raw, self.ports)
        try:
            if self._armed():
                log.info("translator: an earlier change on %s is still waiting to be undone; later", self.host)
                return None
            self.rest("PUT", "/system/scheduler", {"name": ROLLBACK, "interval": f"{self.rollback}s",
                                                   "policy": "read,write,test", "on-event": script})
        except polled.ERRORS as exc:
            log.info("translator: cannot arm the rollback on %s (%s); nothing changed", self.host, exc)
            return None
        end = time.monotonic() + self.rollback
        log.info("translator: %d changes for %s, undone by the switch in %d s unless confirmed", len(ops), self.host,
                 self.rollback)
        for method, path, body in ops:
            log.info("  %s %s %s", method, path, json.dumps(body) if body else "")
            try:
                self.rest(method, path, body)
            except Refused as exc:
                log.info("translator: %s refused a change (%s); putting the old settings back", self.host, exc)
                return self._undo(script, end)
            except OSError as exc:   # perhaps this change cut the agent off: the checks below, or the switch, decide
                log.info("translator: no answer from %s (%s)", self.host, exc)
                break
        left = ["never read back"]
        while time.monotonic() < end - 5:
            try:
                left = [t for _, t, _ in portcfg.diff(want, self.read_config())]
                if not left:
                    for s in self._armed():
                        self.rest("DELETE", f"/system/scheduler/{s['.id']}")
                        return True
                    break
            except polled.ERRORS as exc:
                log.info("translator: %s not readable yet (%s)", self.host, exc)
            time.sleep(2)
        log.info("translator: NOT CONFIRMED on %s (%s); the switch puts its old settings back", self.host,
                 "; ".join(left) or "the rollback had already run")
        return self._undone(end)

    def _undo(self, script, end):
        try:
            self.rest("POST", "/execute", {"script": script, "as-string": ""})
        except polled.ERRORS as exc:
            log.info("translator: %s did not take the undo (%s); its scheduler does it", self.host, exc)
        return self._undone(end)

    def _undone(self, end):
        """Wait for the rollback entry to be gone, which is the script's last act; always False."""
        while time.monotonic() < end + 30:
            try:
                if not self._armed():
                    log.info("translator: %s runs its settings from before the change again", self.host)
                    return False
            except polled.ERRORS:
                pass
            time.sleep(2)
        log.info("WARNING: the rollback on %s is not confirmed: check /system/scheduler and /log there", self.host)
        return False

    # --- commands -----------------------------------------------------------------------------------------------
    def port_recovery(self, port):
        """RouterOS keeps a port that BPDU guard closed down until it is disabled and enabled on the bridge."""
        if not self.apply_enabled or not 1 <= port <= len(self.ports):
            log.info("port-recovery port %d: not done (dry run, or no such port)", port)
            return
        entry = next(p for p in self.rest("GET", "/interface/bridge/port") if p.get("interface") == self.ports[port - 1])
        for value in ("yes", "no"):
            self.rest("PATCH", f"/interface/bridge/port/{entry['.id']}", {"disabled": value})
        log.info("port-recovery port %d: enabled again", port)

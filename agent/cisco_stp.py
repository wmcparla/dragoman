"""Spanning tree for the Catalyst backend (docs/cisco.md, "Spanning tree").

Write: UniFi's switch.stp.* and per-port switch.port.N.stp.* lines become IOS spanning-tree commands.
  * CISCO_STP_MODE=rapid-pvst (default) or mst. MST puts every VLAN in instance 0 under a fixed region, so the
    Catalyst and UniFi's RSTP switches form one tree; rapid-PVST only agrees with them on VLAN 1.
  * stp.edge: enabled -> portfast (portfast trunk on a trunk), disabled -> no portfast, auto -> portfast on access
    ports only. An access port that hears a BPDU drops its edge status at once, so auto is safe there; a trunk
    is likely another switch, so auto never makes a trunk an edge.
  * stp.bpdu_guard -> bpduguard enable, with errdisable recovery so the port comes back by itself; the
    controller's Re-enable (cmd port-recovery, cisco_cmd.py) brings it back at once (docs/cisco.md, "Alerts and
    aggregation state").
  * stp.port_mode=disabled -> bpdufilter enable plus portfast: the port neither sends nor listens to BPDUs and
    forwards at once, which is what UniFi means by STP off on a port. A loop through it is never detected.

Read: per-port role, state, path cost and edge status for the port table, from Cisco-IOS-XE-spanning-tree-oper
when the switch fills it in, otherwise from `show spanning-tree` (a 3850 on 16.12 leaves the oper model empty).
"""

import os
import re

MODE = os.environ.get("CISCO_STP_MODE", "rapid-pvst")
MST_NAME, MST_REVISION = "unifi", 1   # every Catalyst run by the agent joins the same region

# IOS accepts these commands but prints a %-line; the push must not count them as errors (proven on 16.12:
# both appear for portfast on any port that is not operationally an access port, a down one included).
BENIGN = re.compile(r"%(Warning: portfast should only be enabled|Portfast has been configured on )")


def valid_mode(mode):
    if mode not in ("rapid-pvst", "mst"):
        raise ValueError(f"CISCO_STP_MODE must be rapid-pvst or mst, not {mode!r}")
    return mode


def priority(cfg, notes):
    """UniFi's bridge priority if IOS can take it (multiples of 4096 up to 61440), else None."""
    raw = cfg.get("stp_priority")
    if not raw:
        return None
    try:
        n = int(raw)
    except ValueError:
        n = -1
    if n % 4096 or not 0 <= n <= 61440:
        notes.append(f"stp priority {raw} not possible on IOS; left as is")
        return None
    return n


def global_block(cfg, mode, any_bpdu_guard, notes):
    """Global spanning-tree lines, sent as one block whenever any of them changes (the MST region is a
    sub-mode, so its lines cannot be sent on their own)."""
    if cfg.get("stp_status") != "enabled":
        # Turning STP off on a switch with redundant links would loop it; keep it running.
        notes.append("spanning tree is off in UniFi; left on on the Catalyst")
        return []
    prio = priority(cfg, notes)
    if mode == "mst":
        # No instance lines: VLANs not mapped elsewhere belong to instance 0 (the CIST), the one tree UniFi sees.
        lines = ["spanning-tree mst configuration", f" name {MST_NAME}", f" revision {MST_REVISION}", " exit",
                 "spanning-tree mode mst"]
        if prio is not None:
            lines += [f"spanning-tree mst 0 priority {prio}", "no spanning-tree vlan 1-4094 priority"]
    else:
        lines = ["spanning-tree mode rapid-pvst"]
        if prio is not None:
            lines += [f"spanning-tree vlan 1-4094 priority {prio}", "no spanning-tree mst 0 priority"]
    lines.append("errdisable recovery cause bpduguard" if any_bpdu_guard else "no errdisable recovery cause bpduguard")
    return lines


def bpdu_guard(p):
    return p.get("stp.port_mode", "enabled") != "disabled" and p.get("stp.bpdu_guard") == "enabled"


def port_lines(p, trunk):
    """Interface lines for one port. trunk: True, False, or None when the port's VLAN mode was left as is.
    Every line states its setting outright, as the whole block is re-sent when anything in it changes."""
    portfast = "spanning-tree portfast trunk" if trunk else "spanning-tree portfast"
    if p.get("stp.port_mode", "enabled") == "disabled":
        return [portfast, "spanning-tree bpdufilter enable", "no spanning-tree bpduguard"]
    edge = p.get("stp.edge", "auto")
    if edge == "enabled" or (edge == "auto" and trunk is False):
        lines = [portfast]
    else:
        lines = ["no spanning-tree portfast"]   # also clears "portfast trunk"
    lines.append("no spanning-tree bpdufilter")
    lines.append("spanning-tree bpduguard enable" if bpdu_guard(p) else "no spanning-tree bpduguard")
    return lines


# --- read side ---------------------------------------------------------------------------------------------
# UniFi draws a port as blocked only for "discarding" (its RSTP state names); IOS's blocking, listening and broken
# all mean the port drops traffic.
STATES = {"FWD": "forwarding", "LRN": "learning", "BLK": "discarding", "LIS": "discarding", "BKN": "discarding",
          "DIS": "disabled"}
ROLES = {"Root": "root", "Desg": "designated", "Altn": "alternate", "Back": "backup", "Mstr": "master",
         "Disb": "disabled"}
RANK = {"discarding": 0, "learning": 1, "forwarding": 2, "disabled": 3}


def long_name(short):
    return re.sub(r"^Te(?=\d)", "TenGigabitEthernet", re.sub(r"^Gi(?=\d)", "GigabitEthernet", short))


def _pick(found):
    """One entry per port from its entries in every instance (rapid-PVST has one per VLAN): the one that
    forwards least, so a port blocked in any VLAN shows blocked; on a tie the lowest instance (VLAN 1 or MST0,
    the tree UniFi's switches take part in)."""
    out = {}
    for name, entries in found.items():
        out[name] = min(entries, key=lambda e: (RANK.get(e["stp_state"], 9), e["_inst"]))
        out[name].pop("_inst")
    return out


def parse_show(text):
    """`show spanning-tree` -> {long interface name: {stp_role, stp_state, stp_pathcost, stp_edge_port}}."""
    found, inst = {}, 0
    for line in text.splitlines():
        m = re.match(r"^(?:VLAN|MST)(\d+)\s*$", line.strip())
        if m:
            inst = int(m.group(1))
            continue
        m = re.match(r"^((?:Gi|Te|Fo|Tw|Hu)\d+(?:/\d+)+)\s+(\w+)\s+(\w+)\*?\s*(\d+)\s+\d+\.\d+\s*(.*)$", line.strip())
        if not m:
            continue
        name, role, sts, cost, kind = m.groups()
        found.setdefault(long_name(name), []).append({
            "stp_role": ROLES.get(role, role.lower()), "stp_state": STATES.get(sts, "discarding"),
            "stp_pathcost": int(cost), "stp_edge_port": "Edge" in kind.split(), "_inst": inst})
    return _pick(found)


def parse_oper(data):
    """Cisco-IOS-XE-spanning-tree-oper:stp-details, same shape as parse_show. The model has no edge leaf, so
    stp_edge_port is None here and the caller fills it from the configured portfast."""
    found = {}
    details = data.get("Cisco-IOS-XE-spanning-tree-oper:stp-details", data)
    for d in details.get("stp-detail", []):
        m = re.search(r"(\d+)$", str(d.get("instance", "")))
        inst = int(m.group(1)) if m else 0
        for i in d.get("interfaces", {}).get("interface", []):
            role = str(i.get("role", "")).replace("stp-", "")
            state = str(i.get("state", "")).replace("stp-", "")
            state = {"forwarding": "forwarding", "learning": "learning", "disabled": "disabled"}.get(state, "discarding")
            found.setdefault(long_name(i.get("name", "")), []).append({
                "stp_role": role or "disabled", "stp_state": state, "stp_pathcost": int(i.get("cost", 0) or 0),
                "stp_edge_port": None, "_inst": inst})
    return _pick(found)


def port_fields(entry, up, edge_configured):
    """The port table's STP fields. A port in no instance (down, or not forwarding any VLAN) is disabled."""
    if not entry or not up:
        return {"stp_role": "disabled", "stp_state": "disabled", "stp_pathcost": 0, "stp_edge_port": False}
    edge = entry["stp_edge_port"]
    return {"stp_role": entry["stp_role"], "stp_state": entry["stp_state"], "stp_pathcost": entry["stp_pathcost"],
            "stp_edge_port": edge_configured if edge is None else edge}

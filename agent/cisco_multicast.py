"""Multicast (IGMP snooping) and blocked clients for the Catalyst backend (docs/cisco.md, "Multicast and blocked
clients"). Pure functions over the parsed system_cfg: no I/O, so the tests need no switch.

What the controller sends (docs/protocol.md, "Multicast"), and what it becomes on IOS-XE 16.12:
  switch.vlan.N.igmp_snooping          ip igmp snooping vlan V / no ...; a VLAN without the key has snooping off
  switch.vlan.N.igmp_fastleave         ip igmp snooping vlan V immediate-leave
  switch.vlan.N.igmp_querier_status    ip igmp snooping querier (global; needed by any VLAN's querier) and
                                       no ip igmp snooping vlan V querier for every VLAN that does not query
  switch.vlan.N.igmp_querier           ip igmp snooping vlan V querier address <ip>
  switch.vlan.N.igmp_maxresponse       ip igmp snooping vlan V querier max-response-time <s> (querier VLANs)
  switch.vlan.N.igmp_groupmembership   ip igmp snooping vlan V querier query-interval <(membership - response) / 2>
  switch.vlan.N.igmp_mroute_port.K     ip igmp snooping vlan V mrouter interface <port> (the "mrouter" block)
  switch.vlan.N.igmp_mroute_lag.K      ip igmp snooping vlan V mrouter interface Po<lag>
  blocked_sta (setparam), block-sta    mac address-table static <mac> vlan V drop on every VLAN of the config
Logged, not translated: forward_unknown_multicast (IOS-XE has no per-VLAN switch for unknown multicast),
igmp_supression (IOS's report suppression is one global setting), igmp_mcrtrexpiretime (no IOS setting),
switch.multicast.forward_unk_mcast_router_ports=false (IOS always sends multicast to router ports) and
flood_known_protocols (not claimed, so not sent).
"""

import ipaddress
import re

from cisco_num import ascii_int

MROUTER_RE = re.compile(r"ip igmp snooping vlan (\d+) mrouter interface (\S+)")
DROP_RE = re.compile(r"mac address-table static ([0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}) vlan (\d+) drop")
# Per-VLAN IGMP lines in global config, on or off: what igmp_undo() can put back to the IOS defaults.
IGMP_RE = re.compile(r"(no )?ip igmp snooping vlan (\d+)"
                     r"( immediate-leave| querier(?: address| max-response-time| query-interval)?)?(?: \S+)?")
DEFAULT_MROUTER_EXPIRY = "180"


def parse(kv, vlans):
    """{"vlans": {VLAN id: {key: value, "mroute_port": {K: port}, "mroute_lag": {K: lag}}}, "global": {key: value}}
    from system_cfg's key=value lines; `vlans` is parse_cfg's VLAN map (UniFi index -> {"id": ...})."""
    per = {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.vlan\.(\d+)\.(igmp_\w+|forward_unknown_multicast)(?:\.(\d+))?", k)
        if not m or int(m.group(1)) not in vlans:
            continue
        d = per.setdefault(int(vlans[int(m.group(1))]["id"]), {})
        key, k_idx = m.group(2), m.group(3)
        if key in ("igmp_mroute_port", "igmp_mroute_lag") and k_idx:
            n = ascii_int(v, 1, 10**6)   # a bad value skips that one mrouter port
            if n is not None:
                d.setdefault(key[5:], {})[int(k_idx)] = n
        elif not k_idx:
            d[key] = v
    glob = {k[len("switch.multicast."):]: v for k, v in kv.items() if k.startswith("switch.multicast.")}
    return {"vlans": per, "global": glob}


def short_name(ifname):
    """An interface as IOS names it in global lines (mrouter, SPAN): Te2/0/9, Gi1/0/1, Po1."""
    for long, short in (("TenGigabitEthernet", "Te"), ("GigabitEthernet", "Gi"), ("Port-channel", "Po")):
        if ifname.startswith(long):
            return short + ifname[len(long):]
    return ifname


def _is_ip(text):
    try:
        ipaddress.IPv4Address(text)
        return True
    except ValueError:
        return False


def render(cfg, port_names, member_of, masters, notes):
    """(global lines, mrouter lines) for the multicast settings of every VLAN in the config. `member_of` and
    `masters` are lagmirror.plan()'s aggregation maps (port -> lag, lag -> lowest member)."""
    mc = cfg["multicast"]
    vids = sorted({int(d["id"]) for d in cfg["vlans"].values()})
    on = {v for v in vids if mc["vlans"].get(v, {}).get("igmp_snooping") == "true"}
    queriers = {v for v in on if mc["vlans"][v].get("igmp_querier_status") == "true"}
    # A VLAN's querier runs only while the global querier is on, and then every VLAN inherits it unless told not
    # to (IOS-XE 16.12, proven on the 12XS); VLANs outside the config inherit it too (docs/cisco.md).
    g = ["ip igmp snooping querier" if queriers else "no ip igmp snooping querier"]
    mrouter, skipped = [], {}
    for vid in vids:
        i = mc["vlans"].get(vid, {})
        base = f"ip igmp snooping vlan {vid}"
        fast, q = f"{base} immediate-leave", f"{base} querier"
        timers = [f"{q} max-response-time", f"{q} query-interval"]
        if vid not in on:
            # IOS keeps immediate-leave, the querier address and its timers while snooping is off on the VLAN, and
            # even after the VLAN is deleted, so they are negated; each negation is accepted when nothing is set.
            g += [f"no {fast}", f"no {q} address"] + [f"no {t}" for t in timers]
            if queriers:
                g.append(f"no {q}")
            g.append(f"no {base}")
            continue
        g += [base, fast if i.get("igmp_fastleave") == "true" else f"no {fast}"]
        if vid in queriers:
            g.append(q)   # the inherited state; IOS shows only its "no" form
            addr = i.get("igmp_querier", "")
            if _is_ip(addr):
                g.append(f"{q} address {addr}")
            else:
                g.append(f"no {q} address")
                notes.append(f"vlan {vid}: IGMP querier on without an address: IOS queries from the VLAN's interface "
                             "address and stays a non-querier on a VLAN without one")
            g += querier_timers(vid, i, notes)
        else:
            if queriers:
                g.append(f"no {q}")
            g += [f"no {q} address"] + [f"no {t}" for t in timers]
        for k, port in sorted(i.get("mroute_port", {}).items()):
            lag = member_of.get(port)
            if lag:
                mrouter.append((vid, f"Po{lag}"))
            elif 1 <= port <= len(port_names):
                mrouter.append((vid, short_name(port_names[port - 1])))
            else:
                skipped.setdefault(vid, []).append(f"port {port}")
        for k, lag in sorted(i.get("mroute_lag", {}).items()):
            if lag in masters:
                mrouter.append((vid, f"Po{lag}"))
            else:
                skipped.setdefault(vid, []).append(f"aggregate {lag}")
    for vid, what in sorted(skipped.items()):
        notes.append(f"vlan {vid}: multicast router {', '.join(what)} not in the port map or not aggregated here; "
                     "not translated")
    _untranslated(mc, on, notes)
    lines = sorted({f"ip igmp snooping vlan {vid} mrouter interface {name}" for vid, name in mrouter},
                   key=lambda l: (int(l.split()[4]), l))
    return g, lines


def querier_timers(vid, i, notes):
    """The querier's max response time and query interval for one VLAN. UniFi sends the group membership interval,
    not the query interval: by RFC 3376 membership = robustness (2) x query interval + max response, so the query
    interval is (membership - response) / 2 (125 s for UniFi's 260 and 10, the RFC's default)."""
    q = f"ip igmp snooping vlan {vid} querier"
    out = []
    mrt = ascii_int(i.get("igmp_maxresponse"), 1, 25)   # IOS's range and UniFi's
    out.append(f"{q} max-response-time {mrt}" if mrt else f"no {q} max-response-time")
    gmi = ascii_int(i.get("igmp_groupmembership"), 2, 3600)
    qi = (gmi - (mrt or 10)) // 2 if gmi else None
    if qi and qi > (mrt or 10):
        out.append(f"{q} query-interval {qi}")
    else:
        if gmi:
            notes.append(f"vlan {vid}: IGMP membership interval {gmi} s gives no query interval above the "
                         f"{mrt or 10} s response time; the querier keeps IOS's interval")
        out.append(f"no {q} query-interval")
    return out


def _untranslated(mc, on, notes):
    flood = sorted(v for v in on if "forward_unknown_multicast" in mc["vlans"][v])
    if flood:
        notes.append("IGMP flood unknown multicast (vlan " + ", ".join(
            f"{v} {mc['vlans'][v]['forward_unknown_multicast']}" for v in flood) + ") not translated: IOS-XE has no "
            "per-VLAN setting for it (switchport block multicast is per port, across its VLANs)")
    sup = sorted(v for v in on if mc["vlans"][v].get("igmp_supression") == "false")
    if sup:
        notes.append(f"IGMP report suppression off (vlan {', '.join(map(str, sup))}) not translated: IOS keeps its "
                     "global report suppression")
    expiry = sorted(v for v in on if mc["vlans"][v].get("igmp_mcrtrexpiretime", DEFAULT_MROUTER_EXPIRY)
                    != DEFAULT_MROUTER_EXPIRY)
    if expiry:
        notes.append(f"IGMP router expiry time (vlan {', '.join(map(str, expiry))}) not translated: IOS has no "
                     "setting for it")
    if mc["global"].get("forward_unk_mcast_router_ports") == "false":
        notes.append("not forwarding unknown multicast to router ports is not translated: IOS always sends "
                     "multicast to its multicast router ports")
    if "flood_known_protocols" in mc["global"]:
        notes.append("flood known protocols not translated (not claimed: it needs a static group per protocol, "
                     "VLAN and port)")


VLAN_QUERIER_RE = re.compile(r"(no )?ip igmp snooping vlan \d+ querier")


def querier_sequence(sent, desired):
    """`sent` (global lines about to be sent) with a VLAN's querier turned back on the way IOS takes it.
    `ip igmp snooping vlan N querier` is refused with "Command did not take effect" while the VLAN has no forwarding
    port, and the VLAN's `no ... querier` stays (16.12, proven on the 12XS). The global querier off and on clears
    every VLAN's `no ... querier`, so it is sent instead, followed by the `no` line of each VLAN that does not query
    (from `desired`). Nothing changes when no VLAN's querier is to be turned back on."""
    if not any(VLAN_QUERIER_RE.fullmatch(l) and not l.startswith("no ") for l in sent):
        return sent
    out = [l for l in sent if not VLAN_QUERIER_RE.fullmatch(l)
           and l not in ("ip igmp snooping querier", "no ip igmp snooping querier")]
    return out + ["no ip igmp snooping querier", "ip igmp snooping querier"] + [
        l for l in desired if VLAN_QUERIER_RE.fullmatch(l) and l.startswith("no ")]


def igmp_undo(applied, desired):
    """Lines that return the IGMP settings of a VLAN the desired config no longer mentions (the VLAN was deleted)
    to the IOS defaults, from the applied global lines."""
    keep = {m.group(2) for m in map(IGMP_RE.fullmatch, desired) if m}
    out = []
    for line in applied:
        m = IGMP_RE.fullmatch(line)
        if not m or m.group(2) in keep:
            continue
        neg, vid, sub = m.groups()
        sub = (sub or "").strip()
        if sub and not neg and sub != "querier":
            out.append(f"no ip igmp snooping vlan {vid} {sub}")
        elif neg and sub in ("", "querier"):
            out.append(f"ip igmp snooping vlan {vid}{' querier' if sub else ''}")
    return list(dict.fromkeys(out))


# --- blocked clients ------------------------------------------------------------------------------------------

def dotted(mac):
    """aa:bb:cc:dd:ee:ff -> aabb.ccdd.eeff, as IOS writes a MAC."""
    h = re.sub(r"[^0-9a-f]", "", mac.lower())
    return ".".join(h[i:i + 4] for i in range(0, 12, 4))


def blocked_lines(macs, vids, own, notes):
    """A static drop entry for each blocked client in each VLAN of the config: IOS discards frames from and to that
    address in the VLAN, on every port (proven on 16.12). The switch's own addresses are held: dropping one could
    cut the switch off. IOS takes unicast addresses only; blocklist.parse() already refused the others."""
    out = []
    for mac in macs:
        d = dotted(mac)
        if d in own:
            notes.append(f"blocked client {mac} is an address of the switch itself; not dropped")
            continue
        out += [f"mac address-table static {d} vlan {v} drop" for v in sorted(vids)]
    return out

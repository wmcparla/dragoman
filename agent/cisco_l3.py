"""Layer 3 for the Catalyst backend: networks routed on the switch, its static routes, DHCP relay and server, and
Isolate Network (docs/cisco.md, "Layer 3"; the keys in docs/protocol.md, "Layer 3"). Pure functions over the parsed
system_cfg; the objects it renders are handled by cisco_objects.py.

What the controller sends a switch that claims L3 routing (captured on Network 10.6.109):
  switch.routing_enabled=true|false                          (false in every push while nothing is routed)
  switch.routing_interface.N.{id,name,vlan,ip,mask,type,opmode,purpose,default_route}
      opmode manual | dhcp_server | dhcp_relay; purpose guest = the network's "Isolate Network"; no `type` on the
      transit network the controller makes itself ("Inter-VLAN routing", VLAN 4040)
  switch.routing_interface.N.dhcp_server.{ipstart,ipend,gateway,leasetime,dns.K}
  switch.routing_interface.N.dhcp_relay.K.ip
  switch.routing_interface.N.route.K.{prefix,mask,gateway,interface}   gateway Null0 (interface 0) = black hole,
      interface <routing_interface id> without a gateway = out of that network's VLAN; the transit's route 1 is the
      switch's default route via the gateway
What IOS gets:
  ip routing; an SVI per routed network (description, ip address, ip helper-address per relay server); ip route
  per route; per DHCP server network an `ip dhcp pool UNIFI-<vlan>` and `ip dhcp excluded-address` around its range;
  per isolated network the access list UNIFI-ISOLATE-<vlan> on its SVI, in and out.
"""

import ipaddress
import re

from cisco_num import ascii_int

POOL = "UNIFI-{vid}"
ISOLATE = "UNIFI-ISOLATE-{vid}"
MAX_LEASE = 365 * 86400   # a year; IOS counts days up to 365
SVI_RE = re.compile(r"Vlan(\d+)$")
# Only the agent's own access lists (UNIFI-ACL, UNIFI-ISOLATE-<vlan>): an operator's access group on a port stays.
SET_LINE_RE = re.compile(r"ip helper-address \S+|ip access-group UNIFI-\S+ (?:in|out)")


def parse(kv):
    """The layer 3 part of system_cfg: {"enabled": bool, "ifaces": {N: {key: value}}} with each interface's routes
    under "routes" {K: {...}}, DHCP relay servers under "relay" [ip, ...] and DNS servers under "dns" [ip, ...]."""
    ifaces = {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.routing_interface\.(\d+)\.(.+)", k)
        if not m:
            continue
        i = ifaces.setdefault(int(m.group(1)), {"routes": {}, "relay": {}, "dns": {}})
        sub = m.group(2)
        r = re.fullmatch(r"route\.(\d+)\.(\w+)", sub)
        d = re.fullmatch(r"dhcp_relay\.(\d+)\.ip", sub)
        n = re.fullmatch(r"dhcp_server\.dns\.(\d+)", sub)
        if r:
            i["routes"].setdefault(int(r.group(1)), {})[r.group(2)] = v
        elif d:
            i["relay"][int(d.group(1))] = v
        elif n:
            i["dns"][int(n.group(1))] = v
        else:
            i[sub] = v
    for i in ifaces.values():
        i["relay"] = [i["relay"][k] for k in sorted(i["relay"])]
        i["dns"] = [i["dns"][k] for k in sorted(i["dns"])]
    return {"enabled": kv.get("switch.routing_enabled") == "true", "ifaces": ifaces}


def _net(ip, mask):
    return ipaddress.ip_interface(f"{ip}/{mask}")


def _lease(seconds):
    """IOS `lease <days> [<hours> [<minutes>]]` for a lease time in seconds, at least one minute, as IOS shows it:
    trailing zero fields left out (`lease 2 0` shows as `lease 2`). None for IOS's default of one day, which the
    running config does not show; a pool's lease going back to it is then removed (`no lease`)."""
    s = max(60, int(seconds))
    d, rest = divmod(s, 86400)
    h, rest = divmod(rest, 3600)
    fields = [d, h, rest // 60]
    while len(fields) > 1 and fields[-1] == 0:
        fields.pop()
    return None if fields == [1] else "lease " + " ".join(map(str, fields))


def render(l3, describe=lambda name: name, hand_svis=frozenset(), hand_routing=False, hand_nets=()):
    """({SVI block: lines}, {"routing": [...], "dhcp-pools": [...], "isolation": [...]}, extra VLAN ids, notes).
    `describe` turns a network name into an IOS description (or None). Nothing is rendered while routing is off:
    `ip routing` and everything else the agent made is then removed through the applied record. `hand_svis` are
    the VLANs whose SVI the switch has and the agent did not make (cisco_mgmt.hand_made): such a network is not
    routed by the agent, so an operator's SVI (a management address) is never rewritten or later deleted.
    `hand_routing`: the switch ran `ip routing` before the agent wanted it, so the agent never writes or removes it.
    `hand_nets`: what the switch routes on interfaces the agent did not make (cisco_mgmt.hand_networks); an isolated
    network is kept from these too."""
    svis, notes, vlans = {}, [], set()
    blocks = {"routing": [], "dhcp-pools": [], "isolation": []}
    if not l3["enabled"]:
        return svis, blocks, vlans, notes
    routing, pools, isolation = ([] if hand_routing else ["ip routing"]), [], []
    excluded = []
    by_id, routed = {}, []   # routing_interface id -> VLAN id; the networks a guest network is isolated from
    skipped = {}             # SVI the agent leaves alone -> the network UniFi has there
    for n, i in sorted(l3["ifaces"].items()):
        try:
            vid = int(i.get("vlan", ""))
            addr = _net(i["ip"], i["mask"])
        except (KeyError, ValueError):
            notes.append(f"routed network {i.get('name', n)!r}: no valid VLAN or address; not translated")
            continue
        if not 2 <= vid <= 4094 or 1002 <= vid <= 1005:
            # VLAN 1's SVI is the switch's own in-band address (cisco/base-config.txt); 1002-1005 are IOS's.
            notes.append(f"routed network {i.get('name', n)!r}: VLAN {vid} cannot be routed by the agent; "
                         "not translated")
            skipped[f"Vlan{vid}"] = addr.network
            continue
        if vid in hand_svis:
            notes.append(f"routed network {i.get('name', n)!r}: the switch already has interface Vlan{vid}, which "
                         "the agent did not make; left as it is and not routed by the agent (remove it by hand to "
                         "let UniFi route this network)")
            skipped[f"Vlan{vid}"] = addr.network
            continue
        by_id[i.get("id", str(n))] = vid
        vlans.add(vid)
        if i.get("type") is not None:
            routed.append((vid, addr.network))
        desc = describe(i.get("name"))
        lines = [f"description {desc}" if desc else "no description", f"ip address {addr.ip} {addr.netmask}"]
        mode = i.get("opmode", "manual")
        if mode == "dhcp_relay":
            lines += [f"ip helper-address {s}" for s in i["relay"] if _is_ip(s)]
        elif mode == "dhcp_server":
            pool, excl, pnotes = _dhcp_pool(vid, addr, i)
            pools += pool
            excluded += excl
            notes += pnotes
        elif mode != "manual":
            notes.append(f"routed network {i.get('name', n)!r}: DHCP mode {mode!r} not translated")
        if i.get("purpose") == "guest":
            acl = ISOLATE.format(vid=vid)
            lines += [f"ip access-group {acl} in", f"ip access-group {acl} out"]
        lines.append("no shutdown")
        svis[f"Vlan{vid}"] = lines
    # The transit stays open also when its SVI is not the agent's (its state was lost).
    transit = {f"Vlan{i.get('vlan')}" for i in l3["ifaces"].values() if i.get("type") is None}
    # An address by DHCP is not in the running config: UniFi's network for that VLAN stands in for it.
    beside = {name: nets or ((skipped[name],) if name in skipped else ())
              for name, nets in hand_nets if name not in transit}
    for n, i in sorted(l3["ifaces"].items()):
        svi = f"Vlan{i.get('vlan')}"
        if i.get("purpose") == "guest" and svi in svis:
            vid = int(i["vlan"])
            isolation += _isolation(vid, [net for v, net in routed if v != vid],
                                    [net for name, nets in beside.items() if name != svi for net in nets],
                                    [s for s in i["relay"] if _is_ip(s)], [s for s in i["dns"] if _is_ip(s)])
        elif i.get("purpose") == "guest" and svi in beside:
            notes.append(f"WARNING: routed network {i.get('name', n)!r} is NOT isolated: Isolate Network is on in "
                         f"UniFi, but the agent did not make interface {svi} and does not change it")
        for k, r in sorted(i["routes"].items()):
            line = _route(r, by_id, notes)
            if line and line not in routing:
                routing.append(line)
    if isolation:
        notes += [f"WARNING: isolated networks are NOT kept from the network on {name}: it gets its address by DHCP, "
                  "so the agent does not know which network that is" for name, nets in beside.items() if not nets]
    blocks["routing"] = routing + excluded
    blocks["dhcp-pools"] = pools
    blocks["isolation"] = isolation
    return svis, blocks, vlans, notes


def _is_ip(text):
    try:
        ipaddress.IPv4Address(text)
        return True
    except ValueError:
        return False


def _route(r, by_id, notes):
    """`ip route` for one UniFi route: via a next hop, to Null0 (black hole) or out of a routed network's SVI."""
    try:
        net = ipaddress.IPv4Network(f"{r['prefix']}/{r['mask']}", strict=False)
    except (KeyError, ValueError):
        notes.append(f"route {r.get('name')!r}: no valid prefix; not translated")
        return None
    head = f"ip route {net.network_address} {net.netmask}"
    gw = r.get("gateway")
    if gw == "Null0":
        return f"{head} Null0"
    if gw:
        if _is_ip(gw):
            return f"{head} {gw}"
        notes.append(f"route {r.get('name')!r}: next hop {gw!r} not translated")
        return None
    vid = by_id.get(r.get("interface"))
    if vid:
        return f"{head} Vlan{vid}"
    notes.append(f"route {r.get('name')!r}: interface {r.get('interface')!r} is not a routed network here; "
                 "not translated")
    return None


def _dhcp_pool(vid, addr, i):
    """(pool lines, excluded-address lines, notes) for a network the switch serves DHCP on: IOS leases from the
    whole subnet except what is excluded, so everything outside UniFi's range is excluded."""
    s = i.get("dhcp_server.ipstart")
    e = i.get("dhcp_server.ipend")
    net = addr.network
    try:
        start, end = ipaddress.IPv4Address(s), ipaddress.IPv4Address(e)
    except (TypeError, ValueError):
        return [], [], [f"vlan {vid}: DHCP server range {s!r}-{e!r} not valid; not translated"]
    if not (start in net and end in net and start <= end):
        return [], [], [f"vlan {vid}: DHCP server range {s}-{e} is not inside {net}; not translated"]
    first, last = net.network_address + 1, net.broadcast_address - 1
    excl = []
    if start > first:
        excl.append(f"ip dhcp excluded-address {first} {start - 1}")
    if end < last:
        excl.append(f"ip dhcp excluded-address {end + 1} {last}")
    if start <= addr.ip <= end:
        excl.append(f"ip dhcp excluded-address {addr.ip}")
    pool = [f"ip dhcp pool {POOL.format(vid=vid)}", f" network {net.network_address} {net.netmask}"]
    notes = []
    gw = i.get("dhcp_server.gateway") or str(addr.ip)
    if not _is_ip(gw):
        notes.append(f"vlan {vid}: DHCP gateway {gw!r} is not an IPv4 address; the network's own address {addr.ip} "
                     "is the default router")
        gw = str(addr.ip)
    pool.append(f" default-router {gw}")
    dns = [d for d in i["dns"] if _is_ip(d)]
    if dns:
        pool.append(f" dns-server {' '.join(dns)}")
    raw = i.get("dhcp_server.leasetime")
    seconds = ascii_int(raw or 86400, 0, MAX_LEASE)
    if seconds is None:
        notes.append(f"vlan {vid}: DHCP lease time {raw!r} is not a number of seconds up to {MAX_LEASE}; "
                     "the lease stays at IOS's default of one day")
        seconds = 86400
    lease = _lease(seconds)
    if lease:
        pool.append(f" {lease}")
    return pool, excl, notes


def _isolation(vid, others, hand, relay, dns):
    """The access list that keeps an isolated network apart from the switch's other routed networks, both ways (the
    transit is left open: the gateway is the network's way out). Applied in and out on the network's SVI, so it sees
    traffic routed from and to the network; DHCP relay answers come from the switch itself and are not filtered.
    `others` are the networks the agent routes, `hand` those on interfaces it did not make. The gateway may be in one
    of these, so the DHCP and DNS servers UniFi gives the network stay reachable there; a relay's server is taken for
    a DNS server too, since the agent does not see which one it hands out."""
    near = lambda servers: [s for s in servers if any(ipaddress.IPv4Address(s) in net for net in hand)]
    entries = []
    for proto, port, servers in (("udp", 67, relay), ("udp", 53, relay + dns), ("tcp", 53, relay + dns)):
        for s in near(servers):
            entries += [f" permit {proto} any host {s} eq {port}", f" permit {proto} host {s} eq {port} any"]
    for net in others + hand:
        # A loopback's /32 is `host`, as IOS shows it: written with a wildcard it would be drift at every check.
        side = f"host {net.network_address}" if net.prefixlen == 32 else f"{net.network_address} {net.hostmask}"
        entries += [f" deny ip any {side}", f" deny ip {side} any"]
    return [f"ip access-list extended {ISOLATE.format(vid=vid)}", *dict.fromkeys(entries), " permit ip any any"]


def undo(old, new):
    """`no` commands for the lines IOS keeps one of per value (a relay server, an access list on a port or SVI) that
    `old` (applied or shown) has and `new` lacks; writing the new set does not remove them."""
    want = {l.strip() for l in new}
    return [f"no {l.strip()}" for l in old or [] if SET_LINE_RE.fullmatch(l.strip()) and l.strip() not in want]


def removed_svis(desired, applied):
    """`no interface VlanN` for each SVI the agent made that the controller no longer routes."""
    return [f"no interface {b}" for b in applied if SVI_RE.match(b) and b not in desired]

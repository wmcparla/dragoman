"""Switch ACL rules for the Catalyst backend (docs/cisco.md, "Switch ACL rules"; the keys in docs/protocol.md).

UniFi's Policy Table -> ACL Rules reach a switch that claims them (switch_caps max_custom_ip_acls and
max_custom_mac_acls) as numbered groups, MAC rules and IPv4 rules each from 1 in the UI's order, one group per
combination of protocol, address and port a rule expands to (captured on Network 10.6.109):
  switch.acl.ip.N.{name,action,type,src.ip,dst.ip,src.port,dst.port,src.port_range,dst.port_range}
      action permit|deny; type ip|tcp|udp (the UI's TCP/UDP is a tcp and a udp group); an address is `any` or a
      CIDR (a network side is its gateway address with the prefix length); a side without a port has
      port_range 1-65535
  switch.acl.mac.N.{name,action,vlan,src.mac,src.mask,dst.mac,dst.mask}
A UniFi switch applies them to every port, inbound. Here the IPv4 rules become the extended access list UNIFI-ACL, in
order, ending in `permit ip any any` (UniFi's rules allow what they do not match; IOS's lists deny it), applied as a
port ACL (`ip access-group UNIFI-ACL in`) on every mapped port and port-channel. MAC rules are not translated: on a
Catalyst 3850 a MAC access list matches only non-IP frames, so a rule blocking a device would leave its IP traffic
through; the Catalyst does not claim them.
"""

import ipaddress
import re

NAME = "UNIFI-ACL"
MAX_RULES = 64      # claimed as max_custom_ip_acls: what the UI lets a user assign to the switch
MAX_ENTRIES = 512   # groups after the controller's expansion (TCP/UDP, several addresses and ports multiply)


def parse(kv):
    """{"ip": [rule, ...], "mac": [rule, ...]} in UniFi's order, each rule a dict of its keys."""
    out = {"ip": {}, "mac": {}}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.acl\.(ip|mac)\.(\d+)\.(.+)", k)
        if m:
            out[m.group(1)].setdefault(int(m.group(2)), {})[m.group(3)] = v
    return {kind: [rules[n] for n in sorted(rules)] for kind, rules in out.items()}


def _addr(text):
    """An ACL address for UniFi's `any` or CIDR (host bits are dropped: a network side arrives as its gateway's
    address with the prefix length)."""
    if text == "any":
        return "any"
    net = ipaddress.IPv4Network(text, strict=False)
    if net.prefixlen == 32:
        return f"host {net.network_address}"
    return f"{net.network_address} {net.hostmask}"


def _port(rule, side):
    """The port match of one side: `eq N`, `range A B`, or nothing for any port."""
    p = rule.get(f"{side}.port")
    if p:
        n = int(p)
        if not 1 <= n <= 65535:
            raise ValueError(f"port {p}")
        return f" eq {n}"
    r = rule.get(f"{side}.port_range")
    if r and r != "1-65535":
        a, b = (int(x) for x in r.split("-"))
        if not 1 <= a <= b <= 65535:
            raise ValueError(f"port range {r}")
        return f" range {a} {b}"
    return ""


def entry(rule):
    """One UniFi IPv4 group as the body of an extended ACL entry (no sequence number), as IOS shows it."""
    action = {"permit": "permit", "deny": "deny"}[rule["action"]]
    proto = {"ip": "ip", "tcp": "tcp", "udp": "udp"}[rule.get("type", "ip")]
    src, dst = _addr(rule.get("src.ip", "any")), _addr(rule.get("dst.ip", "any"))
    if proto == "ip":
        return f"{action} ip {src} {dst}"
    return f"{action} {proto} {src}{_port(rule, 'src')} {dst}{_port(rule, 'dst')}"


# TCP access kept open on every switch managed in band (cisco_mgmt.py): SSH and HTTPS.
MGMT_PORTS = (22, 443)


def render(acl, limit=MAX_ENTRIES, keep_open=(), snmp_port=None):
    """(ACL block lines for cisco_objects, notes). No rules, no list: the agent removes the one it made. The
    controller counts rules against the claim, but sends one group per protocol, address and port a rule names;
    more groups than `limit` are not translated at all (and logged on every config), since a list cut short would
    let through what a later deny should stop. `keep_open` are the switch's management addresses on a switch
    managed in band: the list starts by permitting SSH, HTTPS and, for the SNMP reader, its UDP port to them,
    so no UniFi rule locks the agent out."""
    notes = []
    if acl["mac"]:
        notes.append(f"{len(acl['mac'])} MAC ACL rules not translated: a 3850 matches MAC access lists against non-IP "
                     "frames only")
    rules = acl["ip"]
    if not rules:
        return [], notes
    if len(rules) > limit:
        return [], notes + [f"{len(rules)} IPv4 ACL entries are more than the {limit} the agent writes; NO ACL rules "
                                 "are applied"]
    out = [f"ip access-list extended {NAME}"]
    for address in keep_open:
        out += [f" permit tcp any host {address} eq {p}" for p in MGMT_PORTS]
        if snmp_port is not None:
            out.append(f" permit udp any host {address} eq {snmp_port}")
    for n, rule in enumerate(rules, start=1):
        try:
            e = f" {entry(rule)}"
        except (KeyError, ValueError) as exc:
            # One rule left out changes what the list means; better none than a different one.
            return [], notes + [f"ACL rule {rule.get('name', n)!r} not translated ({exc}); NO ACL rules are applied"]
        if e in out:   # IOS keeps an entry once (a second one is dropped without a word); the first one decides
            notes.append(f"ACL rule {rule.get('name', n)!r} repeats an earlier rule; written once")
        else:
            out.append(e)
    out.append(" permit ip any any")   # UniFi's rules allow what they do not match; IOS's lists end in a deny
    return out, notes


def port_lines(block):
    """The line each mapped port and port-channel gets while the list exists."""
    return [f"ip access-group {NAME} in"] if block else []

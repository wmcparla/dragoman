"""Backend for a Dell N-Series switch (DNOS 6: N1500, N2000, N3000) over its SSH command line (docs/dellos6.md).

  read    ports, clients, spanning-tree state, LLDP neighbours, PoE, with nothing but `show` commands (Cli)
  write   only with DELLOS6_APPLY=1: what docs/dellos6.md lists, spanning tree only with DELLOS6_STP=1 (Writer; dellos6_plan.py and
          dellos6_l3.py make the commands, cliwrite.py sends them, reads them back and saves or takes them back)

MLD snooping and its querier are the switch's own: never offered, never changed.
The parsers are pure functions of the command output, written from an N2048P on 6.7.1.28.
"""

import hashlib
import logging
import os
import re
import time

import asyncssh

import backend
import blocklist
import cisco_acl
import cisco_dot1x
import cisco_edgeport
import cisco_multicast
import clishell
import dellos6_l3
import dellos6_plan as plan
import polled
import portcfg
from clishell import CliError
from cliwrite import CliWriteBackend

log = logging.getLogger("dragoman.dellos6")

PORT = r"(?:Gi|Te|Fo|Tw)\d+/\d+/\d+"
SPEED = {"Te": 10000, "Fo": 40000, "Tw": 2500}
STATUS, SWITCHPORT, NAMES, ADMIN = "show interfaces status", "show interfaces switchport", "show interfaces description", "show interfaces configuration"
VLANS, LAGS, POWER = "show vlan", "show interfaces port-channel", "show power inline"
MACS, TREE, LLDP, COUNTERS, SYSTEM, VERSION = "show mac address-table", "show spanning-tree", "show lldp remote-device all", \
    "show interfaces counters", "show system", "show version"
STATE = (STATUS, ADMIN, NAMES, MACS, TREE, COUNTERS, SYSTEM, VERSION)
STORM, RUNNING = "show storm-control all", "show running-config"    # the second also has password hashes: only port lines are kept
CONFIG = (STATUS, ADMIN, NAMES, SWITCHPORT, VLANS, LAGS, STORM, RUNNING)
RATE_MAX = 14880000             # packets per second of storm control
NO_CHANNEL = 1000               # added to UniFi's number of an aggregation the switch has no port-channel for
NAME_MAX = 64
MAX_RULES = 70                  # in the access lists together: the switch has room for 3914, and each of its ports takes them all
SERVICES = {"domain": "53", "echo": "7", "ftp": "21", "ftp-data": "20", "http": "80", "www": "80", "smtp": "25", "snmp": "161", "telnet": "23",
            "tftp": "69", "bgp": "179", "pop2": "109", "pop3": "110", "ntp": "123", "rip": "520", "time": "37", "who": "513"}
STP = frozenset({"stp", "stp-auto-edge", "stp-bpdu-guard"})      # DELLOS6_STP
UNSEEN = ("protected", "storm", "speed", "shape", "loop", "secure", "trust", "locks", "snooped",
          "voice", "voices", "med", "auth", "mtu", "stp", "edge", "tree", "priority", "guard")
# UniFi's words for a QoS policy and for 802.1X on a port, and the switch's. Its multi_host lets each client in by itself.
MATCH = {"dscp": "match ip dscp", "cos": "match cos", "precedence": "match ip precedence", "protocol": "match protocol", "srcl4port": "match srcl4port",
         "dstl4port": "match dstl4port"}
MARK = {"dscp": "mark ip-dscp", "cos": "mark cos", "precedence": "mark ip-precedence", "queue": "assign-queue"}
AUTH = {"auto": frozenset({"host-mode multi-host"}), "multi_host": frozenset({"host-mode multi-auth"}),
        "mac_based": frozenset({"host-mode multi-auth", "mab"}), "force_unauthorized": frozenset({"port-control force-unauthorized"})}
KEY_WAIT = 3                    # seconds to see whether an answer of one key was enough
CYCLE = 5                       # seconds without power in a Power Cycle
STATES = {"FWD": "forwarding", "LRN": "learning", "BLK": "discarding", "DSC": "discarding"}
ROLES = {"Root": "root", "Desg": "designated", "Altn": "alternate", "Back": "backup", "Mstr": "root"}


class Cli(clishell.Cli):
    allowed = re.compile(r"show [a-z0-9\-/ ]+|enable|terminal length 0")
    prompt = re.compile(r"(?:^|\n)([^\n]{1,120}?)([>#])[ \t]*$")
    pager = re.compile(clishell.LINE_START + r"--More-- or \(q\)uit[^\n\r]*")
    refused = re.compile(r"^\s*(% ?\w|Command not found|Incomplete command|Ambiguous command|An invalid|Error\b)", re.I | re.M)
    no_pager, enable_setting, docs = "terminal length 0", "DELLOS6_ENABLE_PW", "docs/dellos6.md"


class Writer(Cli):
    """The session that changes the switch. Its prompt also names the mode: "host(config-if-Gi1/0/3)#"."""
    allowed = re.compile(r"terminal length 0|enable|configure|exit|interface (?:port-channel \d+|" + PORT + r")|(?:no )?vlan \d+|(?:no )?shutdown"
                         r"|switchport mode (?:access|trunk)|switchport (?:access|trunk native) vlan \d+|no description"
                         r"|switchport trunk allowed vlan (?:all|\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)|power inline (?:auto|never)"
                         r"|channel-group \d+ mode (?:active|on)|no channel-group|switchport protected [0-2]|no switchport protected"
                         r"|storm-control (?:broad|multi|uni)cast(?: (?:level|rate) \d+)?|no storm-control (?:broad|multi|uni)cast(?: (?:level|rate))?"
                         r"|traffic-shape \d+ kbps|no traffic-shape|speed (?:auto(?: \d+)*|\d+)|no speed|clear counters(?: " + PORT + r")?"
                         r"|(?:no )?keepalive|(?:no )?ip dhcp snooping(?: trust| vlan \d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)?|switchport port-security dynamic 0"
                         r"|(?:no )?switchport port-security(?: mac-address (?:[0-9a-f]{4}\.){2}[0-9a-f]{4} vlan \d+)?|no switchport port-security dynamic"
                         r"|(?:no )?(?:mac access-list extended|ip access-list) UNIFI-[A-Z]+(?:-\d+)?|(?:mac|ip) access-group UNIFI-[A-Z]+(?:-\d+)? in \d+"
                         r"|no (?:mac|ip) access-group UNIFI-[A-Z]+(?:-\d+)? in|(?:permit|deny) [a-z0-9. ]+"
                         r"|no (?:policy|class)-map UNIFI-Q[\d-]+|class-map match-all UNIFI-Q\d+-\d+|policy-map UNIFI-Q\d+ in|class UNIFI-Q\d+-\d+"
                         r"|match (?:ip dscp|ip precedence|cos|protocol|srcl4port|dstl4port) (?:\d+|tcp|udp|icmp|igmp|gre|icmpv6)|assign-queue [0-6]"
                         r"|mark (?:ip-dscp|ip-precedence|cos) \d+|(?:no )?service-policy in \S+|(?:no )?lldp med|system jumbo mtu \d+|no system jumbo mtu"
                         r"|switchport voice vlan(?: \d+)?|no switchport voice vlan|authentication port-control (?:auto|force-(?:un)?authorized)"
                         r"|authentication host-mode [a-z-]+|no authentication host-mode|(?:no )?mab|(?:no )?(?:" + "|".join(plan.LOGINS) + r")"
                         r"|" + "|".join(plan.OFF.values()) + r""
                         r"|radius server auth [\d.]+|no radius server [\d.]+|auth-port \d+|show authentication interface (?:ten)?gigabitethernet [\d/]+"
                         r"|spanning-tree(?: priority \d+)?|(?:no )?spanning-tree (?:disable|portfast|auto-portfast|bpdu-protection)|reload"
                         r"|(?:no )?ip igmp snooping vlan \d+(?: immediate-leave| mrouter interface (?:Po\d+|" + PORT + r"))?"
                         r"|(?:no )?ip igmp snooping querier(?: vlan \d+)?|ip igmp snooping querier vlan \d+ address [\d.]+|no ip igmp snooping querier vlan \d+ address"
                         r"|(?:no )?interface vlan (?!1$)\d+|(?:no )?ip routing|(?:no )?service dhcp|(?:no )?ip route [\d.]+ [\d.]+ (?:Null0|[\d.]+|vlan \d+)"
                         r"|(?:no )?ip dhcp excluded-address [\d.]+(?: [\d.]+)?|(?:no )?ip dhcp pool UNIFI-\d+|ip address [\d.]+ [\d.]+|no ip address"
                         r"|(?:no )?ip helper-address [\d.]+|network [\d.]+ [\d.]+|(?:default-router|dns-server) [\d.]+|lease \d+(?: \d+){0,2}"
                         r"|(?:no )?monitor session 1 (?:mode|(?:source|destination) interface " + PORT + r")|no monitor session 1 destination interface"
                         r"|description \"[^\x00-\x1f\"\\?!|]{1,%d}\"|copy running-config startup-config" % NAME_MAX)
    enters = re.compile(r"configure|interface .*|vlan \d+|mac access-list .*|ip access-list .*|radius server .*|class.*|policy-map .*")
    keys, uplinks = {}, ()          # {RADIUS server: its key}, and the uplink, with the ports it shares a port-channel with

    def _prompt(self, text):
        m = self.prompt.search(text)
        return m if m and (self.host is None or m[1].strip() == self.host or m[1].lower().startswith(self.host.lower() + "(config")) else None

    async def run(self, command):
        """As usual, but saving asks first, and takes one key for an answer; "key of <server>" types a secret that nothing else says."""
        if command.startswith("key of "):
            return await self._key(command)
        if command in plan.STARTS:      # from here on the uplink too asks for a login, unless this says otherwise
            for port in self.uplinks or ("the uplink",):
                kind = {"Gi": "gigabitethernet", "Te": "tengigabitethernet"}.get(port[:2])
                said = await super().run(f"show authentication interface {kind} {port[2:]}") if kind else ""
                if not re.search(r"^Port Control Mode\.+ *force-authorized", said, re.M | re.I):
                    raise CliError(f"{command}: not sent, as {port} is the uplink and is not known to be free of it")
        if command == "reload":
            return await self._reload()
        if not command.startswith("copy "):
            return await super().run(command)
        self._send(command)
        await self._until(lambda text: re.search(r"\(y/n\)[ ?:]*$", text, re.I))
        self.proc.stdin.write("y")
        patience, self.timeout = self.timeout, KEY_WAIT
        try:
            _, text = await self._until(self._prompt)
        except ConnectionError:
            if self.proc.stdout.at_eof():
                raise
            self.timeout = patience     # it is still saving, or wants Enter too
            self.proc.stdin.write("\n")
            _, text = await self._until(self._prompt)
        finally:
            self.timeout = patience
        return text.strip()

    async def _reload(self):
        """It asks up to three things, each for one key: no to saving, which is a setting of the agent, and yes to the rest."""
        self._send("reload")
        sure = False
        try:
            while True:
                asked, text = await self._until(lambda text: re.search(r"([^\n]*)\(y/n\)[ ?:]*$", text, re.I) or self._prompt(text))
                if asked.re is self.prompt:
                    raise CliError(f"reload: {(text.strip().splitlines() or ['no answer'])[0][:100]}")
                sure = "save" not in asked[1].lower()
                self.proc.stdin.write("y" if sure else "n")
        except (ConnectionError, asyncssh.Error):       # the connection goes with it, in whatever way
            if not sure:
                raise
        return ""

    async def _key(self, command):
        typed = f'key 0 "{self.keys[command.removeprefix("key of ")]}"'
        self.allowed = re.compile(re.escape(typed))
        try:
            await super().run(typed)
        except CliError:
            raise CliError(f"{command}: refused") from None
        finally:
            del self.allowed
        return ""


# --- meaning --------------------------------------------------------------------------------------------------------

def table(text):
    """The rows of a table as {port: {heading: cell}}: columns are where the line of dashes says, headings may take two lines."""
    out, heads, above = {}, None, []
    for line in text.splitlines():
        if re.fullmatch(r"\s*-{2,}(?: +-{2,})+\s*", line):
            spans = [m.span() for m in re.finditer(r"-+", line)]
            edges = [(a, b2) for (a, _), (b2, _) in zip(spans, spans[1:] + [(None, None)])]
            heads = [(" ".join(filter(None, (h[a:b].strip() for h in above[-2:]))), a, b) for a, b in edges]
            continue
        above = above + [line] if line.strip() else []
        m = re.match(rf"\s*({PORT})\b", line)
        if heads and m:
            out.setdefault(m[1], {}).update({h: line[a:b].strip() for h, a, b in heads})
    return out


def ports(status, admin):
    """{port: what the switch says of it}, in its order."""
    rows, more, out = table(status), table(admin), {}
    for p, r in rows.items():
        speed = r.get("Speed", "")
        out[p] = {"up": r.get("Link State") == "Up", "speed": int(speed) if speed.isdigit() else 0, "full": r.get("Duplex") != "Half",
                  "enabled": more.get(p, {}).get("Admin State", "Up") != "Down", "fast": p[:2] in ("Te", "Fo"),
                  "fixed": p.startswith("Te") and r.get("Neg") == "Off"}
    if not out:
        raise CliError(f"{STATUS}: no ports in the answer")
    return out


def names(text):
    """{port: description}. Read by hand: a long one runs past its column."""
    return {m[1]: m[2].strip() for m in re.finditer(rf"^({PORT})(?:[ \t]+(\S.*))?$", text, re.M) if m[2]}


def macs(text, lag_of):
    """{port: MAC table entries}. A port-channel's are on the port `lag_of` names for it."""
    out = {}
    for m in re.finditer(rf"^(\d+)\s+((?:[0-9A-F]{{4}}\.){{2}}[0-9A-F]{{4}})\s+(\w+)\s+({PORT}|Po\d+)\s*$", text, re.M | re.I):
        port = lag_of.get(m[4], m[4])
        h = m[2].replace(".", "").lower()
        out.setdefault(port, []).append({"mac": ":".join(h[i:i + 2] for i in range(0, 12, 2)), "vlan": int(m[1]), "age": 0,
                                         "static": m[3].lower() != "dynamic"})
    return out


def counters(text):
    """{port: packets}: the switch gives no bytes here."""
    out, way = {}, None
    for line in text.splitlines():
        if m := re.match(r"\s*Port\s+(In|Out)TotalPkts", line):
            way = {"In": "rx", "Out": "tx"}[m[1]]
        elif re.match(r"\s*Ch\s", line):
            way = None
        elif way and (m := re.match(rf"\s*({PORT})\s+(\d+)\s+\d+\s+(\d+)\s+(\d+)\s*$", line)):
            out.setdefault(m[1], {}).update({f"{way}_packets": int(m[2]), f"{way}_multicast": int(m[3]), f"{way}_broadcast": int(m[4])})
    return out


def neighbours(text, mapped):
    out = []
    for m in re.finditer(rf"^({PORT})\s+\d+\s+((?:[0-9a-f]{{2}}:){{5}}[0-9a-f]{{2}})[ \t]*(\S*)", text, re.M | re.I):
        if m[1] in mapped:
            idx = mapped.index(m[1]) + 1
            out.append({"chassis_id": m[2].upper(), "is_wired": True, "local_port_idx": idx, "local_port_name": f"Port {idx}",
                        "port_id": m[3], "port_descr": ""})
    return out


def uptime(text):
    m = re.search(r"^System Up Time: *(\d+) days?, *(\d+)h:(\d+)m:(\d+)s", text, re.M)
    return ((int(m[1]) * 24 + int(m[2])) * 60 + int(m[3])) * 60 + int(m[4]) if m else None


def power(text):
    """({port: its row}, the budget in watts) from `show power inline`."""
    out = {}
    for p, r in table(text).items():
        if r.get("State") in ("auto", "never", "static"):
            mw = re.search(r"\d+", next((v for h, v in r.items() if h.startswith("Power[")), ""))
            kind = re.match(r"Class ?(\d)", next((v for h, v in r.items() if h.startswith("Class")), ""))
            out[p] = {"mode": r["State"], "on": r.get("Status") == "On", "watts": int(mw[0]) / 1000 if mw else 0,
                      "class": f"Class {kind[1]}" if kind else "Unknown"}
    m = re.search(r"^Total Power\.+ *(\d+)", text, re.M)
    return out, int(m[1]) if m and out else 0


def lags(text):
    """{port-channel: its ports}, those with none left out."""
    out, lag = {}, None
    for line in text.splitlines():
        lag = m[1] if (m := re.match(r"(Po\d+)\s", line)) else lag if line.startswith(" ") else None
        for head, first, last in re.findall(r"((?:Gi|Te|Fo|Tw)\d+/\d+/)(\d+)(?:-(\d+))?", line) if lag else ():
            out.setdefault(lag, []).extend(f"{head}{n}" for n in range(int(first), int(last or first) + 1))
    return out


def ids(spec):
    out = set()
    for part in re.findall(r"\d+(?:-\d+)?", spec):
        lo, _, hi = part.partition("-")
        out |= set(range(int(lo), int(hi or lo) + 1))
    return frozenset(out)


def settings(text):
    """({interface: its lines}, the lines about mirroring, those about other settings of the whole switch that the agent knows) of a
    running config; everything else in it is dropped here."""
    out, mirror, whole, at = {}, [], [], None
    for line in map(str.strip, text.splitlines()):
        if m := re.fullmatch(rf"interface (?:port-channel (\d+)|({PORT}|Po\d+))", line):
            at = out.setdefault(f"Po{m[1]}" if m[1] else m[2], [])
        elif m := re.fullmatch(r"(?:mac access-list extended|ip access-list) (\S+)(?: extended)?", line):
            at = out.setdefault(m[1], [])
        elif m := re.fullmatch(r'(interface vlan \d+|ip dhcp pool) ?"?([^"\s]*)"?', line):
            at = out.setdefault(f"{m[1]} {m[2]}".strip(), [])
        elif m := re.fullmatch(r"(class-map|policy-map|class|radius server auth)(?: match-all)? (UNIFI-Q\S+|[\d.]+)(?: in| ipv4)?", line):
            at = out.setdefault(f"{m[1]} {m[2]}", [])
        elif line == "exit":
            at = None
        elif at is not None:
            if not line.startswith(("key ", "!")):          # "!match ip dscp 46(ef)" is a remark above the line itself
                at.append(line)
        elif line.startswith("monitor session "):
            mirror.append(line.removeprefix("monitor session "))
        elif re.match(r"(?:keepalive|switchport port-security|switchport voice vlan|ip dhcp snooping|(?:ip|mac) access-group|ipv6 traffic-filter|(?:no )?spanning-tree|system jumbo|mab|authentication|dot1x|aaa authentication dot1x|aaa authorization network"
                      r"|(?:no )?ip igmp snooping|ip routing|service dhcp|ip route|ip dhcp excluded-address)(?: |$)", line):
            whole.append(line)
    return out, mirror, whole


def rule(line):
    """A rule of an access list as the agent writes it, however the switch lists it."""
    line = re.sub(r"\bhost (\S+)", r"\1 0.0.0.0", re.sub(r"^\d+ ", "", line.lower()))
    line = re.sub(r"(\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)", lambda m: "any" if m[2] == "255.255.255.255" else m[0], line)
    def number(m):
        return " ".join(SERVICES.get(x, x) for x in m[0].split(" "))
    return re.sub(r"\beq \S+|\brange \S+ \S+", number, line)


DSCP = {"be": 0, "ef": 46, **{f"cs{n}": 8 * n for n in range(8)}, **{f"af{c}{d}": 8 * c + 2 * d for c in range(1, 5) for d in range(1, 4)}}


def qos_line(line):
    """A line of a class or a policy with numbers for names."""
    head, _, last = line.lower().rpartition(" ")
    last = {"6": "tcp", "17": "udp", "1": "icmp", "2": "igmp", "47": "gre", "58": "icmpv6"}.get(last, last) if head == "match protocol" else str(DSCP.get(last, last)) if "dscp" in head \
        else SERVICES.get(last, "20" if last == "ftpdata" else last)
    return f"{head} {last}"


def profiles(blocks):
    """The agent's QoS policies, as plan.State.profiles has them."""
    out = {name.split()[1] for name in blocks if name.startswith("policy-map ")}
    for name in {x.split()[1] for x in blocks if x.startswith(("class-map ", "class "))}:
        policy, _, number = name.rpartition("-")
        said = ["; ".join(sorted(map(qos_line, blocks.get(f"{kind} {name}", ())))) for kind in ("class-map", "class")]
        out = out - {policy} | {f"{policy} {number} {' -> '.join(said)}"}
    return frozenset(out)


def servers(blocks, known, asked):
    """The agent's RADIUS servers. `known` {address: digest of the key it was given}, `asked` those UniFi wants, with the key's."""
    out = set()
    for ip in known:
        if (lines := blocks.get(f"radius server auth {ip}")) is not None:
            port = next((x.split()[1] for x in lines if x.startswith("auth-port ")), "1812")
            out.add(f"{ip}:{port}" + plan.OTHER_KEY * (known[ip] != asked.get(ip)))
    return frozenset(out)


def logins(lines):
    return frozenset("mab" if x.split()[0] == "mab" else x.removeprefix("authentication ") for x in lines
                     if re.fullmatch(r"mab(?: auth-type \S+)?|authentication (?:port-control force-\S+|host-mode \S+)", x))


def attached(lines):
    """The access lists for incoming traffic on an interface."""
    return frozenset(m[1] for m in map(re.compile(r"(?:(?:ip|mac) access-group|ipv6 traffic-filter) (\S+)(?: in)?(?: \d+)?").fullmatch, lines) if m)


def known_logins(lines):
    """Those of plan.LOGINS that are on. Capitals are the default in the third, so it may come without."""
    return frozenset(x for x in plan.LOGINS if x in lines or x.removesuffix(" uppercase") in lines)


def snooping(lines, vlans_):
    """IGMP snooping in the words of plan.State. It is on in every VLAN that is not listed; None: off for the whole switch."""
    if "no ip igmp snooping" in lines:
        return None
    out = {str(v) for v in vlans_ if f"no ip igmp snooping vlan {v}" not in lines}
    for line in lines:
        if line == "ip igmp snooping querier":
            out.add("querier")
        elif m := re.fullmatch(r"ip igmp snooping querier vlan (\d+)(?: address (\S+))?", line):
            out.add(f"{m[1]} address {m[2]}" if m[2] else f"{m[1]} querier")
        elif m := re.fullmatch(r"ip igmp snooping vlan (\d+) (?:(immediate-leave)|mrouter interface (\S+))", line):
            out.add(f"{m[1]} fast" if m[2] else f"{m[1]} router {m[3]}")
    return frozenset(x for x in out if x == "querier" or int(x.split()[0]) in vlans_)


def mac_lists(rules, notes):
    """{access list: its rules} for UniFi's MAC rules. Each is for one VLAN, and `vlan eq` finds only tagged frames (CLI guide), so the rules
    of a VLAN are also in a list of their own without it, for the ports that have only that VLAN."""
    out = {}
    for r in rules:
        vid, do = int(r["vlan"]), {"permit": "permit", "deny": "deny"}[r["action"]]
        def side(end):
            if r.get(f"{end}.mac", "any") == "any":
                return "any"
            mac, mask = (r[f"{end}.{x}"].replace(":", "").lower() for x in ("mac", "mask"))
            if not re.fullmatch(r"[0-9a-f]{24}", mac + mask):
                raise ValueError("a MAC address")
            care = int(mask, 16)
            return " ".join(".".join(f"{x:012x}"[i:i + 4] for i in (0, 4, 8)) for x in (int(mac, 16) & care, care ^ (1 << 48) - 1))
        text = f"{do} {side('src')} {side('dst')}"
        out.setdefault(f"{plan.MACS}-{vid}", []).append(text)
        out.setdefault(plan.MACS, []).append(f"{text} vlan eq {vid}")
    for name, lines in list(out.items()):
        lines = list(dict.fromkeys(lines))
        while lines and lines[-1].startswith("permit"):     # it changes nothing there, and would let the frame past the IP rules
            lines.pop()
        out[name] = lines
    if any(x.startswith("permit") for lines in out.values() for x in lines):
        notes.append("what a MAC rule allows is not checked against the IP rules any more")
    return {name: lines for name, lines in out.items() if lines}


def switchwide(lines, blocks):
    """The plan.State of what is set for the whole switch. `blocks` has the rules of its access lists."""
    lists = {f"{name} {n} {rule(x)}" for name in plan.ours(blocks) for n, x in enumerate(blocks[name], start=1)}
    lists |= {name for name in plan.ours(blocks) if not blocks[name]}
    on = known_logins(lines)
    if not on - {plan.AUTHZ, plan.LOGINS[2]}:       # these two do nothing alone, and may serve something else
        on = frozenset()
    mtu = next((int(x.split()[-1]) for x in lines if re.fullmatch(r"system jumbo mtu \d+", x)), 0)
    said = {m[1]: m[2] for m in map(re.compile(r"spanning-tree (mode|priority) (\S+)").fullmatch, lines) if m}
    listed = [ids(m[1]) for m in map(re.compile(r"ip dhcp snooping vlan ([\d,\- ]+)").fullmatch, lines) if m]
    return plan.State(plan.WHOLE, loop=any(x.split()[0] == "keepalive" for x in lines), locks="switchport port-security" in lines,
                      snooped=frozenset().union(*listed) if "ip dhcp snooping" in lines else frozenset(),
                      filters=attached(lines), lists=frozenset(lists), auth=on, mtu=mtu, voices="switchport voice vlan" in lines,
                      profiles=profiles(blocks), tree="no spanning-tree" not in lines, guard="spanning-tree bpdu-protection" in lines,
                      priority=int(said.get("priority", plan.PRIORITY)) if said.get("mode", "rstp") in ("rstp", "stp") else None)


def clients(lines):
    """The clients a port is closed to all but; None: it is open. Learned ones make it one the agent did not close: "learned"."""
    if "switchport port-security" not in lines:
        return None
    listed = {m[1].lower() for m in map(re.compile(r"switchport port-security mac-address (\S+ vlan \d+)").fullmatch, lines) if m}
    return frozenset(listed if "switchport port-security dynamic 0" in lines else {*listed, "learned"})


def dotted(mac):
    return ".".join(mac.replace(":", "")[n:n + 4] for n in (0, 4, 8))


def mirroring(lines):
    """The plan.State of the mirror, None when it is one the agent cannot have made."""
    ends, on = {}, not lines
    for line in lines:
        if m := re.fullmatch(rf"{plan.SESSION} (source|destination) interface ({PORT})(?: both)?", line):
            if m[1] in ends:
                return None
            ends[m[1]] = m[2]
        elif line == f"{plan.SESSION} mode":
            on = True
        else:
            return None
    return plan.State(plan.MIRROR, enabled=on, source=ends.get("source", ""), probe=ends.get("destination", ""))


def storms(text, lines):
    """{port: storm control}: whether it is on is in the table, and whether by rate only in the running config."""
    out = {}
    for p, r in table(text).items():
        on, rates = set(), dict(re.findall(r"^storm-control (\w+) rate (\d+)(?: pps)?$", "\n".join(lines.get(p, ())), re.M | re.I))
        for kind, name in portcfg.STORM.items():
            level = re.match(r"\d+", r.get(f"{kind.capitalize()} Level", ""))
            if r.get(f"{kind.capitalize()} Mode") == "Enable" and (name in rates or level):
                on.add(f"{name} rate {rates[name]}" if name in rates else f"{name} level {level[0]}")
        out[p] = frozenset(on)
    return out


def vlans(text):
    found = frozenset(int(m) for m in re.findall(r"^(\d+)\s+\S", text, re.M))
    return found or None


def switchport(text):
    """{port: {what: said}} from `show interfaces switchport`."""
    out = {}
    for block in re.split(r"^Port: *", text, flags=re.M)[1:]:
        said, last = {}, None
        for line in block.splitlines()[1:]:
            what, sep, rest = line.partition(":")
            if sep:
                last = what.strip()
                said[last] = rest.strip()
            elif last and line.strip():      # a long list of VLANs goes on in the next line
                said[last] += line.strip()
        if any(v.endswith(",") for v in said.values()):      # cut short: what is missing would be taken off the port
            raise CliError(f"{SWITCHPORT}: a list of VLANs has no end")
        out[block.split(None, 1)[0]] = said
    return out


def unlisted(port, lines):
    """Whether a port is held to a speed that the running config leaves out, as it is the default."""
    return port.get("fixed", False) and not any(x.startswith("speed ") for x in lines)


def states(said, found, named, poe, lines, storm, inside):
    """{port or port-channel: plan.State}. `inside` {port-channel: its ports}, as the switch lists them."""
    out, member = {}, {p: lag for lag, ports_ in inside.items() for p in ports_}
    for p, s in said.items():
        mine = lines.get(p, ())
        i = {"enabled": "shutdown" not in mine} if p.startswith("Po") else found.get(p)
        if i is None:
            continue
        def one(pattern):
            return next((m[1] for m in map(re.compile(pattern, re.I).fullmatch, mine) if m), "")
        mode, every = s.get("VLAN Membership Mode", "").removesuffix(" Mode").lower(), s.get("Trunking Mode VLANs Enabled", "")
        def number(what):
            m = re.match(r"\d+", s.get(what, ""))
            return int(m[0]) if m else 0
        if s.get("Trunking Mode Native VLAN Tagging", "Disabled") != "Disabled":
            mode += " with a tagged native VLAN"
        out[p] = plan.State(mode, number("Access Mode VLAN"), number("Trunking Mode Native VLAN"),
                            portcfg.ALL if every.lower() == "all" else ids(every), i["enabled"], named.get(p, ""),
                            poe.get(p, {}).get("mode", "").replace("static", ""), member.get(p, ""),
                            p in member and not one(r"channel-group (\d+) mode active"), one(r"switchport protected (\d)"),
                            storm.get(p, frozenset()), one(r"speed (.+)") or plan.FIXED * unlisted(i, mine), int(one(r"traffic-shape (\d+)(?: kbps)?") or 0),
                            "keepalive" in mine, clients(mine), "ip dhcp snooping trust" in mine, filters=attached(mine),
                            voice=int(one(r"switchport voice vlan (\d+)") or 0), med="no lldp med" not in mine, auth=logins(mine),
                            policy=one(r"service-policy in (\S+)"), stp="spanning-tree disable" not in mine,
                            edge="enabled" if "spanning-tree portfast" in mine else "disabled" if "no spanning-tree auto-portfast" in mine else "auto")
    return out


def config(mapped, now, known, poe, features, uplink=None):
    """The switch's settings as a portcfg.Config. What is not in `features` is left out: it is not the agent's."""
    out, mirror, whole = {}, now.get(plan.MIRROR, plan.State(plan.MIRROR)), now.get(plan.WHOLE, plan.State(plan.WHOLE))
    trees = "stp" in features and whole.priority is not None
    for idx, p in enumerate(mapped, start=1):
        s = now.get(p)
        if s is None:
            out[idx] = portcfg.Port(odd="not found on the switch")
            continue
        c = now.get(s.lag, s)           # in a port-channel, its VLANs count
        odd = "" if c.mode in ("access", "trunk") else f"in {c.mode or 'an unknown'} mode"
        if s.lag and (s.static or "lacp" not in features):
            odd = f"in {s.lag}" + " without LACP" * s.static
        native, tagged = c.access, frozenset({c.voice} if c.voice and "lldp-med" in features else ())
        if c.mode != "access":
            carried = (known or frozenset()) if c.allowed == portcfg.ALL else c.allowed & known if known else c.allowed
            native, tagged = c.native if c.native in carried else None, carried - {c.native}
        held = next((mbps for mbps, word in plan.SPEEDS.get(p[:2], {}).items() if s.speed in (word, str(mbps))), None)
        out[idx] = portcfg.Port(enabled=s.enabled, name=portcfg.clean_name(s.name), native=native, tagged=tagged, odd=odd,
                                poe=s.poe != "never" if poe and s.poe else None, lag=int(s.lag[2:]) if s.lag and not odd else None,
                                isolated=bool(s.protected) and "isolation" in features, storm=s.storm if "storm-control" in features else None,
                                speed=(held, True) if held and "port-speed" in features else None,
                                egress=s.shape if "egress-rate-limit" in features else 0,
                                mirror=mapped.index(mirror.source) + 1 if "mirror" in features and mirror.enabled and mirror.probe == p
                                and mirror.source in mapped else None,
                                stp=c.stp or not trees, edge=c.edge if trees else "auto", guard=trees and whole.guard and c.edge == "enabled",
                                loop=s.loop and "loop-protection" in features, secure=s.secure if "port-security" in features else None)
    extra = {plan.SNOOPING + portcfg.ranges(whole.snooped)} if whole.snooped and "dhcp-snooping" in features else set()
    if extra and uplink and (s := now.get(mapped[uplink - 1])) and not now.get(s.lag, s).trust:
        extra.add("DHCP servers behind the uplink are not trusted")
    return portcfg.Config(out, known, stp=whole.tree or not trees, priority=whole.priority if trees else None, extra=frozenset(extra | plan.filtered(now) | plan.more(now, features)))


class DellOs6Backend(CliWriteBackend):
    label, docs = "dellos6", "docs/dellos6.md"
    cli = Cli
    features = CliWriteBackend.features | {"lacp", "isolation", "storm-control", "storm-control-percent", "port-speed", "egress-rate-limit", "mirror",
                                           "loop-protection", "port-security", "dhcp-snooping", "acl-ip", "lldp-med", "jumbo", "dot1x",
                                           "qos-profile", "igmp-snooping", "igmp-snooping-advanced", "acl-mac", "l3-routing"} | STP
    optional = features - CliWriteBackend.features - STP
    prefix, writer, plan, save_command = "DELLOS6", Writer, plan, "copy running-config startup-config"

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("DELLOS6_PORTS", "auto")
        super().__init__(state_dir, mac, os.environ["DELLOS6_HOST"], [] if spec == "auto" else portcfg.expand_ports(spec),
                         os.environ.get("DELLOS6_UPLINK"), os.environ.get("DELLOS6_REPIN"), "DELLOS6_REPIN",
                         (int(os.environ.get("DELLOS6_PORT", "22")), os.environ["DELLOS6_USER"], os.environ["DELLOS6_PW"], os.environ.get("DELLOS6_ENABLE_PW", "")),
                         read_only=os.environ.get("DELLOS6_READ_ONLY", "0"), apply=os.environ.get("DELLOS6_APPLY", "0"),
                         protect=os.environ.get("DELLOS6_PROTECT", ""), save=os.environ.get("DELLOS6_SAVE", "1"))
        self.poe, self._poe, self._budget = os.environ.get("DELLOS6_POE", "0") == "1", {}, 0
        self.allow_reboot = os.environ.get("DELLOS6_ALLOW_REBOOT", "0") == "1" and self.apply_enabled
        if os.environ.get("DELLOS6_STP", "0") != "1":
            self.features -= STP
        self._keys, self._by_hand = {}, frozenset()         # every RADIUS key seen since the start; servers and login lines that are not the agent's
        self._channel = {}                  # {UniFi's aggregation: port-channel}
        self._silent = frozenset()          # the ports UniFi has no settings for
        self._fixed = set()                 # SFP+ ports at the switch's default, which is a speed and no negotiation
        self._l3_by_hand = frozenset()      # what is routed, and is not the agent's
        self._ids, self._offered = frozenset(), False       # the VLANs of the switch, and whether hold_if_new() was asked
        self.blocklist = blocklist.Blocklist(state_dir)
        if not self.read_only:
            self.limits.update(max_aggregate_sessions=8, max_mirror_sessions=1, max_custom_ip_acls=cisco_acl.MAX_RULES,
                               max_custom_mac_acls=cisco_acl.MAX_RULES, max_l3_intf=32, max_static_routes=64,
                               max_qos_profiles=8, max_class_maps=64)

    @property
    def offers(self):
        return self.features | ({"poe"} if self.poe else set())

    def _reconcile(self, drift=False):
        if not self.read_only and not self._offered:    # not in __init__: DEVICE_FEATURES_OFF comes after that
            self._offered = True
            self.hold_if_new({"device-ssh"})
        return super()._reconcile(drift)

    def differences(self, want, live):
        """UniFi's defaults must not take anything away while they are held, also not on a port that is off."""
        return [(w, t, harmless and t.startswith(("VLANs ", "tagged VLANs ", "native ", "name "))) for w, t, harmless in super().differences(want, live)]

    def _map(self, found):
        """The port map of "auto", made once and logged so it can be checked."""
        if not self.ports:
            self.ports = list(found)
            log.info("dellos6: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))
        self._check_map()

    def read_state(self):
        a = self._get(STATE + (LAGS,) + (POWER,) * self.poe + (LLDP,), STATE[:1])   # LLDP last: clishell._ask
        found, named = ports(a[STATUS], a[ADMIN]), names(a[NAMES])
        self._map(found)
        if self.poe:
            drawn, self._budget = power(a[POWER])
            self._poe = {i: drawn[p] for i, p in enumerate(self.ports, start=1) if p in drawn}
        shown = {}
        for lag, members in lags(a[LAGS]).items():
            here = [p for p in members if p in self.ports and p in found]
            if here:
                shown[lag] = next((p for p in here if found[p]["up"]), here[0])
        seen, count, trees, out = macs(a[MACS], shown), counters(a[COUNTERS]), table(a[TREE]), []
        for idx, p in enumerate(self.ports, start=1):
            i, t = found.get(p), trees.get(p, {})
            if i is None:
                out.append(polled.row(idx, p, False, 0, False, enable=False))
                continue
            cost = t.get("Cost", "")
            out.append(polled.row(idx, named.get(p) or p, i["up"], i["speed"] or SPEED.get(p[:2], 0), i["fast"], i["full"], i["enabled"],
                                  seen.get(p, []), count.get(p),
                                  **polled.stp_fields(ROLES.get(t.get("Role")), STATES.get(t.get("Sts")), int(cost) if cost.isdigit() else 0,
                                                      self._now.get(p, plan.State()).edge == "enabled", i["up"] and t.get("Sts") in STATES)))
        said = [re.search(rf"^{what}\.+ *(.+)$", a[VERSION], re.M) for what in ("System Model ID", "Image File")]
        self._hardware = tuple(m[1].strip() if m else "" for m in said)
        up = uptime(a[SYSTEM])
        return out, {} if up is None else {"uptime": up}, neighbours(a[LLDP], self.ports), {}

    def read_config(self):
        a = self._get(CONFIG + (POWER,) * self.poe, CONFIG)
        found = ports(a[STATUS], a[ADMIN])
        self._map(found)
        lines, mirror, whole = settings(a[RUNNING])
        if not lines:
            raise CliError(f"{RUNNING}: no ports in the answer")
        self._now = states(switchport(a[SWITCHPORT]), found, names(a[NAMES]), power(a.get(POWER, ""))[0], lines, storms(a[STORM], lines),
                           lags(a[LAGS]))
        self._fixed = {p for p, i in found.items() if unlisted(i, lines.get(p, ()))}
        if copied := mirroring(mirror):
            self._now[plan.MIRROR] = copied
        servers_ = {x.split()[-1] for x in lines if x.startswith("radius server auth ")}
        known = self._note.get("radius", {})
        if "goal" not in self._note and known.keys() - servers_:       # gone: one that comes back is somebody else's
            known = {ip: x for ip, x in known.items() if ip in servers_}
            self._write_note(radius=known)
        self._now[plan.WHOLE] = switchwide(whole, lines)._replace(radius=servers(lines, known, self._digests()))
        self._by_hand = frozenset(servers_ - known.keys()) | (known_logins(whole) if not self._now[plan.WHOLE].auth else frozenset())
        self._up = {i for i, p in enumerate(self.ports, start=1) if p in found and found[p]["up"]}
        self._ids = vlans(a[VLANS]) or frozenset()
        l3, mine = dellos6_l3.said(lines, whole), set(self._note.get("l3", ()))
        if "goal" not in self._note and mine - l3:                     # as with the servers
            mine &= l3
            self._write_note(l3=sorted(mine))
        self._l3_by_hand = l3 - mine
        self._now[plan.WHOLE] = self._now[plan.WHOLE]._replace(l3=l3 & mine, igmp=snooping(whole, self._ids))
        return config(self.ports, self._now, vlans(a[VLANS]), self.poe, self.features, self.uplink)

    def fit(self, want, notes):
        """What the agent leaves alone, or the switch cannot do, replaced by what it has."""
        kv = dict(line.strip().split("=", 1) for line in (self._cfg or "").split("\n") if "=" in line)
        here = [i for i, p in enumerate(self.ports, start=1) if p in self._now and self._now[p].poe and f"switch.port.{i}.poe" in kv]
        modes, out, groups = backend.poe_modes(kv, here), {}, {}
        storm = portcfg.asked_storm(self._cfg, len(self.ports), RATE_MAX, notes) if "storm-control" in self.features else {}
        named = {int(n) for n in re.findall(r"^\s*switch\.(?:vlan\.\d+\.)?port\.(\d+)\.", self._cfg or "", re.M)}
        self._silent = frozenset(want.ports) - named if named else frozenset()      # portcfg.left_alone() gave these what the switch has
        for i, p in want.ports.items():
            if p.lag and i not in self._silent:
                groups.setdefault(p.lag, []).append(self.ports[i - 1])
        channel = self._channel = plan.assign(groups, self._now)
        up = self._now.get(self.ports[self.uplink - 1]) if self.uplink else None
        for i, p in want.ports.items():
            s = self._now.get(self.ports[i - 1])
            if s and i not in self._silent:
                name, has = re.sub(r"[!|]", "", p.name or "")[:NAME_MAX].strip(), portcfg.clean_name(s.name)
                if s.name and name and name != has and not Writer.allowed.fullmatch(f'description "{s.name}"'):
                    if p.name != s.name:
                        notes.append(f"port {i}: its description is NOT changed, as the agent could not type the old one back: change it on the switch")
                    name = has
                p = p._replace(name=name if name and (i, name) not in self._cut_names else has,
                               lag=int(channel[p.lag][2:]) if p.lag in channel else NO_CHANNEL + p.lag if p.lag else None,
                               storm=storm.get(i, frozenset()) if "storm-control" in self.features else None,
                               poe=None if not self.poe or not s.poe else modes[i] != "off" if i in modes else s.poe != "never")
                if p.lag and f"Po{p.lag}" != s.lag:
                    notes.append(f"port {i}: WARNING: its link goes down unless the other end has a link aggregation with LACP too")
                if i == self.uplink:        # what UniFi does not know stays, or a network that is deleted would hold up everything
                    c = self._now.get(s.lag, s)
                    carried = self._ids if c.allowed == portcfg.ALL else c.allowed & self._ids
                    p = p._replace(tagged=p.tagged | (carried - want.vlans - {c.native} if c.mode == "trunk" else frozenset()))
                p = p._replace(secure=self._clients(i, p, kv, notes))
                p = self._limits(i, p, s, bool(up) and (s is up or bool(s.lag) and s.lag == up.lag), notes)
            out[i] = p
        snooped = portcfg.ranges(want.vlans | self._ids)
        extra = {plan.SNOOPING + snooped} if kv.get("switch.dhcp_snoop.status") == "enabled" and self.uplink \
            and "dhcp-snooping" in self.features else set()
        stp, priority = self._trees(want, out, notes)
        return want._replace(ports=out, stp=stp, priority=priority, extra=frozenset(extra | self._filters(kv, out, notes) | self._more(kv, out, notes)))

    def _trees(self, want, out, notes):
        """(spanning tree on, bridge priority) of the switch, with its part of each port in `out`. The uplink keeps its own."""
        whole = self._now[plan.WHOLE]
        if "stp" not in self.features or whole.priority is None:
            if "stp" in self.features:
                notes.append("spanning tree is in a mode the agent does not set, so it stays as it is")
            out.update({i: p._replace(stp=True, edge="auto", guard=False) for i, p in out.items()})
            return True, None
        kept, up = self._kept(out), self._now.get(self.ports[self.uplink - 1]) if self.uplink else None
        for i, p in out.items():
            if s := self._now.get(self.ports[i - 1]):
                own = self._now.get(f"Po{p.lag}" if p.lag else s.lag, s)
                if up and (s is up or s.lag and s.lag == up.lag):
                    if (p.stp, p.edge) != (own.stp, own.edge):
                        notes.append(f"port {i}: spanning tree is NOT changed, as this is the uplink: set it on the switch")
                    p = p._replace(stp=own.stp, edge=own.edge)
                elif not p.stp:         # UniFi says nothing about the edge of such a port
                    p = p._replace(edge=own.edge)
                    if own.stp:
                        notes.append(f"port {i}: WARNING: spanning tree goes off there, so nothing stops a loop through it")
                elif {p.edge, own.edge} == {"auto", "disabled"} and (self.first.held or i in kept):
                    p = p._replace(edge=own.edge)       # UniFi moves a port between these two by itself, by what it sees behind it
                out[i] = p
        edges = {i for i, p in out.items() if p.edge == "enabled"}
        guard = any(out[i].guard for i in edges) if edges else whole.guard
        if guard and not whole.guard and (own := sorted(edges & {self.uplink, *self._silent})):
            notes.append(f"BPDU guard is NOT switched on: it could shut ports {own}, edge ports that the agent leaves alone")
            guard = False
        if other := sorted(i for i, p in out.items() if i != self.uplink and p.guard != (guard and i in edges)):
            notes.append(f"BPDU guard is {'on' if guard else 'off'} for every edge port at once and for no other, whatever UniFi says of ports {other}")
        out.update({i: p._replace(guard=guard and i in edges) for i, p in out.items()})
        if whole.tree and not want.stp:
            notes.append("spanning tree is NOT switched off for the whole switch")
        return whole.tree or want.stp, whole.priority if want.priority is None else want.priority

    def _radius(self):
        """{address: (port, key)} of the RADIUS servers in UniFi's config, None when one cannot be set."""
        kv = dict(line.strip().split("=", 1) for line in (self._cfg or "").split("\n") if "=" in line)
        out = {}
        for s in (cisco_dot1x.parse(kv) or {"servers": ()})["servers"]:
            port = s.get("port", "1812")
            if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", s.get("ip", "")) or not re.fullmatch(r"\d{1,5}", port) \
                    or not re.fullmatch(r"[\x20-\x7e]{1,128}", s.get("secret", "")) or set(s["secret"]) & set('"\\?!'):
                return None
            out[s["ip"]] = port, s["secret"]
        return out

    def _digests(self):
        return {ip: hashlib.sha256(key.encode()).hexdigest() for ip, (_, key) in (self._radius() or {}).items()}

    def _learn_keys(self):
        self._keys.update({ip: key for ip, (_, key) in (self._radius() or {}).items()})

    def _readable(self, states):
        """A RADIUS server that is gone and whose key nobody knows any more does not come back, nor does 802.1X without it."""
        # A journal of an earlier version has no speed for a port at the default.
        states = {p: s._replace(speed=plan.FIXED) if p in self._fixed and not s.speed else s for p, s in states.items()}
        self._learn_keys()
        whole = states.get(plan.WHOLE)
        gone = {x for x in (whole.radius if whole else ()) if x.partition(":")[0] not in self._keys.keys() | {
            y.partition(":")[0] for y in self._now[plan.WHOLE].radius}}
        return {**states, plan.WHOLE: whole._replace(radius=whole.radius - gone, auth=frozenset())} if gone else states

    def _send(self, commands, timeout=clishell.TIMEOUT, lenient=False):
        """The keys are handed to the session alone; the journal has a digest of each, to see that one changed."""
        if new := plan.load(self._note.get("goal", {})).get(plan.WHOLE, plan.State()).l3:      # from here on these are the agent's
            self._write_note(l3=sorted(new | set(self._note.get("l3", ()))))
        given = {c.removeprefix("key of ") for c in commands if c.startswith("key of ")}
        self._learn_keys()
        if lost := given - self._keys.keys():       # taking a change back after a restart of the agent
            log.info("WARNING: the key of RADIUS server %s is in UniFi's config no more, so 802.1X stays off", ", ".join(sorted(lost)))
            commands = [c for c in commands if c not in plan.STARTS and c.removeprefix("key of ") not in lost]
        if given:
            self._write_note(radius={**self._note.get("radius", {}), **{ip: self._digests().get(ip, "") for ip in given}})
        up = self.ports[self.uplink - 1] if self.uplink and self.ports else None      # no map yet: only PoE is given back then
        lag = self._now[up].lag if up in self._now else ""
        self.writer = type("Writer", (Writer,), {"keys": self._keys, "uplinks": tuple(
            p for p, s in self._now.items() if p == up or lag and s.lag == lag)})
        return super()._send(commands, timeout, lenient)

    def _more(self, kv, wanted, notes):
        """Jumbo frames, voice VLANs, LLDP-MED, QoS profiles and 802.1X, in the words of plan.more()."""
        has, held = plan.more(self._now, self.features), self.first.held
        def as_is(*starts):
            return {x for x in has if x.startswith(starts)}
        kept = self._kept(wanted)
        mine = {i: self.ports[i - 1] for i in wanted if i not in kept and self.ports[i - 1] in self._now}
        out = {plan.JUMBO} if "jumbo" in self.features and kv.get("switch.jumboframes") == "enabled" else set()
        if "lldp-med" in self.features:
            out |= {plan.NO_MED + p for i, p in mine.items() if kv.get(f"switch.port.{i}.lldpmed.opmode") == "disabled"}
            out |= {x for x in as_is(plan.NO_MED) if x.removeprefix(plan.NO_MED) not in mine.values()}
            voice = self._voice(kv, wanted, mine, notes)
            out |= voice & has if held else voice           # held: what is missing comes once the ports are known to match
            out |= {x for x in as_is(plan.VOICE) if x.rpartition(" on ")[2] not in mine.values()}
        for feature, asked, starts in (("igmp-snooping", self._igmp, (plan.IGMP,)), ("l3-routing", self._l3, (plan.L3,)), ("qos-profile", self._qos, (plan.QOS,)), ("dot1x", self._logins, (plan.LOGIN, plan.LOGIN_BY, plan.LOGIN_ON))):
            if feature in self.features:
                try:
                    words = asked(kv, wanted, mine, notes)
                except ValueError as exc:
                    notes.append(f"{exc}: the switch keeps what it has")
                    words = as_is(*starts)
                out |= words & has if held else words
        return out

    def _igmp(self, kv, wanted, mine, notes):
        """IGMP snooping per VLAN. UniFi says nothing of a VLAN without it. The timers and MLD snooping stay as they are."""
        has = self._now[plan.WHOLE].igmp
        if has is None:
            raise ValueError("IGMP snooping is off for the whole switch, which the agent does not change")
        index = {int(m[1]): {"id": v} for k, v in kv.items() if (m := re.fullmatch(r"switch\.vlan\.(\d+)\.id", k)) and v.isdigit()}
        said, out = cisco_multicast.parse(kv, index)["vlans"], set()
        for v in sorted({int(i["id"]) for i in index.values()}):
            i, old = said.get(v, {}), {x for x in has if x.startswith(f"{v} ")}
            address = {x for x in old if " address " in x}
            if i.get("igmp_snooping") != "true":
                out |= address              # it does nothing now
                continue
            out.add(str(v))
            if "igmp-snooping-advanced" in self.features:
                out |= {f"{v} fast"} if i.get("igmp_fastleave") == "true" else set()
                for port in i.get("mroute_port", {}).values():
                    if port in wanted:
                        out.add(f"{v} router " + (f"Po{wanted[port].lag}" if wanted[port].lag else self.ports[port - 1]))
                for lag in i.get("mroute_lag", {}).values():
                    if lag in self._channel:
                        out.add(f"{v} router {self._channel[lag]}")
                    else:
                        notes.append(f"VLAN {v}: the multicast router on link aggregation {lag} is NOT set, as it is not on the switch")
                given = i.get("igmp_querier", "")
                if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", given):
                    address = {f"{v} address {given}"}
            else:
                out |= {x for x in old if x.split()[1] in ("fast", "router")}
            out |= address | ({f"{v} querier"} if i.get("igmp_querier_status") == "true" else set())
        known = {str(i["id"]) for i in index.values()}
        out |= {x for x in has if x != "querier" and x.split()[0] not in known}
        return {plan.IGMP + x for x in out}

    def _l3(self, kv, wanted, mine, notes):
        vids = {int(v) for k, v in kv.items() if re.fullmatch(r"switch\.vlan\.\d+\.id", k) and v.isdigit()}
        up, blocks = wanted.get(self.uplink), {x for x in self._now[plan.WHOLE].l3 if ": " not in x}
        for x in sorted(x for x in self._l3_by_hand if x.partition(": ")[0] in blocks):
            notes.append(f"WARNING: \"{x}\" was added by hand to what the agent made, and goes when that changes in UniFi")
        return {plan.L3 + x for x in dellos6_l3.asked(kv, self._l3_by_hand, vids, up.tagged if up else (), notes)}

    def _kept(self, wanted):
        """The uplink, the protected ports, those UniFi has no settings for, and what shares a port-channel with one of them."""
        own = {i for i in {self.uplink, *self.protect, *self._silent} if i in wanted}
        lags = {wanted[i].lag for i in own} - {None}
        return own | {i for i, p in wanted.items() if p.lag in lags}

    def _voice(self, kv, wanted, mine, notes):
        """The switch has a voice VLAN only on access ports, and not one that is the untagged VLAN of any port (CLI guide)."""
        out, natives = set(), {p.native for p in wanted.values()} | {s.access if s.mode == "access" else s.native for p, s in self._now.items()
                                                                     if p not in (*self.ports, plan.MIRROR, plan.WHOLE) and not s.lag}
        for k, v in kv.items():
            m = cisco_edgeport.VOICE_RE.fullmatch(k)
            if not m or v != "enabled" or not (vid := kv.get(f"switch.vlan.{m[1]}.id", "")).isdigit():
                continue
            i, vid = int(m[2]), int(vid)
            p = wanted.get(i)
            why = "it is the uplink or in DELLOS6_PROTECT" if i not in mine else "it is in a link aggregation" if p.lag else \
                "it takes only some clients" if p.secure is not None else "it is not its only tagged VLAN" if p.tagged != {vid} else \
                "it is the untagged VLAN of a port" if vid in natives else ""
            if why:
                notes.append(f"port {i}: voice VLAN {vid} is tagged, but phones are not told: {why}")
            else:
                out.add(f"{plan.VOICE}{vid} on {mine[i]}")
        return out

    def _qos(self, kv, wanted, mine, notes):
        said, out = {}, set()
        if kv.get("switch.qos.status") != "true":
            return out
        for k, v in kv.items():
            if m := re.fullmatch(r"switch\.qos\.(\d+)\.policy\.(\d+)\.(match|mark)\.(\w+)", k):
                if m[4] not in (MATCH if m[3] == "match" else MARK) or not v.isdigit():
                    raise ValueError(f"QoS profile {m[1]}: {m[3]} {m[4]} {v} is not something the switch can do")
                said.setdefault(m[1], {}).setdefault(int(m[2]), {"match": [], "mark": []})[m[3]].append(
                    f"assign-queue {min(int(v), 6)}" if m[4] == "queue" else qos_line(f"{MATCH[m[4]] if m[3] == 'match' else MARK[m[4]]} {v}"))
        for i, p in mine.items():
            number = kv.get(f"switch.port.{i}.qos")
            name = f"Po{wanted[i].lag}" if wanted[i].lag else p
            if number not in said or name not in self._now:
                continue
            if (own := self._now[name].policy) and not own.startswith(plan.POLICY):
                notes.append(f"port {i} has a policy of its own ({own}): UniFi's QoS profile is NOT applied there")
                continue
            if any(not x["match"] or not x["mark"] for x in said[number].values()):
                raise ValueError(f"QoS profile {number}: a policy without a match or a queue")
            out.add(f"{plan.QOS}{plan.POLICY}{number}{plan.QOS_ON}{name}")
            out |= {f"{plan.QOS}{plan.POLICY}{number} {k} {'; '.join(sorted(x['match']))} -> {'; '.join(sorted(x['mark']))}" for k, x in said[number].items()}
        return out

    def _logins(self, kv, wanted, mine, notes):
        """802.1X. A port that UniFi does not name, the uplink and the protected ones are told not to ask."""
        d = cisco_dot1x.parse(kv)
        if not d or not d["enabled"]:
            return set()
        if not (radius := self._radius()):
            raise ValueError("802.1X needs a RADIUS server with an IPv4 address and a key without quotes, ? or !")
        if not self.uplink:
            raise ValueError("802.1X needs DELLOS6_UPLINK")
        if by_hand := self._by_hand & {*radius, plan.AUTHZ, plan.LOGINS[2]}:
            raise ValueError(f"802.1X would take over what is set by hand ({', '.join(sorted(by_hand))}), so take that off the switch first")
        on, out = set(plan.LOGINS) - ({plan.AUTHZ} if not d["dynvlan"] else set()), {f"{plan.LOGIN_BY}{ip}:{port}" for ip, (port, _) in radius.items()}
        if d["guest_vlan"]:
            notes.append("802.1X: the VLAN for clients that fail is NOT set")
        for i in wanted:
            mode = kv.get(f"switch.port.{i}.dot1x.mode", "force_authorized")
            if mode == "force_authorized":
                continue
            if i not in mine or wanted[i].lag or wanted[i].mirror or mode not in AUTH or mode == "mac_based" and wanted[i].tagged:      # that needs an access port
                notes.append(f"port {i}: 802.1X is NOT set there ({'the uplink, or in DELLOS6_PROTECT' if i not in mine else mode}): it stays open")
            else:
                out.add(plan.login(mine[i], AUTH[mode]))
        return out | {plan.LOGIN + x for x in on}

    def _filters(self, kv, wanted, notes):
        """The access lists for UniFi's IP rules and blocked clients, on every port but the uplink's and the protected ones."""
        has, whole = plan.filtered(self._now), self._now[plan.WHOLE]
        rules = cisco_acl.parse(kv)["ip"] if "acl-ip" in self.features else []
        by_mac = cisco_acl.parse(kv)["mac"] if "acl-mac" in self.features else []
        blocked = [dotted(m) for m in self.blocklist.macs]
        if self.first.held or not rules and not by_mac and not blocked and self.blocklist.known:
            return has if self.first.held else set()        # held: they come once the ports are known to match
        if not self.blocklist.known:                        # UniFi has not said yet who is blocked
            blocked = [x[4] for x in sorted((x.split() for x in has if x.startswith(f"{plan.FILTER}{plan.BLOCKED} ")), key=lambda x: int(x[2]))]
        try:
            said = list(dict.fromkeys(rule(cisco_acl.entry(r)) for r in rules))
            macs = mac_lists(by_mac, notes)
        except (KeyError, ValueError) as exc:
            notes.append(f"an ACL rule cannot be set ({exc}): the rules on the switch stay as they are")
            return has
        if said and re.fullmatch(r"\d+(?:\.\d+){3}", self.host):      # no rule may lock the agent out
            said.insert(0, f"permit tcp any {self.host} 0.0.0.0 eq {self.port}")
        count = len(said) + sum(map(len, macs.values()))
        if count + len(blocked) >= MAX_RULES or whole.filters:
            notes.append("access lists of the whole switch are set by hand" if whole.filters else
                         f"{count} ACL entries and {len(blocked)} blocked clients are more than the {MAX_RULES - 1} that fit"
                         + ": the rules on the switch stay as they are")
            return has
        kept, on, own = self._kept(wanted), set(), {}
        for i, p in wanted.items():
            name = f"Po{p.lag}" if p.lag else self.ports[i - 1]
            if i in kept or name not in self._now:
                continue
            if self._now[name].filters - plan.ours(self._now[name].filters):
                notes.append(f"port {i} has an access list of its own: UniFi's rules and blocked clients are NOT applied there")
            else:
                on.add(name)
                by = plan.MACS + (f"-{p.native}" if not p.tagged else "")
                if by in macs:
                    own[name] = by
                if p.tagged and f"{plan.MACS}-{p.native}" in macs:
                    notes.append(f"port {i} has tagged VLANs too, so the MAC rules of its untagged VLAN {p.native} do NOT work there")
        return plan.filters(blocked, said, on, {n: r for n, r in macs.items() if n in own.values()}, own)

    def blocked_sta(self, text, apply=True):
        if self.blocklist.replace(text) and apply:
            self._blocked_changed()

    def block_client(self, mac, on):
        if self.blocklist.block(mac, on):
            self._blocked_changed()

    def _blocked_changed(self):
        if self._cfg and not self.first.held:
            self._reconcile()

    def _clients(self, i, p, kv, notes):
        """The clients port i takes, each in every VLAN of the port, or None for any."""
        if "learned" in ((own := self._now[self.ports[i - 1]].secure) or ()) and "port-security" in self.features:
            notes.append(f"port {i} learns its clients (port security set by hand): left as it is")
            return own
        if "port-security" not in self.features or kv.get(f"switch.port.{i}.port-security") != "enabled" or not p.enabled:
            return None
        said = " ".join(v for k, v in kv.items() if re.fullmatch(rf"switch\.port\.{i}\.port-security\.mac\.\d+", k))
        macs, wrong = blocklist.parse(said)
        if wrong or not macs:
            notes.append(f"port {i}: port security with {'an address that is none' if wrong else 'no address'}: NOT set, the port takes any client")
            return None
        return frozenset(f"{dotted(m)} vlan {v}" for m in macs for v in {p.native, *p.tagged} - {None})

    def _plan(self, want, live):
        to, make = plan.goal(self.ports, want, live, self._now, self.uplink), want.vlans - live.vlans
        whole = to[plan.WHOLE]
        if "igmp-snooping" not in self.features and whole.igmp is not None:     # a new VLAN has it, and that is not the agent's to change
            to[plan.WHOLE] = whole._replace(igmp=whole.igmp | {str(v) for v in make})
        return to, make

    def _gone(self, live, was, sent, to, made):
        """Also the VLANs with a setting of the whole switch: it takes none for a VLAN that is not there."""
        out, whole = super()._gone(live, was, sent, to, made), was.get(plan.WHOLE)
        if live.vlans and whole and whole != sent.get(plan.WHOLE):
            need = {int(x.split()[0]) for x in whole.igmp or () if x != "querier"} | {
                int(m[1]) for x in whole.l3 if (m := re.match(r"interface vlan (\d+)", x))}
            out |= (need & set(self._note.get("vlans", ()))) - live.vlans - made
        return out

    def port_recovery(self, port):
        s = self._now.get(self.ports[port - 1]) if 0 < port <= len(self.ports) else None
        if not self.apply_enabled or not s or not s.enabled or "goal" in self._note:
            log.info("port-recovery port %d: not done: a dry run, the port is off in UniFi, or a change is not finished", port)
            return
        self._send(["configure", f"interface {self.ports[port - 1]}", "no shutdown", "exit", "exit"])
        log.info("port-recovery: port %d is on again", port)

    def _limits(self, i, p, s, lifeline, notes):
        """Port i with a speed and limits it can have. The uplink keeps its own: a wrong one cuts the agent off, and only once it is
        saved, so that a restart of the switch would not bring it back."""
        has = config([self.ports[i - 1]], {self.ports[i - 1]: s}, None, False, self.features).ports[1]
        # UniFi's auto is the switch's default. On an SFP+ port that may be a speed without negotiation, and with `speed auto` the link of
        # such a port did not renegotiate (N1124T-ON, #292). Which ports have it shows only while they are at it, so it is remembered.
        port, default = self.ports[i - 1], set(self._note.get("fixed_speed", ()))
        if port in self._fixed and port not in default:
            default.add(port)
            self._write_note(fixed_speed=sorted(default))
        back = p.speed is None and has.speed and port in default
        if back:
            p = p._replace(speed=(int(plan.FIXED), True))
        for field, words in (("speed", "a speed"), ("storm", "storm control"), ("egress", "an egress limit"), ("loop", "loop protection"), ("isolated", "port isolation")):
            if lifeline and getattr(p, field) != getattr(has, field):
                notes.append(f"port {i}: {words} is NOT changed, as this is the uplink and it could cut the agent off: set it on the switch")
                p = p._replace(**{field: getattr(has, field)})
        if p.speed and p.speed != has.speed:
            if p.speed[0] not in plan.SPEEDS.get(self.ports[i - 1][:2], ()) or not p.speed[1]:
                notes.append(f"port {i}: speed {p.speed[0]} Mbit/s {'full' if p.speed[1] else 'half'} duplex is not one this port has; left as it is")
                p = p._replace(speed=has.speed)
            elif not back:
                notes.append(f"port {i}: WARNING: held to {p.speed[0]} Mbit/s. The link goes down if the cable or the other end cannot do it")
        if 0 < p.egress < plan.SHAPE_MIN:
            notes.append(f"port {i}: egress limit {p.egress} kbit/s is set as {plan.SHAPE_MIN}, the least the switch has")
            p = p._replace(egress=plan.SHAPE_MIN)
        return p

    def clear_counters(self, port):
        if not self.apply_enabled:
            log.info("clear-counters: not done (a dry run)")
        elif port is None or 1 <= port <= len(self.ports):
            self._send(["clear counters" + (f" {self.ports[port - 1]}" if port else "")])
            log.info("clear-counters: %s", f"port {port}" if port else "every port")

    def cannot(self, want, live):
        return plan.refusals(self.ports, want, live, self._now, self.uplink, self._up, self._kept(want.ports))

    def not_saved(self, said):
        """It says "Configuration Saved!"; anything else, nothing too, is no confirmation."""
        return super().not_saved(said) or not re.search(r"\bsaved\b", said, re.I)

    def _unseen(self, now, goal, to):
        """A setting the switch took and lists in words the agent does not know reads as not there. It counts as sent, so that it goes."""
        def sent(s, g, b):
            # Its access lists: what the switch lists is right, but one it does not list may be on the port.
            words = {f: getattr(s, f) | {x for x in getattr(g, f) - getattr(b, f) if f == "l3" or x == "querier" or int(x.split()[0]) in self._ids}
                     for f in ("igmp", "l3") if None not in (getattr(s, f), getattr(g, f), getattr(b, f))}
            return s._replace(filters=s.filters | g.filters if s.filters == b.filters else s.filters, **words, **{f: getattr(g, f) for f in UNSEEN if getattr(s, f) == getattr(b, f) != getattr(g, f)})
        return {p: sent(s, goal[p], to[p]) if p in goal else s for p, s in now.items()}

    def _disturbed(self, before, goal):
        """A list or a policy whose rules change comes off its ports, though its name stays."""
        a, b = (x.get(plan.WHOLE, plan.State()) for x in (before, goal))
        return {p for p, s in before.items() if a.lists != b.lists and plan.ours(s.filters)
                or a.profiles != b.profiles and s.policy.startswith(plan.POLICY)}

    def _left_out(self, refused):
        """Without the list that allows the rest, or without its clients, a port would be closed to everybody."""
        return "access-group" if "access-group" in refused else "switchport port-security" \
            if refused.startswith("switchport port-security mac-address") else None

    def _failed(self):
        def rest(states):
            return {p: s._replace(filters=frozenset(), lists=frozenset()) for p, s in plan.load(states).items()}
        lists = rest(self._note["before"]) == rest(self._note["goal"])
        super()._failed()
        self._write_note(failed_keys=self._digests(), failed_lists=lists or None)

    def _failed_before(self, want, live):
        """A client that is blocked meanwhile is no reason to try a config again that failed, but another list is one if only that failed."""
        failed, name = self._note.get("failed") or "", plan.digest(want)
        if self._note.get("failed_keys", {}) != self._digests():        # a RADIUS key is in no digest
            return False
        return failed == name or not self._note.get("failed_lists") and failed.split("/")[0] == name.split("/")[0] and \
            not all(t.startswith((plan.FILTER, plan.FILTERED)) for _, t, _ in self.differences(want, live))

    def reboot(self, reply):
        if not self.allow_reboot or "goal" in self._note:
            log.info("restart requested: not done (%s)", "a change is not finished" if self.allow_reboot else "DELLOS6_ALLOW_REBOOT=0, or a dry run")
            return False
        self._send(["reload"])
        log.info("restart requested: %s is restarting, with the settings it saved last", self.host)
        return True

    def _back(self, before, now):
        return before       # `no description` clears a name

    # --- PoE (DELLOS6_POE) --------------------------------------------------------------------------------------------
    def poe_ports(self):
        return dict.fromkeys(self._poe, backend.POE_8023AF | backend.POE_8023AT)

    def poe_budget(self):
        return self._budget if self._poe else 0

    def poe_status(self):
        return {i: {"poe_mode": "off" if p["mode"] == "never" else "auto", "poe_enable": p["on"], "poe_good": p["on"],
                    "poe_class": p["class"], "poe_power": f"{p['watts']:.2f}"} for i, p in self._poe.items()}

    def _power(self, name, mode):
        self._send(["configure", f"interface {name}", f"power inline {mode}", "exit", "exit"])

    def power_cycle(self, port):
        name = self.ports[port - 1] if 0 < port <= len(self.ports) else None
        s = self._now.get(name)
        why = "a dry run, or a change is not finished" if not self.apply_enabled or self.first.held or "goal" in self._note else \
            "it is the uplink, or in DELLOS6_PROTECT" if port == self.uplink or port in self.protect else \
            "its PoE is not on auto" if not s or s.poe != "auto" else ""
        if why:
            log.info("power-cycle port %d: not done: %s", port, why)
            return
        self._write_note(power=name)        # first: a port must not stay without power because the agent stopped here
        self._power(name, "never")
        time.sleep(CYCLE)
        self._power_back()
        log.info("power-cycle port %d: power off for %d s", port, CYCLE)

    def _power_back(self):
        self._power(self._note["power"], "auto")
        self._write_note(power=None)

    def unsettled(self):
        if "power" in self._note:
            self._power_back()
        return super().unsettled()

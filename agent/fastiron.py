"""Backend for a Brocade or Ruckus ICX switch (FastIron) over its SSH command line (docs/fastiron.md).

  read    ports, traffic, clients, spanning-tree state, LLDP neighbours, PoE, with nothing but `show` commands (Cli)
  write   only with FASTIRON_APPLY=1 and on FastIron 08.0.95: VLANs, IGMP snooping, and of a port its name, on or off, PoE,
          spanning tree, loop protection and isolation (Writer; fastiron_plan.py makes the commands, cliwrite.py sends them, reads them back and saves or takes them back)

The parsers are pure functions of the command output, written from recorded output of FastIron 08.0.30 to 08.0.95.
"""

import logging
import os
import re
import time

import backend
import capabilities
import clishell
import fastiron_health as health
import fastiron_limits as limits
import fastiron_plan as plan
import pin
import polled
import portcfg
from cisco_lagmirror import annotate
from clishell import CliError, expand
from cliwrite import CliWriteBackend

log = logging.getLogger("dragoman.fastiron")

PORT = r"\d+(?:/\d+){0,2}"
STATES = {"FORWARDING": "forwarding", "FORWARD": "forwarding", "LEARNING": "learning", "LISTENING": "discarding", "BLOCKING": "discarding"}
UNITS = {"mbit": 1, "gbit": 1000}
STATE = ("show interfaces", "show interfaces brief", "show mac-address", "show version")
LOCAL = "show lldp local-info"
LLDP = "show lldp neighbors detail"
LAG = "show lag"
MEDIA = "show media"
MODULE_REFRESH = 300         # seconds between detail reads unless the media change
MODULE_TIMEOUT = 4           # seconds for the whole optional login, not per command
NAME_MAX = 64
INTERFACES = "show running-config interface"
CYCLE = 5                   # seconds without PoE in a Power Cycle
POE = "show inline power"            # only with FASTIRON_POE: UniFi shows no PoE without offering to change it


class Cli(clishell.Cli):
    allowed = re.compile(r"show [a-z0-9\-/ ]+|enable|skip-page-display")
    prompt = re.compile(r"(?:^|\n)([^\n]{1,120}?)([>#])[ \t]*$")
    pager = re.compile(clishell.LINE_START + r"--More--[^\n\r]*")
    refused = re.compile(r"^\s*(Invalid input|Error\b|Not authorized|Incomplete command|Ambiguous input|Unrecognized)", re.I | re.M)
    no_pager, enable_setting, docs = "skip-page-display", "FASTIRON_ENABLE_PW", "docs/fastiron.md"


class Writer(Cli):
    """The session that changes the switch. Its prompt also names the mode: "SSH@host(config-vlan-10)#"."""
    allowed = re.compile(r"skip-page-display|configure terminal|end|exit|enable|disable|(?:no )?vlan \d+|vlan \d+ by port"
                         r"|interface ethernet [\d/]+|(?:no )?(?:un)?tagged ethernet [\d/]+|no port-name"
                         r"|no speed-duplex|speed-duplex (?:10-(?:half|full)|100-(?:half|full)|1000-full|10g-full)"
                         r"|port-name (?:[^\x00-\x20\"\\?!|]{1,%d}|\"[^\x00-\x1f\"\\?!|]{1,%d}\")|write memory"
                         r"|(?:no )?(?:spanning-tree(?: 802-1w admin-edge-port)?|stp-bpdu-guard|loop-detection|protected-port|inline power)"
                         r"|spanning-tree 802-1w|spanning-tree (?:802-1w )?priority \d+|(?:no )?multicast (?:active|passive)"
                         r"|inline power(?: (?:priority|power-limit|power-by-class) \d+)+|clear statistics(?: ethernet [\d/]+)?"
                         % (NAME_MAX, NAME_MAX) + "|" + limits.ALLOWED)
    enters = re.compile(r"configure terminal|interface .*|vlan \d+(?: by port)?")

    def _prompt(self, text):
        m = self.prompt.search(text)
        return m if m and (self.host is None or m[1].strip() == self.host or m[1].startswith(self.host + "(config")) else None


def clean(text):
    return clishell.clean(text, Cli.pager)


# --- meaning --------------------------------------------------------------------------------------------------------

def mac(dotted):
    h = dotted.replace(".", "").lower()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


def _number(pattern, text):
    m = re.search(pattern, text)
    return int(m[1]) if m else None


def interfaces(text):
    """{port: what `show interfaces` says of it}, in the switch's order. The management port is no switch port."""
    out = {}
    # Every heading ends the block before it, a LAG's or the management port's too. A stacked unit's 10G ports are written
    # "  10GigabitEthernet 1/2/2 is up".
    blocks = re.split(r"^ {0,2}(\S[^\n]*?) is ([\w-]+)([^\n]*), line protocol is (\w+)[^\n]*$", text, flags=re.M)
    for heading, admin, why, line, body in zip(*[iter(blocks[1:])] * 5):
        m = re.fullmatch(rf"(\S*Ethernet) ?({PORT})", heading)
        if not m:
            continue
        kind, port = m.groups()
        speed = re.search(r"actual (\d+(?:\.\d+)?)([MG]bit)", body, re.I)
        name = re.search(r"^  Port name is (.*)$", body, re.M)
        state = re.search(r"port state is (\w+)", body)
        c = {"rx_packets": _number(r"(\d+) packets input", body), "rx_bytes": _number(r"packets input, (\d+) bytes", body),
             "tx_packets": _number(r"(\d+) packets output", body),
             "tx_bytes": _number(r"packets output, (\d+) bytes", body),
             "rx_broadcast": _number(r"Received (\d+) broadcasts", body),
             "rx_multicast": _number(r"Received \d+ broadcasts, (\d+) multicasts", body),
             "tx_broadcast": _number(r"Transmitted (\d+) broadcasts", body),
             "tx_multicast": _number(r"Transmitted \d+ broadcasts, (\d+) multicasts", body),
             "rx_errors": _number(r"(\d+) input errors", body), "tx_errors": _number(r"(\d+) output errors", body)}
        out[port] = {
            "enabled": admin != "disabled", "up": admin == "up" and line == "up",
            "speed": int(float(speed[1]) * UNITS[speed[2].lower()]) if speed else 0,
            "full": not re.search(r"actual hdx", body), "fast": bool(re.match(r"[1-9]\d+G", kind)),
            "kind": kind, "auto": bool(re.search(r"Configured speed auto\b", body, re.I)),
            "name": name[1].strip() if name else "", "state": state[1].upper() if state else "",
            "guard": "BPDU guard is Enabled" in body, "stp": "STP configured to OFF" not in body,
            "error": why.strip(" ()") or "unknown" if admin == "ERR-DISABLED" else "",
            "stacking": "Stacking Port" in body, "counters": {k: v for k, v in c.items() if v is not None}}
    if not out:
        raise CliError("show interfaces: no ports in the answer")
    return out


def brief(text):
    """{port: (native VLAN or None, trunk number or None)} from `show interfaces brief`."""
    out = {}
    for line in text.splitlines():
        m = re.match(rf"({PORT})\s+(?:Up|Down|Disable\w*|ERR-DIS\w*)\s+\S+\s+\S+\s+\S+\s+(\S+)\s+(?:Yes|No)\s+(\S+)\s", line)
        if m:
            out[m[1]] = (int(m[3]) if m[3].isdigit() else None, int(m[2]) if m[2].isdigit() else None)
    return out


def lacp(text, groups):
    """Operational members and partner from `show lag`. A link alone does not mean LACP has bundled it.
    `groups` maps the Trunk number in `show interfaces brief` to {physical port: UniFi number}."""
    out = {}
    for section in re.split(r"^=== LAG ", text, flags=re.M)[1:]:
        header, _, body = section.partition("\n")
        m = re.fullmatch(r'.+ ID ([0-9]{1,5}) \(dynamic Deployed\) ===', header.strip())
        if not m:
            continue
        number = int(m[1])
        members = groups.get(number)
        if not members:
            continue
        # The Link table above the actor rows ends in a free-form port name, which can look like LACP flags.
        actor = re.search(r"^[ \t]*Port[ \t]+\[Sys P\].*\[Ope\][ \t]*$", body, re.M)
        if not actor:
            continue
        states, partners = {}, set()
        for line in body[actor.end():].splitlines():
            row = line.split()
            if not row or row[0] not in members:
                continue
            port = row[0]
            if len(row) == 13 and row[6] in ("Agg", "Ind", "No") and row[-1] in ("Ope", "Dwn", "Blo", "Ina"):
                if port in states:
                    break
                states[port] = row[6] == "Agg" and row[-1] == "Ope"
            elif len(row) == 5 and states.get(port):
                peer = re.fullmatch(r"\d+-((?:[0-9a-fA-F]{4}\.){2}[0-9a-fA-F]{4})", row[1])
                if peer and peer[1] != "0000.0000.0000" and not int(peer[1][:2], 16) & 1:
                    partners.add(mac(peer[1]))
        else:
            # annotate() takes a missing member as inactive, so omit live state if the answer was incomplete.
            if states.keys() == members.keys():
                out[number] = {"bundled": {members[p] for p in states if states[p]},
                               "partner": partners.pop() if len(partners) == 1 else None}
    return out


def macs(text, trunks, upstream=()):
    """{port: MAC table entries}. The columns moved between releases, so the heading says which is which. `trunks`
    is {trunk number: a member}: newer releases name a LAG ("lg3"), not a port."""
    out, heads = {}, None
    for line in text.splitlines():
        if re.match(r"\s*MAC[ -]Address\s", line, re.I):
            heads = re.sub(r"MAC[ -]Address", "MAC", line, flags=re.I).lower().split()
            continue
        f = line.split()
        if not heads or not f or not re.fullmatch(r"[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}", f[0], re.I):
            continue
        row = dict(zip(heads, f))
        where, vid = row.get("port", ""), row.get("vlan", "")
        lag, port = re.fullmatch(r"lg(\d+)", where), re.match(PORT, where)
        port = trunks.get(int(lag[1])) if lag else port[0] if port else None
        if port and port not in upstream and vid.isdigit():
            out.setdefault(port, []).append({"mac": mac(f[0]), "vlan": int(vid), "age": 0,
                                             "static": row.get("type", "").lower().startswith("static")})
    return out


def local_chassis(text):
    """The chassis ID the switch advertises, repeated per port in `show lldp local-info`. Don't guess between IDs."""
    ids = {line.lower() for line in re.findall(r"^ +\+ Chassis ID (.*)$", text, re.M)}
    if len(ids) == 1:
        m = re.fullmatch(r"\(mac address\): ((?:[0-9a-f]{4}\.){2}[0-9a-f]{4})", ids.pop())
        if m and m[1] != "0000.0000.0000" and not int(m[1][:2], 16) & 1:
            return mac(m[1])


def neighbours(text, ports):
    """The inform's lldp_table from `show lldp neighbors detail`: the neighbours that name themselves by a MAC."""
    out, port = [], None
    for part in re.split(r"^Local port: *", text, flags=re.M)[1:]:
        port = next(iter(part.split(None, 1)), "")
        if port not in ports:
            continue
        for n in re.split(r"^  Neighbor: ", part, flags=re.M)[1:]:
            # A UDM Pro advertises its chassis MAC as text (subtype 7), not the port's MAC.
            chassis = re.search(r"^ +\+ Chassis ID \(([^)\n]+)\): (.+)$", n, re.M)
            if not chassis:
                continue
            kind, value = chassis.groups()
            if kind == "MAC address" and re.fullmatch(r"(?:[0-9a-fA-F]{4}\.){2}[0-9a-fA-F]{4}", value):
                address = mac(value).upper()
            elif kind == "locally assigned" and re.fullmatch(r'"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}"', value):
                address = value[1:-1].upper()
                if address == "00:00:00:00:00:00" or int(address[:2], 16) & 1:
                    continue
            else:
                continue
            pid = re.search(r"Port ID \([^)\n]*\): (.*)$", n, re.M)
            pid = pid[1].strip().strip('"') if pid else ""
            descr = re.search(r"^[ \t]*\+ Port description[ \t]*:[ \t]*(.*)$", n, re.M)
            idx = ports.index(port) + 1
            out.append({"chassis_id": address, "is_wired": True, "local_port_idx": idx,
                        "local_port_name": f"Port {idx}", "port_descr": descr[1].strip().strip('"') if descr else "",
                        "port_id": mac(pid) if re.fullmatch(r"(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}", pid) else pid})
    return out


def modules(text):
    """Populated cages from `show media`. Fixed copper also has a Type."""
    out = {}
    for line in text.splitlines():
        if m := re.fullmatch(rf"Port\s+({PORT}):\s+Type\s*:\s*(.+?)\s*\(SFP\s*\+?\)", line.strip()):
            out[m[1]] = " ".join(m[2].split())
    return out


# Single-channel `show optic` rows, with or without the voltage column. Never shift a missing reading into another field.
_READING = r"([+-]?\d{1,3}(?:\.\d+)?)"
_OPTIC = re.compile(rf"({PORT}) +(?:{_READING} C|N/A) +(?:(?:{_READING} volts|N/A) +)?"
                    rf"(?:{_READING} dBm|N/A) +(?:{_READING} dBm|N/A) +(?:{_READING} mA|N/A)")


def module_details(port, kind, media, optic):
    """A module may have changed since `show media`. Match the port and type before attaching its serial number."""
    if modules(media) != {port: kind}:
        return {}
    out = {}
    for pattern, a, b in ((r"Vendor *: *(.*?)[ \t]+Version *: *(.*)", "sfp_vendor", "sfp_rev"),
                          (r"Part# *: *(.*?)[ \t]+Serial# *: *(.*)", "sfp_part", "sfp_serial")):
        if m := re.search(r"^[ \t]*" + pattern + "$", media, re.M):
            out.update({key: value.strip() for key, value in zip((a, b), m.groups()) if value.strip()})
    for line in optic.splitlines():
        if (m := _OPTIC.fullmatch(" ".join(line.split()))) and m[1] == port:
            _, temp, _, tx, rx, bias = m.groups()
            for key, value in (("sfp_temperature", temp), ("sfp_txpower", tx), ("sfp_rxpower", rx), ("sfp_current", bias)):
                if value is not None:
                    out[key] = round(float(value), 2)
            break
    return out


def inline_power(text):
    """({port: its row}, the budget in watts) from `show inline power`; ({}, 0) when it holds no ports."""
    out = {}
    for line in text.splitlines():
        m = re.match(rf"\s*({PORT})\s+(On|Off)\s+(\S+)\s+(\d+)\s+\d+\s+(.*)", line)
        if m:
            kind = re.search(r"\bClass \d", m[5])
            out[m[1]] = {"enabled": m[2] == "On", "on": m[3] == "On", "watts": int(m[4]) / 1000, "class": kind[0] if kind else ""}
    # Of a stack, the capacity of every unit that is listed.
    return out, sum(int(n) for n in re.findall(r"Power Capacity:\s+Total is (\d+) mWatts", text)) // 1000 if out else 0


def uptime(text):
    m = re.search(r"system uptime is (.*)", text)
    if not m:
        return None
    size = {"day": 86400, "hour": 3600, "minute": 60, "second": 1}
    return sum(int(n) * size[u] for n, u in re.findall(r"(\d+) (day|hour|minute|second)", m[1])) or None


def _members(line):
    """(ports, whole LAGs) of a line like "tagged ethe 1/1/1 to 1/1/4 ethe 1/2/1 lag 2 to 3"."""
    ports, lags = set(), set()
    for kind, first, last in re.findall(rf"\b(ethe(?:rnet)?|lag) ({PORT})(?: to (?:ethe(?:rnet)? )?({PORT}))?", line):
        head, _, lo = first.rpartition("/")
        found = {f"{head}/{n}" if head else str(n)
                 for n in range(int(lo), int((last or first).rpartition("/")[2]) + 1)}
        if kind == "lag":
            lags |= {int(n) for n in found if n.isdigit()}
        else:
            ports |= found
    return ports, lags


def vlans(text):
    """({VLAN id: tagged ports}, {VLAN id: tagged LAGs}) from `show running-config vlan`."""
    ports, lags, vid = {}, {}, None
    for line in text.splitlines():
        if m := re.match(r"vlan (\d+)\b", line):
            vid = int(m[1])
            ports[vid], lags[vid] = set(), set()
        elif vid and (m := re.match(r"\s+tagged (.*)", line)):
            p, g = _members(m[1])
            ports[vid] |= p
            lags[vid] |= g
    if not ports:
        raise CliError("show running-config vlan: no VLANs in the answer")
    return ports, lags


def default_vlan(text):
    """The VLAN whose untagged ports `show running-config vlan` does not list, or None."""
    m = re.search(r"^vlan (\d+) name DEFAULT-VLAN\b", text, re.M)
    return int(m[1]) if m else None


def addressed(text):
    """The VLANs in which the switch has an address of its own: a routed interface, or the management VLAN."""
    return {int(b.split(None, 1)[0]) for b in re.split(r"^vlan ", text, flags=re.M)[1:]
            if re.search(r"^\s+(router-interface|management-vlan)\b", b, re.M)}


def version(text):
    m = re.search(r"SW: Version (\d+\.\d+\.\d+\w*)", text)
    return m[1] if m else ""


def details(text):
    """{port: its lines} from `show running-config interface`."""
    out, lines = {}, None
    for line in text.splitlines():
        if m := re.match(rf"interface ethernet ({PORT})\s*$", line):
            lines = out[m[1]] = []
        elif not line.startswith(" "):
            lines = None
        elif lines is not None:
            lines.append(re.sub(r"\s+", " ", line.strip()))
    return out


def states(text, found, default, mine):
    """{port or VLAN: its plan state}, from `show running-config vlan`, interfaces() and details()."""
    tagged, plain, out = vlans(text)[0], {}, {}
    vid = None
    for line in text.splitlines():
        if m := re.match(r"vlan (\d+)\b", line):
            vid = f"vlan {m[1]}"
            out[vid] = plan.Vlan()
        elif vid and (m := re.match(r"\s+(no )?untagged (.*)", line)):      # "no": taken out of the default VLAN by hand
            plain.update(dict.fromkeys(_members(m[2])[0], None if m[1] else int(vid[5:])))
        elif vid and (m := re.match(r"\s+(spanning-tree(?: 802-1w)?)(?: priority (\d+))?\s*$", line)):
            out[vid] = out[vid]._replace(stp=m[1], priority=int(m[2]) if m[2] else out[vid].priority)
        elif vid and (m := re.match(r"\s+multicast (active|passive)\s*$", line)):
            out[vid] = out[vid]._replace(multicast=m[1])
    for p, i in found.items():
        lines = mine.get(p, [])
        flags = {field: command in lines for field, command in plan.FLAGS if field != "stp"}
        poe = next((x for x in lines if re.fullmatch(r"(no )?inline power\b.*", x)), "")
        speed = next((x.removeprefix("speed-duplex ").lower() for x in lines if x.startswith("speed-duplex ")), "")
        storm, egress = limits.read(lines)
        out[p] = plan.State(plain.get(p, default), frozenset(v for v, members in tagged.items() if p in members), i["enabled"],
                            i["name"], stp="no spanning-tree" not in lines, poe=poe, speed="" if speed == "auto" else speed,
                            storm=storm, egress=egress, **flags)
    return out


def config(ports, found, short, tagged, tagged_lags):
    """The switch's settings as a portcfg.Config."""
    out = {}
    for idx, name in enumerate(ports, start=1):
        i, (native, trunk) = found.get(name), short.get(name, (None, None))
        if i is None:
            out[idx] = portcfg.Port(odd="not found on the switch")
            continue
        carried = {v for v, members in tagged.items() if name in members} | \
            {v for v, lags in tagged_lags.items() if trunk in lags}
        odd = "a stacking port" if i["stacking"] else f"in link aggregation {trunk}" if trunk else ""
        out[idx] = portcfg.Port(enabled=i["enabled"], name=portcfg.clean_name(i["name"]), native=native,
                                tagged=frozenset(carried - {native}), guard=i["guard"], stp=i["stp"], odd=odd)
    return portcfg.Config(out, frozenset(tagged))


def rows(ports, found, table):
    out = []
    for idx, name in enumerate(ports, start=1):
        i = found.get(name)
        if i is None:
            out.append(polled.row(idx, name, False, 0, False, enable=False))
            continue
        state = STATES.get(i["state"])
        role = None if state is None else "alternate" if state == "discarding" else "designated"
        out.append(polled.row(idx, i["name"] or name, i["up"], i["speed"], i["fast"], i["full"], i["enabled"],
                              table.get(name, []), i["counters"], autoneg=i["auto"], **polled.stp_fields(role, state, 0, False, i["up"])))
        # UniFi's own reasons: 1 loop protection, 2 BPDU guard (docs/protocol.md); its Re-enable is port_recovery().
        if reason := 2 if "bpdu" in i["error"].lower() else 1 if "loop" in i["error"].lower() else None:
            out[-1].update(error_disabled=True, error_disabled_reason=reason)
    return out


class FastIronBackend(CliWriteBackend):
    label, docs = "fastiron", "docs/fastiron.md"
    cli = Cli
    prefix, writer, plan, save_command = "FASTIRON", Writer, plan, "write memory"
    features = CliWriteBackend.features | limits.FEATURES | {
        "stp", "stp-bpdu-guard", "stp-auto-edge", "loop-protection", "isolation", "igmp-snooping", "port-speed"}
    optional = frozenset({"igmp-snooping"}) | limits.FEATURES

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("FASTIRON_PORTS", "auto")
        super().__init__(state_dir, mac, os.environ["FASTIRON_HOST"], [] if spec == "auto" else expand(spec),
                         os.environ.get("FASTIRON_UPLINK"), os.environ.get("FASTIRON_REPIN"), "FASTIRON_REPIN",
                         (int(os.environ.get("FASTIRON_PORT", "22")), os.environ["FASTIRON_USER"],
                          os.environ["FASTIRON_PW"], os.environ.get("FASTIRON_ENABLE_PW", "")),
                         read_only=os.environ.get("FASTIRON_READ_ONLY", "0"), apply=os.environ.get("FASTIRON_APPLY", "0"),
                         protect=os.environ.get("FASTIRON_PROTECT", ""), save=os.environ.get("FASTIRON_SAVE", "1"))
        self._default, self._addressed, self._version = None, set(), ""      # as read_config() found them
        self.poe, self._poe, self._budget = os.environ.get("FASTIRON_POE", "0") == "1", {}, 0
        self._modules = {}      # port: (media type, next detail read, fields)
        self._read_lag = True   # skip show lag after a poll without mapped members
        self._offered = self.features
        self.features -= limits.FEATURES    # until show version identifies the family
        if not self.read_only:
            self.hold_if_new({"device-ssh"})        # up to 0.17.1 it only read

    def withhold(self, names):
        super().withhold(names)
        self._offered -= set(names)

    @property
    def offers(self):
        # Startup compares offers to the saved config before the first poll. Only capabilities depend on the model.
        return self._offered | ({"poe"} if self.poe else set())

    def capabilities(self):
        # A sensor reading earns an inform bit, not a new config offer that would hold an upgrade.
        features = self.features | {"overheating"} if "overheating" in self._env else self.features
        return capabilities.inform_fields(features, **self.limits)

    def _map(self, found, about):
        """The port map of "auto", made once and logged so it can be checked: every port but the stacking ones."""
        if not self.ports:
            self.ports = [p for p, i in found.items() if not i["stacking"]]
            log.info("fastiron: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))
        self._check_map()
        # A refused optional read doesn't change the model. Writes still need a fresh version in read_config().
        if about.strip():
            self.features = self._offered - (limits.FEATURES - limits.supported(about))

    def _inventory(self, table, text):
        found = modules(text)
        now = time.monotonic()
        # Oldest due first: on a large switch the first cages may be due again before we reach the last.
        target, earliest = None, now
        for p in self.ports:
            if p in self._modules and self._modules[p][0] != found.get(p):
                del self._modules[p]
            if p in found:
                when = self._modules[p][1] if p in self._modules else 0
                if when <= now and (target is None or when < earliest):
                    target, earliest = p, when
        if target is not None:
            # One cage per login: a silent optic must not cost its neighbour its serial number.
            media, optic = f"show media ethernet {target}", f"show optic {target}"
            try:
                answers = self._get((media, optic), (), timeout=MODULE_TIMEOUT)
            except pin.PinMismatch:
                raise
            except (OSError, CliError) as exc:
                # Keep fresh links and counters, not a possibly stale serial number.
                log.info("fastiron: %s: module details unavailable on %s (%s)", self.host, target, exc)
                fields = {}
            else:
                fields = module_details(target, found[target], answers[media], answers[optic])
            self._modules[target] = found[target], now + MODULE_REFRESH, fields
        for p, row in zip(self.ports, table):
            if p in found:
                row.update(sfp_found=True, sfp_compliance=found[p])
                if p in self._modules:
                    row.update(self._modules[p][2])

    def read_state(self):
        local = (LOCAL,) if self.chassis is None else ()
        commands = STATE + health.COMMANDS + (MEDIA,) + (POE,) * self.poe + (LAG,) * self._read_lag
        commands += local + (LLDP,)   # neighbours last: clishell._ask
        a = self._get(commands, STATE[:2])
        if local:
            self.chassis = local_chassis(a[LOCAL])
        found, short = interfaces(a[STATE[0]]), brief(a[STATE[1]])
        self._map(found, a["show version"])
        groups, trunks = {}, {}
        # The router's other clients (including Wi-Fi stations) are learned on the uplink.
        # Don't hide clients on a guessed uplink: it may lead to an access point.
        uplink = self.ports[self.uplink - 1] if self.uplink else None
        upstream = {uplink} if uplink else set()
        uplink_trunk = short.get(uplink, (None, None))[1]
        for idx, p in enumerate(self.ports, 1):
            trunk = short.get(p, (None, None))[1]
            if not trunk or p not in found:
                continue
            groups.setdefault(trunk, {})[p] = idx
            if trunk == uplink_trunk:
                upstream.add(p)
            if trunk not in trunks or not found[trunks[trunk]]["up"] and found[p]["up"]:
                trunks[trunk] = p
        self._read_lag = bool(groups)
        self._power(a.get(POE, ""))
        system, env = health.health(a)
        if (up := uptime(a["show version"])) is not None:
            system["uptime"] = up
        m = re.search(r"^\s*HW: (?:Stackable )?(\S+)", a["show version"], re.M)
        self._hardware = m[1] if m else "", version(a["show version"])
        clients = macs(a["show mac-address"], trunks, upstream)
        table = rows(self.ports, found, clients)
        self._inventory(table, a.get(MEDIA, ""))
        if groups:
            annotate(table, {n: members.values() for n, members in groups.items()}, lacp(a.get(LAG, ""), groups))
        return table, system, neighbours(a[LLDP], self.ports), env

    # --- PoE (FASTIRON_POE) ----------------------------------------------------------------------------------------
    def _power(self, text):
        found, self._budget = inline_power(text)
        self._poe = {i: found[p] for i, p in enumerate(self.ports, start=1) if p in found}
        if self.poe and not self._poe and POE not in self._missing:   # not refused either
            self._missing.add(POE)
            log.info("fastiron: %s: %s names none of the ports; no PoE shown", self.host, POE)

    def poe_ports(self):
        return dict.fromkeys(self._poe, backend.POE_8023AF | backend.POE_8023AT)

    def poe_budget(self):
        return self._budget if self._poe else 0

    def poe_status(self):
        """Without voltage and current, which the switch does not say here."""
        return {i: {"poe_mode": "auto" if p["enabled"] else "off", "poe_enable": p["on"], "poe_good": p["on"],
                    "poe_class": p["class"] or "Unknown", "poe_power": f"{p['watts']:.2f}"} for i, p in self._poe.items()}

    # --- commands ---------------------------------------------------------------------------------------------------
    def _may(self, what, port):
        """The name of the port a command may act on, or None with a line in the log."""
        why = "a dry run" if not self.apply_enabled else "no such port" if not 1 <= port <= len(self.ports) else \
            "the uplink" if port == self.uplink else "in FASTIRON_PROTECT" if port in self.protect else \
            "the first config is held" if self.first.held else f"not tried on FastIron {self._version or 'of an unknown version'}" if not plan.supported(self._version) else \
            "an earlier change is not finished" if "goal" in self._note else ""
        if why:
            log.info("%s port %d: not done (%s)", what, port, why)
            return None
        return self.ports[port - 1]

    def _on_port(self, name, *commands):
        self._send(["configure terminal", f"interface ethernet {name}", *commands, "end"])

    def power_cycle(self, port):
        name = self._may("power-cycle", port)
        if name is None or port not in self._poe or name not in self._now or self._now[name].poe == plan.POE_OFF:
            log.info("power-cycle port %d: not done%s", port, "" if name is None else ": no PoE there, or it is off")
            return
        # Written down first: a port must not stay without power because the agent or the connection stopped here.
        self._write_note(power={name: self._now[name].poe or plan.POE_ON})
        self._on_port(name, plan.POE_OFF)
        time.sleep(CYCLE)
        self._power_back()
        log.info("power-cycle port %d: power off for %d s", port, CYCLE)

    def _power_back(self):
        for name, line in self._note["power"].items():
            self._on_port(name, line)
        self._write_note(power=None)

    def unsettled(self):
        if "power" in self._note:
            self._power_back()
            log.info("translator: %s: PoE is back on after a power cycle that was cut off", self.host)
        return super().unsettled()

    def port_recovery(self, port):
        """The controller's Re-enable: the switch wants a port it closed disabled before it is enabled."""
        if name := self._may("port-recovery", port):
            self._on_port(name, "disable", "enable")
            log.info("port-recovery port %d: enabled again", port)

    def clear_counters(self, port):
        if not self.apply_enabled:
            log.info("clear-counters: not done (a dry run)")
        elif port is None or 1 <= port <= len(self.ports):
            self._send(["clear statistics" + (f" ethernet {self.ports[port - 1]}" if port else "")])
            log.info("clear-counters: %s", f"port {port}" if port else "every port")

    def read_config(self):
        wanted = ("show interfaces", "show interfaces brief", "show running-config vlan")
        if not self.read_only:
            wanted += (INTERFACES,)
        a = self._get(wanted + ("show version",), wanted)
        found, vlan = interfaces(a[wanted[0]]), a[wanted[2]]
        self._map(found, a["show version"])
        live = config(self.ports, found, brief(a[wanted[1]]), *vlans(vlan))
        if self.read_only:
            return live
        self._default, self._addressed, self._version = default_vlan(vlan), addressed(vlan), version(a["show version"])
        self._now = states(vlan, found, self._default, details(a[INTERFACES]))
        self._kinds = {p: i["kind"] for p, i in found.items()}
        # These are physical copper uplink ports, not necessarily FASTIRON_UPLINK.
        self._full_only = {p for p in found if re.fullmatch(r"\d+/2/[12]", p)} if re.search(
            r"\bICX7[12]50\b", a["show version"]) else set()
        self._up = {i for i, p in enumerate(self.ports, start=1) if p in found and found[p]["up"]}
        ports = {}
        for i, p in live.ports.items():
            if s := self._now.get(self.ports[i - 1]):
                p = p._replace(native=s.native, tagged=s.tagged - {s.native}, edge="enabled" if s.edge else "auto", guard=s.guard,
                               stp=s.stp, loop=s.loop, isolated=s.isolated, poe=s.poe != plan.POE_OFF if i in self._poe else None,
                               speed=plan.SPEEDS.get(s.speed), storm=s.storm if "storm-control" in self.features else None,
                               egress=(s.egress or 0) if "egress-rate-limit" in self.features else 0)
                if s.speed not in plan.SPEEDS and not p.odd:
                    p = p._replace(odd=plan.UNKNOWN_SPEED)
            ports[i] = p
        trees = {k: s for k, s in self._now.items() if isinstance(s, plan.Vlan) and s.stp}
        first = trees.get(f"vlan {self._default}") or next(iter(trees.values()), None)
        return live._replace(ports=ports, priority=first.priority if first else None, snoop=frozenset(
            (int(k[5:]), s.multicast == "active") for k, s in self._now.items() if isinstance(s, plan.Vlan) and s.multicast))

    def _readable(self, states):
        # Older transactions cannot have changed a setting they didn't record, even on a port they touched.
        for port, s in states.items():
            if isinstance(s, plan.State) and port in self._now:
                current = self._now[port]
                missing = {k: getattr(current, k) for k in ("speed", "storm", "egress") if getattr(s, k) is None}
                if missing:
                    states[port] = s._replace(**missing)
        return states

    def adopted(self):
        super().adopted()
        if self._note.keys() & {"forced", "storm", "egress"}:
            self._write_note(forced=None, storm=None, egress=None)

    def _confirmed(self, before):
        # Matching settings already present on the switch are not ours to clear on Auto or on omission.
        changes = {}
        for field, key in (("speed", "forced"), ("storm", "storm"), ("egress", "egress")):
            previous, owned = self._note.get(key, {}), {}
            for p in self.ports:
                old, new = getattr(before[p], field), getattr(self._now[p], field)
                if new and old is not None:
                    value = sorted(new) if field == "storm" else new
                    if old != new or previous.get(p) == value:
                        owned[p] = value
            changes[key] = owned or None
        super()._confirmed(before, **changes)

    def _limits(self, i, port, s, asked, notes):
        name = self.ports[i - 1]
        # Network omits disabled controls. Silence clears only a setting we made and which hasn't changed since.
        prefix = f"switch.port.{i}."
        clear = not self.first.held and prefix + "name" in asked
        if "storm-control" in self.features:
            ours = s.storm and sorted(s.storm) == self._note.get("storm", {}).get(name)
            storm = limits.storm(asked, i, frozenset() if clear and ours else s.storm, notes)
            if not ours and prefix + "stormctrl.status" not in asked:
                if s.storm is None:
                    notes.append(f"port {i}: keeps storm control set on the switch; only packet rates are supported, not kbit/s")
                elif s.storm:
                    notes.append(f"port {i}: keeps {', '.join(sorted(s.storm))} packets/s, set on the switch")
            port = port._replace(storm=s.storm if storm is None else storm)
        if "egress-rate-limit" in self.features:
            ours = s.egress and s.egress == self._note.get("egress", {}).get(name)
            kind = self._kinds[name]
            egress = limits.shaping(asked, i, kind == "10GigabitEthernet", 0 if clear and ours else s.egress, notes)
            if not ours and prefix + "egress_rate_limit_kbps" not in asked and s.egress != 0:
                rate = f" of {s.egress} kbit/s" if s.egress else ""
                notes.append(f"port {i}: keeps the egress limit{rate} set on the switch")
            if egress != s.egress and egress is not None and kind not in ("GigabitEthernet", "10GigabitEthernet"):
                notes.append(f"port {i}: cannot shape traffic on {kind}; kept the switch's setting")
                egress = s.egress
            port = port._replace(egress=(s.egress or 0) if egress is None else egress)
        return port

    def fit(self, want, notes):
        """What an ICX cannot do, or the agent does not read, replaced by what the switch has."""
        asked = {k.strip(): v.strip() for line in (self._cfg or "").split("\n") for k, sep, v in [line.partition("=")] if sep}
        modes = backend.poe_modes(asked, [i for i in self._poe if f"switch.port.{i}.poe" in asked])
        if self.read_only:
            notes += [f"port {i}: PoE {mode} is not set, as this backend only reads" for i, mode in modes.items()
                      if (mode == "off") == self._poe[i]["enabled"]]
            return want._replace(ports={i: p._replace(edge="auto") for i, p in want.ports.items()}, priority=None)
        fitted, bare = {}, []
        for i, p in want.ports.items():
            if s := self._now.get(self.ports[i - 1]):
                name = re.sub(r"[!|]", "", p.name or "")[:NAME_MAX].strip()
                p = self._limits(i, p, s, asked, notes)
                # Network 10.6 omits autoneg on Auto. Only clear a speed we set on this physical port in this adoption.
                prefix = f"switch.port.{i}."
                if s.speed and not p.speed and asked.get(prefix + "autoneg") != "enabled":
                    auto = prefix + "name" in asked and prefix + "autoneg" not in asked
                    owned = self._note.get("forced", {}).get(self.ports[i - 1]) == s.speed
                    if s.speed not in plan.SPEEDS:
                        # Match only the speed limitation, never a stacking port or a LAG.
                        p = p._replace(odd=plan.UNKNOWN_SPEED)
                    elif not owned or self.first.held or not auto:
                        p = p._replace(speed=plan.SPEEDS[s.speed])
                        if auto and not owned:
                            notes.append(f"port {i}: keeps {s.speed}, which was set on the switch; clear it there with `no speed-duplex`")
                p = p._replace(name=name if name and (i, name) not in self._cut_names else portcfg.clean_name(s.name),
                               edge="enabled" if p.edge == "enabled" else "auto",
                               poe=None if i not in self._poe else modes[i] != "off" if i in modes else s.poe != plan.POE_OFF)
                if self._default in p.tagged:
                    bare.append(i)
                    p = p._replace(tagged=p.tagged - {self._default})
            fitted[i] = p
        if bare:
            notes.append(f"ports {bare}: VLAN {self._default} is not tagged there, as an ICX cannot tag its default VLAN")
        if not want.stp:
            notes.append("spanning tree off is not translated: the switch keeps it as it is in each VLAN")
        return want._replace(ports=fitted, stp=True, priority=want.priority if any(
            isinstance(s, plan.Vlan) and s.stp for s in self._now.values()) else None)

    def cannot(self, want, live):
        out = plan.refusals(self.ports, want, live, self._now, self.uplink, self._up, self._default, self._addressed,
                            self._version)
        for i, w in want.ports.items():
            if w.speed and w.speed != live.ports[i].speed:
                port = self.ports[i - 1]
                kind = self._kinds.get(port)
                allowed = (10, 100) if kind == "GigabitEthernet" else (1000, 10000) if kind == "10GigabitEthernet" else ()
                if w.speed not in plan.FORCE or w.speed[0] not in allowed or not w.speed[1] and port in self._full_only:
                    out.append(f"port {i}: cannot force {w.speed[0]} Mbit/s with that port type and duplex")
        return out

    def not_saved(self, said):
        # An ICX7250 on 08.0.95q says nothing when it has saved; others say "Write startup-config done.".
        return bool(said.strip()) and not re.search(r"\bdone\b", said, re.I)

    def _steps(self, now, to, make=(), drop=()):
        return plan.steps(now, to, make, drop, self._default)

    def _plan(self, want, live):
        return plan.goal(self.ports, want, live, self._now, self._default, self.features), want.vlans - live.vlans

    def _back(self, before, now):
        return before

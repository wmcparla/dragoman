"""Read-only backend for a Brocade or Ruckus ICX switch (FastIron) over its SSH command line (docs/fastiron.md).

It shows the switch in the controller (ports, traffic, clients, spanning-tree state, LLDP neighbours) and compares its
VLANs, port names and disabled ports with the controller's config. It never changes the switch: Cli.run() sends nothing
but `show` commands, `enable` and `skip-page-display`.

The parsers are pure functions of the command output, written from recorded output of FastIron 08.0.30 to 08.0.95.
"""

import logging
import os
import re

import backend
import clishell
import polled
import portcfg
from clishell import CliBackend, CliError, expand

log = logging.getLogger("dragoman.fastiron")

PORT = r"\d+(?:/\d+){0,2}"
STATES = {"FORWARDING": "forwarding", "FORWARD": "forwarding", "LEARNING": "learning", "LISTENING": "discarding", "BLOCKING": "discarding"}
UNITS = {"mbit": 1, "gbit": 1000}
STATE = ("show interfaces", "show interfaces brief", "show mac-address", "show lldp neighbors detail", "show version")
POE = "show inline power"            # only with FASTIRON_POE: UniFi shows no PoE without offering to change it


class Cli(clishell.Cli):
    allowed = re.compile(r"show [a-z0-9\-/ ]+|enable|skip-page-display")
    prompt = re.compile(r"(?:^|\n)([^\n]{1,120}?)([>#])[ \t]*$")
    pager = re.compile(r"--More--[^\n\r]*")
    refused = re.compile(r"^\s*(Invalid input|Error\b|Not authorized|Incomplete command|Ambiguous input|Unrecognized)", re.I | re.M)
    no_pager, enable_setting, docs = "skip-page-display", "FASTIRON_ENABLE_PW", "docs/fastiron.md"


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
    blocks = re.split(r"^ {0,2}(\S[^\n]*?) is (\w+)[^\n]*, line protocol is (\w+)[^\n]*$", text, flags=re.M)
    for heading, admin, line, body in zip(*[iter(blocks[1:])] * 4):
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
            "name": name[1].strip() if name else "", "state": state[1].upper() if state else "",
            "guard": "BPDU guard is Enabled" in body, "stp": "STP configured to OFF" not in body,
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


def macs(text, trunks):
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
        if port and vid.isdigit():
            out.setdefault(port, []).append({"mac": mac(f[0]), "vlan": int(vid), "age": 0,
                                             "static": row.get("type", "").lower().startswith("static")})
    return out


def neighbours(text, ports):
    """The inform's lldp_table from `show lldp neighbors detail`: the neighbours that name themselves by a MAC."""
    out, port = [], None
    for part in re.split(r"^Local port: *", text, flags=re.M)[1:]:
        port = part.split(None, 1)[0]
        if port not in ports:
            continue
        for n in re.split(r"^  Neighbor: ", part, flags=re.M)[1:]:
            chassis = re.search(r"Chassis ID \(MAC address\): (\S+)", n)
            if not chassis:
                continue
            pid = re.search(r"Port ID \([^)\n]*\): (.*)$", n, re.M)
            pid = pid[1].strip().strip('"') if pid else ""
            idx = ports.index(port) + 1
            out.append({"chassis_id": mac(chassis[1]).upper(), "is_wired": True, "local_port_idx": idx,
                        "local_port_name": f"Port {idx}", "port_descr": "",
                        "port_id": mac(pid) if re.fullmatch(r"(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}", pid) else pid})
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
                              table.get(name, []), i["counters"], **polled.stp_fields(role, state, 0, False, i["up"])))
    return out


class FastIronBackend(CliBackend):
    label, docs = "fastiron", "docs/fastiron.md"
    cli = Cli

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("FASTIRON_PORTS", "auto")
        super().__init__(state_dir, mac, os.environ["FASTIRON_HOST"], [] if spec == "auto" else expand(spec),
                         os.environ.get("FASTIRON_UPLINK"), os.environ.get("FASTIRON_REPIN"), "FASTIRON_REPIN",
                         (int(os.environ.get("FASTIRON_PORT", "22")), os.environ["FASTIRON_USER"],
                          os.environ["FASTIRON_PW"], os.environ.get("FASTIRON_ENABLE_PW", "")))
        self.poe, self._poe, self._budget = os.environ.get("FASTIRON_POE", "0") == "1", {}, 0

    def _map(self, found):
        """The port map of "auto", made once and logged so it can be checked: every port but the stacking ones."""
        if not self.ports:
            self.ports = [p for p, i in found.items() if not i["stacking"]]
            log.info("fastiron: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))

    def read_state(self):
        a = self._get(STATE + (POE,) * self.poe, STATE[:2])
        found, short = interfaces(a[STATE[0]]), brief(a[STATE[1]])
        self._map(found)
        trunks = {}
        for p in self.ports:             # a LAG's clients are shown on its lowest port that is up
            trunk = short.get(p, (None, None))[1]
            if trunk and (trunk not in trunks or not found[trunks[trunk]]["up"] and p in found and found[p]["up"]):
                trunks[trunk] = p
        self._power(a.get(POE, ""))
        up = uptime(a["show version"])
        return rows(self.ports, found, macs(a["show mac-address"], trunks)), {} if up is None else {"uptime": up}, \
            neighbours(a["show lldp neighbors detail"], self.ports), {}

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

    def power_cycle(self, port):
        log.info("power-cycle port %d: not done, as this backend only reads", port)

    def read_config(self):
        wanted = ("show interfaces", "show interfaces brief", "show running-config vlan")
        a = self._get(wanted, wanted)
        found = interfaces(a[wanted[0]])
        self._map(found)
        return config(self.ports, found, brief(a[wanted[1]]), *vlans(a[wanted[2]]))

    def fit(self, want, notes):
        """How a port is set up as an edge, and the bridge priority, are not read, so not compared."""
        asked = dict(line.partition("=")[::2] for line in (self._cfg or "").splitlines())
        for i, mode in backend.poe_modes(asked, [i for i in self._poe if f"switch.port.{i}.poe" in asked]).items():
            if (mode == "off") == self._poe[i]["enabled"]:
                notes.append(f"port {i}: PoE {mode} is not set, as this backend only reads")
        return want._replace(ports={i: p._replace(edge="auto") for i, p in want.ports.items()}, priority=None)

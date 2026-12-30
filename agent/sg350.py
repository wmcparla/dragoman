"""Backend for a Cisco SG350, or another switch of the 350 and 550 series on firmware 2, over its SSH command line (docs/sg350.md).

  read    ports, traffic, clients, spanning tree, LLDP neighbours, with nothing but `show` commands (Cli). The running config is never
          asked for: it holds the password hashes
  write   only with SG350_APPLY=1: VLANs, and of a port its name, on or off, spanning tree, edge port, BPDU guard and isolation
          (Writer; sg350_plan.py makes the commands, cliwrite.py sends them, reads them back and saves or takes them back)

The parsers are pure functions of the command output, written from Cisco's command reference for firmware 2.1 and from recorded output
of the 300 series. No SG350 has run them yet.
"""

import logging
import os
import re

import clishell
import polled
import portcfg
import sg350_plan as plan
from clishell import CliError
from cliwrite import CliWriteBackend

log = logging.getLogger("dragoman.sg350")

STATUS, SETTINGS, DESCRIPTIONS, COUNTERS = ("show interfaces status", "show interfaces configuration", "show interfaces description",
                                            "show interfaces counters")
SWITCHPORT, LAGS, VLANS, ADDRESSES = ("show interfaces switchport", "show interfaces port-channel", "show vlan", "show ip interface")
MACS, TREE, DETAIL, LLDP = "show mac address-table", "show spanning-tree", "show spanning-tree detail", "show lldp neighbors"
CLOSED, SYSTEM, CPU, VERSION = "show errdisable interfaces", "show system", "show cpu utilization", "show version"
STATES = {"frw": "forwarding", "blk": "discarding", "lrn": "learning", "lsn": "discarding"}
ROLES = {"root": "root", "desg": "designated", "altn": "alternate", "back": "backup", "mstr": "root"}
FAST = {"no": "disabled", "yes": "enabled", "auto": "auto"}         # "(configured:no)" of `show spanning-tree detail`
MAC = r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}"
NAME_MAX = 64


class Cli(clishell.Cli):
    allowed = re.compile(r"show [a-z\- ]+|enable|terminal datadump|terminal width 0")
    prompt = re.compile(r"(?:^|\n)([^\n]{1,120}?)([>#])[ \t]*$")
    pager = re.compile(clishell.LINE_START + r"(?:--More--|More: <space>)[^\n\r]*")
    # "% bad parameter value", but not a message of its log, "%LINK-I-Up: gi1"
    refused = re.compile(r"^[ \t]*%(?!\w+-[A-Z]-)[^\n]*", re.M)
    no_pager, enable_setting, docs = "terminal datadump", "SG350_ENABLE_PW", "docs/sg350.md"

    async def start(self):
        """Without `ip ssh password-auth` the switch lets anybody open a session and asks who it is there."""
        asked = set()
        while True:
            hit, _ = await self._until(lambda t: self._prompt(t) or re.search(r"(user ?name|password):[ \t]*$", t, re.I))
            if hit.re is self.prompt:
                break
            what = hit[1].lower()[:4]
            if what in asked or not self.login:     # asked again: wrong, and a repeat could lock the login
                raise CliError("the switch refused the login (SG350_USER, SG350_PW)")
            asked.add(what)
            self.proc.stdin.write(self.login[what == "pass"] + "\n")
        self.buf = hit[0].lstrip("\n")              # the prompt again, for the base to start from
        await super().start()
        try:
            await self.run("terminal width 0")      # or an echo longer than 77 characters comes back in two lines
        except CliError as exc:
            log.debug("%s", exc)


class Writer(Cli):
    """The session that changes the switch. Its prompt also names the mode: "sw(config-if)#"."""
    allowed = re.compile(r"terminal datadump|terminal width 0|enable|configure terminal|end|exit|write memory|vlan database"
                         r"|(?:no )?vlan \d+|interface [a-z]{2}[\d/]+|(?:no )?shutdown|no description"
                         r"|description (?:[^\x00-\x20\"\\?]{1,%d}|\"[^\x00-\x1f\"\\?]{1,%d}\")"
                         r"|(?:no )?spanning-tree(?: disable| portfast)?|spanning-tree portfast auto|spanning-tree priority \d+"
                         r"|spanning-tree bpduguard (?:enable|disable)|(?:no )?switchport protected-port"
                         r"|switchport mode (?:access|trunk)|switchport (?:access|trunk native) vlan (?:\d+|none)"
                         r"|switchport trunk allowed vlan (?:all|(?:add|remove) [\d,\-]+)"
                         r"|set interface active [a-z]{2}[\d/]+|clear counters(?: [a-z]{2}[\d/]+)?" % (NAME_MAX, NAME_MAX))
    enters = re.compile(r"configure terminal|interface .*|vlan database")
    question = re.compile(r"(?:\(Y/N\)[ \t]*(?:\[[YN]\])?[ \t]*\??|for no\][ \t.]*)[ \t]*$", re.I)
    may_end = re.compile(r"[>#:)?\].][ \t]*$")

    def _prompt(self, text):
        m = self.prompt.search(text)
        return m if m and (self.host is None or m[1].strip() == self.host or m[1].startswith(self.host + "(config")) else None

    async def run(self, command):
        """`write memory` asks before it overwrites the saved settings. No other command may ask: that ends in a timeout."""
        if command != "write memory":
            return await super().run(command)
        self._send(command)
        hit, text = await self._until(lambda t: self.question.search(t) or (self._prompt(t) if command in t else None))
        if hit.re is self.question:
            self.proc.stdin.write("Y\n")
            hit, more = await self._until(self._prompt)
            text += more
        if no := self.refused.search(text):
            raise CliError(f"{command}: {no[0].strip()[:100]}")
        return text[text.find(command) + len(command):].strip()


# --- meaning --------------------------------------------------------------------------------------------------------

def short(name):
    """gi1 of "gi1", "Gi1" or "GigabitEthernet1"."""
    m = re.fullmatch(r"([A-Za-z]{2})(?:[A-Za-z]*ethernet|rt-channel)?(\d[\d/]*)", name, re.I)
    return m[1].lower() + m[2] if m else name


def _rows(text):
    """The words of every line that starts with a port."""
    for line in text.splitlines():
        f = line.split()
        if f and re.fullmatch(r"(?!po)[a-z]{2}\d[\d/]*", f[0], re.I):
            yield short(f[0]), f[1:], line


def _speed(word):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([MG]?)", word)
    return int(float(m[1]) * (1000 if m[2] == "G" else 1)) if m else 0


def status(text, command=STATUS):
    """{port: (type, full duplex, speed, up)} of `show interfaces status`, in the switch's order; of SETTINGS `up` is whether it
    is switched on."""
    out = {}
    for port, f, _ in _rows(text):
        if len(f) >= 6 and f[5].lower() in ("up", "down"):
            out[port] = (f[0], f[1].lower() != "half", _speed(f[2]), f[5].lower() == "up")
    if not out:
        raise CliError(f"{command}: no ports in the answer")
    return out


def descriptions(text):
    return {port: line.split(None, 1)[1].strip() if f else "" for port, f, line in _rows(text)}


def counters(text):
    """{port: counters}. The heading of each table says which ones."""
    seen, heads = {}, []
    for line in text.splitlines():
        f = line.split()
        if f and f[0] == "Port":
            heads = f[1:]
        elif heads and len(f) == len(heads) + 1 and all(x.isdigit() for x in f[1:]):
            seen.setdefault(short(f[0]), {}).update(zip(heads, map(int, f[1:])))
    out = {}
    for port, c in seen.items():
        mine = out[port] = {}
        for way, ours in (("In", "rx"), ("Out", "tx")):
            if f"{way}Octets" in c:
                mine[f"{ours}_bytes"] = c[f"{way}Octets"]
            kinds = [c.get(f"{way}{k}Pkts") for k in ("Ucast", "Mcast", "Bcast")]
            if None not in kinds:
                mine.update({f"{ours}_packets": sum(kinds), f"{ours}_multicast": kinds[1], f"{ours}_broadcast": kinds[2]})
    return out


def lags(text):
    """{port: number of its port-channel} from "Po1  Active: gi1-2,Inactive: gi3". Raises ValueError for a member it cannot name."""
    out = {}
    for number, members in re.findall(r"^ *Po(\d+)[ \t]+(\S.*)$", text, re.M | re.I):
        for part in re.split(r"[,\s]+", re.sub(r"\b(?:Active|Inactive|Candidates?|Not candidates?):", ",", members, flags=re.I)):
            if part:
                out.update(dict.fromkeys(map(short, portcfg.expand_ports(part)), int(number)))
    return out


def macs(text, aggregated):
    """{port: MAC table entries}; those of a port-channel are shown on `aggregated` {number: a member}."""
    out = {}
    for vid, mac, where, kind in re.findall(rf"^ *(\d+) +({MAC}) +(\S+) +(\w+)", text, re.M | re.I):
        lag = re.fullmatch(r"po(\d+)", where, re.I)
        port = aggregated.get(int(lag[1])) if lag else short(where)
        if port and kind.lower() != "self":
            out.setdefault(port, []).append({"mac": mac.lower(), "vlan": int(vid), "age": 0, "static": kind.lower() != "dynamic"})
    return out


def tree(text):
    """{port: (role, state, cost, edge)} of `show spanning-tree`; with several instances the first, which has every VLAN by default."""
    out = {}
    for port, f, _ in _rows(text):
        if len(f) >= 6 and f[0].lower() in ("enabled", "disabled") and port not in out:
            out[port] = (ROLES.get(f[4].lower()), STATES.get(f[3].lower()), int(f[2]) if f[2].isdigit() else 0, f[5].lower() == "yes")
    return out


def neighbours(text, ports):
    """The inform's lldp_table: the neighbours that name themselves by a MAC. A long cell goes on in the next line."""
    found, cols = [], None
    for line in text.splitlines():
        if re.match(r"\s*-{3,} +-{3,}[- ]*$", line):
            cols = [m.span() for m in re.finditer(r"-+", line)]
        elif cols and line.strip():
            cells = [line[a:b].strip() for a, b in cols[:3]]
            if cells[0]:
                found.append(cells)
            elif found:
                found[-1] = [a + b for a, b in zip(found[-1], cells)]
    out = []
    for port, chassis, pid in found:
        if short(port) in ports and re.fullmatch(MAC, chassis, re.I):
            idx = ports.index(short(port)) + 1
            out.append({"chassis_id": chassis.upper(), "is_wired": True, "local_port_idx": idx, "local_port_name": f"Port {idx}",
                        "port_descr": "", "port_id": pid})
    return out


def system(text, load):
    """(system(), environment()) from `show system` and `show cpu utilization`."""
    out, env = {}, {}
    if m := re.search(r"System Up Time[^\n]*?:\s+(\d+),(\d+):(\d+):(\d+)", text):
        d, h, mi, s = map(int, m.groups())
        out["uptime"] = ((d * 24 + h) * 60 + mi) * 60 + s
    if m := re.search(r"one minute: *(\d+)%", load):
        out["cpu"] = m[1]
    if m := re.search(r"Temperature \(Celsius\)[^\n]*\n[ \-]*\n *\d+ +(\d+)\b", text):
        env = {"has_temperature": True, "general_temperature": int(m[1])}
    return out, env


def version(text):
    """The firmware that runs. The other image may hold another one."""
    m = re.search(r"Active-image:[^\n]*\n\s*Version: *([\d.]+)", text) or re.search(r"SW version +([\d.]+)", text)
    return m[1] if m else ""


def closed(text):
    return {port: f[0].lower() for port, f, _ in _rows(text) if f}


def vlans(text):
    """The VLANs that exist, from `show vlan`. Long names and lists of ports go on in lines without a number."""
    at = re.search(r"^ *-{3,}[- ]*$", text, re.M)
    out = {int(v) for v in re.findall(r"^ *(\d+)\s", text[at.end():], re.M)} if at else set()
    if not out:
        raise CliError("show vlan: no VLANs in the answer")
    return frozenset(out)


def addressed(text):
    """The VLANs in which the switch has an address."""
    return {int(v) for v in re.findall(r"^ *\d+\.\d+\.\d+\.\d+/\d+ +vlan ?(\d+)\b", text, re.M | re.I)}


def bridge(text):
    """(on, mode, priority of this switch or None) of `show spanning-tree detail`."""
    m = re.search(r"Spanning tree (enabled|disabled)\b[^\n]*?\bmode +([\w\-]+)", text, re.I)
    if not m:
        raise CliError("show spanning-tree detail: it does not say whether spanning tree is on")
    own = re.search(r"Bridge ID\s+Priority\s+(\d+)", text) or \
        (re.search(r"Root ID\s+Priority\s+(\d+)", text) if re.search(r"This switch is the \w* ?root", text, re.I) else None)
    return m[1].lower() == "enabled", m[2].upper(), int(own[1]) if own else None


def tree_ports(text):
    """{port: (takes part, edge, BPDU guard)} of `show spanning-tree detail`."""
    out = {}
    blocks = re.split(r"^ *Port \S+ \((\S+)\) (enabled|disabled)[^\n]*$", text, flags=re.M | re.I)
    for name, on, body in zip(*[iter(blocks[1:])] * 3):
        fast, guard = re.search(r"Port Fast:[^\n(]*\(configured: *(\w+)\)", body, re.I), re.search(r"BPDU guard: *(\w+)", body, re.I)
        if not fast or fast[1].lower() not in FAST or not guard:
            raise CliError(f"show spanning-tree detail: {name}: no word on its edge port setting and BPDU guard that is known")
        out.setdefault(short(name), (on.lower() == "enabled", FAST[fast[1].lower()], guard[1].lower() == "enabled"))
    return out


def _ids(spec):
    out = {v for a, b in re.findall(r"(\d+)(?:-(\d+))?", spec) for v in range(int(a), int(b or a) + 1)} & plan.EVERY
    return portcfg.ALL if out == plan.EVERY else frozenset(out)


def _id(spec):
    m = re.match(r"\d+", spec)
    return int(m[0]) if m else None


def switchports(text):
    """{port: (what it is that the agent does not change or "", mode, access VLAN, native VLAN, trunk VLANs, isolated)}. A list goes
    on in lines without a heading, where the VLANs that do not exist are."""
    out = {}
    for block in re.split(r"^ *Name: *", text, flags=re.M)[1:]:
        name, _, body = block.partition("\n")
        says, last = {}, None
        for line in body.splitlines():
            m = re.match(r" *([A-Z][^:\n]*?): *(.*)$", line)
            if m:
                last = m[1].lower()
                says.setdefault(last, m[2].strip())
            elif last and line.strip():
                says[last] += "," + line.strip()
        try:
            mode = says["administrative mode"].lower()
            row = (mode, _id(says["access mode vlan"]), _id(says["trunking native mode vlan"]), _ids(says["trunking vlans"]),
                   says["protected"].lower().startswith("enabled"))
        except KeyError as exc:
            raise CliError(f"show interfaces switchport: {name.strip()}: no {exc.args[0]!r} in the answer") from None
        odd = "a routed port" if says.get("switchport", "").lower().startswith("disable") else \
            "" if mode in ("access", "trunk") else f"in {mode} mode"
        out[short(name.strip())] = (odd, *row)
    if not out:
        raise CliError("show interfaces switchport: no ports in the answer")
    return out


def rows(ports, found, names, table, traffic, trees, shut):
    """The port table. `found` is status(), with whether the port is switched on as its fifth."""
    out = []
    for idx, port in enumerate(ports, start=1):
        if port not in found:
            out.append(polled.row(idx, port, False, 0, False, enable=False))
            continue
        kind, full, speed, up, enabled = found[port]
        role, state, cost, edge = trees.get(port, (None, None, 0, False))
        sfp = bool(re.search(r"fiber|combo-f|sfp", kind, re.I))
        out.append(polled.row(idx, names.get(port) or port, up, speed, sfp, full, enabled, table.get(port, []), traffic.get(port),
                              **polled.stp_fields(role if state else None, state, cost, edge, up)))
        # UniFi's own reasons: 1 loop protection, 2 BPDU guard (docs/protocol.md); its Re-enable is port_recovery().
        if reason := {"loopback-detection": 1, "stp-bpdu-guard": 2}.get(shut.get(port)):
            out[-1].update(error_disabled=True, error_disabled_reason=reason)
    return out


class SG350Backend(CliWriteBackend):
    label, docs = "sg350", "docs/sg350.md"
    cli = Cli
    prefix, writer, plan, save_command = "SG350", Writer, plan, "write memory"
    features = CliWriteBackend.features | {"stp", "stp-bpdu-guard", "stp-auto-edge", "isolation"}

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("SG350_PORTS", "auto")
        super().__init__(state_dir, mac, os.environ["SG350_HOST"], [] if spec == "auto" else expand(spec),
                         os.environ.get("SG350_UPLINK"), os.environ.get("SG350_REPIN"), "SG350_REPIN",
                         (int(os.environ.get("SG350_PORT", "22")), os.environ["SG350_USER"], os.environ["SG350_PW"],
                          os.environ.get("SG350_ENABLE_PW", "")),
                         read_only=os.environ.get("SG350_READ_ONLY", "0"), apply=os.environ.get("SG350_APPLY", "0"),
                         protect=os.environ.get("SG350_PROTECT", ""), save=os.environ.get("SG350_SAVE", "1"))
        self._addressed, self._version, self._mode = set(), "", ""      # as read_config() found them
        if not self.read_only:
            self.hold_if_new({"device-ssh"})

    def _map(self, found):
        """The port map of "auto", made once and logged so it can be checked."""
        if not self.ports:
            self.ports = list(found)
            log.info("sg350: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))
        self._check_map()

    def read_state(self):
        needed = (STATUS, SETTINGS)
        a = self._get(needed + (DESCRIPTIONS, COUNTERS, MACS, LAGS, TREE, CLOSED, SYSTEM, CPU, LLDP), needed)   # LLDP last: clishell._ask
        found, on = status(a[STATUS]), status(a[SETTINGS], SETTINGS)
        found = {p: (*s, on[p][3] if p in on else True) for p, s in found.items()}
        self._map(found)
        try:
            grouped = lags(a[LAGS])
        except ValueError as exc:
            log.debug("%s: %s", LAGS, exc)
            grouped = {}
        first = {}                       # a port-channel's clients are shown on its lowest port that is up
        for p in self.ports:
            if (n := grouped.get(p)) and p in found and (n not in first or not found[first[n]][3] and found[p][3]):
                first[n] = p
        table = rows(self.ports, found, descriptions(a[DESCRIPTIONS]), macs(a[MACS], first), counters(a[COUNTERS]), tree(a[TREE]),
                     closed(a[CLOSED]))
        about, env = system(a[SYSTEM], a[CPU])
        return table, about, neighbours(a[LLDP], self.ports), env

    def read_config(self):
        needed = (STATUS, SETTINGS, DESCRIPTIONS, SWITCHPORT, LAGS, VLANS, DETAIL)
        a = self._get(needed + (ADDRESSES, VERSION), needed)
        up, on, names, modes = status(a[STATUS]), status(a[SETTINGS], SETTINGS), descriptions(a[DESCRIPTIONS]), switchports(a[SWITCHPORT])
        self._map(up)
        grouped, trees = lags(a[LAGS]), tree_ports(a[DETAIL])
        stp, self._mode, priority = bridge(a[DETAIL])
        self._version, self._addressed = version(a[VERSION]), addressed(a[ADDRESSES])
        self._hardware = "", self._version
        self._up = {i for i, p in enumerate(self.ports, start=1) if p in up and up[p][3]}
        self._now, ports = {plan.SWITCH: plan.Switch(stp, priority)}, {}
        for i, p in enumerate(self.ports, start=1):
            if missing := [c for c, d in ((SETTINGS, on), (SWITCHPORT, modes), (DETAIL, trees)) if p not in d]:
                # Members of a port-channel may be left out of the tables of ports: it has their settings.
                ports[i] = portcfg.Port(odd=f"in port-channel {grouped[p]}" if p in grouped else f"not in {' and '.join(missing)}")
                continue
            odd, mode, access, native, allowed, isolated = modes[p]
            takes_part, edge, guard = trees[p]
            s = self._now[p] = plan.State(mode, access, native, allowed, on[p][3], names.get(p, ""), edge, guard, takes_part, isolated)
            plain, tagged = s.carries() if not odd else (None, frozenset())
            ports[i] = portcfg.Port(enabled=s.enabled, name=portcfg.clean_name(s.name), native=plain, tagged=tagged, edge=edge,
                                    guard=guard, stp=takes_part, isolated=isolated,
                                    odd=f"in port-channel {grouped[p]}" if p in grouped else odd)
        return portcfg.Config(ports, vlans(a[VLANS]), stp=stp, priority=priority, tree=stp)

    def fit(self, want, notes):
        if self.read_only:
            return want._replace(tree=want.stp)
        fitted = {}
        for i, p in want.ports.items():
            if s := self._now.get(self.ports[i - 1]):
                name = (p.name or "")[:NAME_MAX].strip()
                p = p._replace(name=name if name and (i, name) not in self._cut_names else portcfg.clean_name(s.name))
            fitted[i] = p
        return want._replace(ports=fitted, tree=want.stp)

    def cannot(self, want, live):
        return plan.refusals(self.ports, want, live, self._now, self.uplink, self._up, self._addressed, self._version, self._mode)

    def _plan(self, want, live):
        return plan.goal(self.ports, want, self._now), want.vlans - live.vlans

    def _back(self, before, now):
        return before

    def not_saved(self, said):
        return not re.search(r"succe(?:ss|eded)", said, re.I)

    # --- commands ---------------------------------------------------------------------------------------------------
    def port_recovery(self, port):
        """The controller's Re-enable, for a port the switch closed."""
        why = "a dry run" if not self.apply_enabled else "no such port" if not 1 <= port <= len(self.ports) else \
            "in SG350_PROTECT" if port in self.protect else "the first config is held" if self.first.held else \
            "" if plan.supported(self._version) else f"not tried on firmware {self._version or 'of an unknown version'}"
        if why:
            log.info("port-recovery port %d: not done (%s)", port, why)
            return
        self._send([f"set interface active {self.ports[port - 1]}"])
        log.info("port-recovery port %d: enabled again", port)

    def clear_counters(self, port):
        if not self.apply_enabled:
            log.info("clear-counters: not done (a dry run)")
        elif port is None or 1 <= port <= len(self.ports):
            self._send(["clear counters" + (f" {self.ports[port - 1]}" if port else "")])
            log.info("clear-counters: %s", f"port {port}" if port else "every port")


def expand(spec):
    """Ports of "gi1-24,te1-4" or "gi1/0/1-24", UniFi port 1 first. Raises ValueError."""
    out = [short(p) for p in portcfg.expand_ports(spec)]
    if bad := [p for p in out if not re.fullmatch(r"(?!po)[a-z]{2}\d[\d/]*", p)]:
        raise ValueError(f"{bad[0]!r} is not a port such as gi1 or te1/0/1")
    return out

"""Read-only backend for a Brocade or Ruckus ICX switch (FastIron) over its SSH command line (docs/fastiron.md).

It shows the switch in the controller (ports, traffic, clients, spanning-tree state, LLDP neighbours) and compares its
VLANs, port names and disabled ports with the controller's config. It never changes the switch: Cli.run() sends nothing
but `show` commands, `enable` and `skip-page-display`.

The parsers are pure functions of the command output, written from recorded output of FastIron 08.0.30 to 08.0.90.
"""

import asyncio
import logging
import os
import re

import asyncssh

import polled
import portcfg
from polled import PolledBackend

log = logging.getLogger("dragoman.fastiron")

SSH_TIMEOUT, TIMEOUT = 30, 60       # seconds; an ICX6450 takes several for the key exchange alone
READ_EVERY = 10                     # seconds: below the 15 between informs, or the rates read 0 (agent/rates.py)
MAX_OUTPUT = 8 * 1024 * 1024        # characters of one command
# FastIron 08.0.30, the last release for the ICX6xxx, offers only these. Behind the current ones, so a newer release
# never uses them.
LEGACY = {"kex_algs": "+diffie-hellman-group14-sha1,diffie-hellman-group1-sha1",
          "encryption_algs": "+aes256-cbc,aes192-cbc,aes128-cbc,3des-cbc",
          "server_host_key_algs": "+ssh-rsa,ssh-dss"}
ALLOWED = re.compile(r"show [a-z0-9\-/ ]+|enable|skip-page-display")
PROMPT = re.compile(r"(?:^|\n)([^\n]{1,120}?)([>#])[ \t]*$")
PAGER = re.compile(r"--More--[^\n\r]*")
CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x07\x0b\x0c\x0e-\x1f]")
REFUSED = re.compile(r"^\s*(Invalid input|Error\b|Not authorized|Incomplete command|Ambiguous input|Unrecognized)", re.I | re.M)
PORT = r"\d+(?:/\d+){0,2}"
STATES = {"FORWARDING": "forwarding", "FORWARD": "forwarding", "LEARNING": "learning", "LISTENING": "discarding", "BLOCKING": "discarding"}
UNITS = {"mbit": 1, "gbit": 1000}
STATE = ("show interfaces", "show interfaces brief", "show mac-address", "show lldp neighbors detail", "show version")


class CliError(ValueError):
    """The switch refused a command or answered something that is not its output."""


# --- the session ----------------------------------------------------------------------------------------------------

def clean(text):
    """Output as a terminal would show it: pager lines wiped, no control characters or padding at line ends."""
    out = []
    for line in CONTROL.sub("", PAGER.sub("\r", text)).replace("\r\n", "\n").split("\n"):
        while "\b" in line:
            line = re.sub(r"[^\b]\b|^\b", "", line)
        out.append(line.rpartition("\r")[2].rstrip() if line.strip("\r ") else "")
    return "\n".join(out)


class Cli:
    """One login on an asyncssh process (anything with stdin.write and an async stdout.read)."""

    def __init__(self, proc, enable_password="", timeout=TIMEOUT):
        self.proc, self.enable_password, self.timeout = proc, enable_password, timeout
        self.buf, self.host = "", None

    async def _until(self, found):
        """Read until found(clean text) is true; its value and the text."""
        paged = 0
        while True:
            text = clean(self.buf)
            if (hit := found(text)):
                self.buf = ""
                return hit, text
            pages = len(PAGER.findall(self.buf))
            if pages > paged:            # skip-page-display was not taken
                paged = pages
                self.proc.stdin.write(" ")
            try:
                chunk = await asyncio.wait_for(self.proc.stdout.read(65536), self.timeout)
            except asyncio.TimeoutError:
                raise ConnectionError("the switch stopped answering") from None
            if not chunk:
                raise ConnectionError("the switch closed the session")
            self.buf += chunk
            if len(self.buf) > MAX_OUTPUT:
                raise CliError("endless output")

    def _prompt(self, text):
        m = PROMPT.search(text)
        return m if m and (self.host is None or m[1].strip() == self.host) else None

    async def start(self):
        m, _ = await self._until(self._prompt)
        self.host = m[1].strip()
        if m[2] == ">":                  # user level: the running config needs the privileged one
            await self._enable()
        try:
            await self.run("skip-page-display")
        except CliError:
            log.debug("fastiron: skip-page-display refused; paging through the output")

    async def _enable(self):
        self._send("enable")
        while True:
            hit, text = await self._until(lambda t: self._prompt(t) or re.search(r"(user ?name|password):[ \t]*$", t, re.I))
            if hit.re is PROMPT:
                if hit[2] == "#":
                    return
                raise CliError("enable refused (FASTIRON_ENABLE_PW)")
            if hit[1].lower() != "password" or not self.enable_password:
                raise CliError("the login is not privileged, and `enable` asks for a "
                               f"{hit[1].lower()} (FASTIRON_ENABLE_PW, docs/fastiron.md)")
            self.proc.stdin.write(self.enable_password + "\n")

    def _send(self, command):
        if not ALLOWED.fullmatch(command):
            raise CliError(f"not sent, as this backend only reads: {command[:60]!r}")
        self.proc.stdin.write(command + "\n")

    async def run(self, command):
        """The command's output, without its echo and the prompt after it. Raises CliError when it is refused."""
        self._send(command)

        def done(text):
            at = text.find(command)
            return self._prompt(text[at + len(command):]) if at >= 0 else None
        m, text = await self._until(done)
        out = text[text.find(command) + len(command):]
        out = out[:PROMPT.search(out).start()].strip("\n")
        if REFUSED.search(out[:400]):
            raise CliError(f"{command}: {out.strip().splitlines()[0][:100]}")
        return out


# --- meaning --------------------------------------------------------------------------------------------------------

def expand(spec):
    """Ports of a list like "1/1/1-48,1/2/1-4" or "1-24", UniFi port 1 first. Raises ValueError."""
    out = []
    for part in spec.split(","):
        m = re.fullmatch(r"((?:\d{1,2}/){0,2})(\d{1,3})(?:-(\d{1,3}))?", part.strip())
        if not m or not int(m[2]) <= int(m[3] or m[2]):
            raise ValueError(f"{part.strip()!r} is not a port or a rising range such as 1/1/1-48")
        out += [f"{m[1]}{n}" for n in range(int(m[2]), int(m[3] or m[2]) + 1)]
    if len(set(out)) != len(out):
        raise ValueError("a port is named twice")
    return out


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


class FastIronBackend(PolledBackend):
    label, docs = "fastiron", "docs/fastiron.md"
    read_only, read_every = True, READ_EVERY
    features = frozenset({"device-ssh"})

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("FASTIRON_PORTS", "auto")
        super().__init__(state_dir, mac, os.environ["FASTIRON_HOST"], [] if spec == "auto" else expand(spec),
                         int(os.environ.get("FASTIRON_UPLINK", "0") or 0), False,
                         os.environ.get("FASTIRON_REPIN", "0") == "1", "FASTIRON_REPIN")
        self.port = int(os.environ.get("FASTIRON_PORT", "22"))
        self.user, self.password = os.environ["FASTIRON_USER"], os.environ["FASTIRON_PW"]
        self.enable_password = os.environ.get("FASTIRON_ENABLE_PW", "")
        self._missing = set()

    async def _ask(self, commands, needed):
        out = {}
        async with self.pins.ssh(self.host, self.port, username=self.user, password=self.password, client_keys=[],
                                 agent_path=None, connect_timeout=SSH_TIMEOUT, login_timeout=SSH_TIMEOUT, **LEGACY) as conn:
            async with conn.create_process(term_type="vt100", term_size=(200, 0), errors="replace") as proc:
                cli = Cli(proc, self.enable_password)
                await cli.start()
                for c in commands:
                    try:
                        out[c] = await cli.run(c)
                    except CliError as exc:
                        if c in needed:
                            raise
                        out[c] = ""
                        if c not in self._missing:   # LLDP not running, say
                            self._missing.add(c)
                            log.info("fastiron: %s: %s; left out", self.host, exc)
        return out

    def _get(self, commands, needed):
        try:
            return asyncio.run(self._ask(commands, needed))
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None

    def _map(self, found):
        """The port map of "auto", made once and logged so it can be checked: every port but the stacking ones."""
        if not self.ports:
            self.ports = [p for p, i in found.items() if not i["stacking"]]
            log.info("fastiron: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))

    def read_state(self):
        a = self._get(STATE, STATE[:2])
        found, short = interfaces(a[STATE[0]]), brief(a[STATE[1]])
        self._map(found)
        trunks = {}
        for p in self.ports:             # a LAG's clients are shown on its lowest port that is up
            trunk = short.get(p, (None, None))[1]
            if trunk and (trunk not in trunks or not found[trunks[trunk]]["up"] and p in found and found[p]["up"]):
                trunks[trunk] = p
        up = uptime(a["show version"])
        return rows(self.ports, found, macs(a["show mac-address"], trunks)), {} if up is None else {"uptime": up}, \
            neighbours(a["show lldp neighbors detail"], self.ports), {}

    def read_config(self):
        wanted = ("show interfaces", "show interfaces brief", "show running-config vlan")
        a = self._get(wanted, wanted)
        found = interfaces(a[wanted[0]])
        self._map(found)
        return config(self.ports, found, brief(a[wanted[1]]), *vlans(a[wanted[2]]))

    def push(self, want, live):
        raise NotImplementedError("read-only")   # never called: apply_enabled is False

    def fit(self, want, notes):
        """How a port is set up as an edge, and the bridge priority, are not read, so not compared."""
        return want._replace(ports={i: p._replace(edge="auto") for i, p in want.ports.items()}, priority=None)

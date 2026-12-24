"""Backend for a Ubiquiti EdgeSwitch over its SSH command line (docs/edgeswitch.md).

  read    ports, traffic, clients, spanning tree, LLDP neighbours, with nothing but `show` commands (Cli)
  write   only with EDGESWITCH_APPLY=1: VLANs, port names and ports on or off (Writer; edgeswitch_plan.py makes the commands).
          A change is read back over a new login, and saved only when it is right; otherwise it is taken back

The parsers are pure functions of the command output, written from recorded output of firmware 1.7, 1.8 and 1.12
and from Ubiquiti's command reference.
"""

import asyncio
import json
import logging
import os
import re
import time

import asyncssh

import clishell
import edgeswitch_plan as plan
import polled
import portcfg
from clishell import CliBackend, CliError

log = logging.getLogger("dragoman.edgeswitch")

PORT = r"0/\d+"                     # slot 0 has the ports; 3/N are aggregations, 4/N and 5/N the switch itself
LAG = r"3/\d+"
COPPER_10G = {"media": "10GE", "speed_caps": 1049071}
ROLES = {"root": "root", "master": "root", "designated": "designated", "alternate": "alternate", "backup": "backup"}
STATES = {"forwarding": "forwarding", "learning": "learning", "discarding": "discarding"}
PORTS, DESCRIPTIONS, STATUS, LAGS, SWITCHPORT = ("show port all", "show interfaces description", "show interfaces status all",
                                                 "show port-channel all", "show interfaces switchport")
COUNTERS, MACS, STP, LLDP = ("show interface counters", "show mac-addr-table", "show spanning-tree mst port summary 0 all",
                             "show lldp remote-device all")
STP_ACTIVE, ENVIRONMENT = "show spanning-tree", "show environment"     # 1.12.2 refuses STP, but answers STP_ACTIVE
STATE = (PORTS, DESCRIPTIONS, STATUS, LAGS, COUNTERS, MACS, STP, STP_ACTIVE, LLDP, ENVIRONMENT, "show sysinfo", "show version")
VLANS, NETWORK = "show vlan brief", "show network"
CONFIG = (PORTS, SWITCHPORT, DESCRIPTIONS, STATUS, LAGS, STP, STP_ACTIVE, VLANS)
SAVE, SAVE_TIME = "write memory confirm", 180       # seconds: the switch may not answer while it saves
READ_BACK = (0, 5, 15)                              # seconds before each try to read a change back
NAME_MAX = 64


class Cli(clishell.Cli):
    allowed = re.compile(r"show [a-z0-9\-/ ]+|enable|terminal length 0")
    prompt = re.compile(r"(?:^|\n)\*?(\([^\n]{1,120}?\)) ?([>#])[ \t]*$")
    pager = re.compile(r"--More-- or \(q\)uit[^\n\r]*")
    refused = re.compile(r"^\s*(% ?\w|Command not found|Incomplete command|Ambiguous command|An invalid|Error\b)", re.I | re.M)
    no_pager, enable_setting, docs = "terminal length 0", "EDGESWITCH_ENABLE_PW", "docs/edgeswitch.md"


class Writer(Cli):
    """The session that changes the switch. Its prompt also names the mode: "(host) (Interface 0/3)#"."""
    allowed = re.compile(r"terminal length 0|enable|configure|vlan database|exit|interface 0/\d+|(?:no )?vlan \d+|(?:no )?shutdown"
                         r"|(?:no )?vlan tagging \d+|vlan pvid \d+|vlan participation (?:include|exclude|auto) \d+"
                         r"|vlan acceptframe (?:all|vlanonly|admituntaggedonly)"
                         r"|description '[^\x00-\x1f'\"\\?!|]{1,%d}'|%s" % (NAME_MAX, SAVE))

    def _prompt(self, text):
        m = self.prompt.search(text)
        return m if m and (self.host is None or m[1].strip() == self.host or m[1].startswith(self.host + " (")) else None


def clean(text):
    return clishell.clean(text, Cli.pager)


def expand(spec):
    """Ports of a list like "0/1-16", UniFi port 1 first. Raises ValueError."""
    out = clishell.expand(spec)
    if wrong := [p for p in out if not re.fullmatch(PORT, p)]:
        raise ValueError(f"{wrong[0]!r} is not a port such as 0/1")
    return out


# --- reading the output ---------------------------------------------------------------------------------------------

def table(text):
    """The rows of a table as {heading: cell}, the heading in lower case. The line of dashes under the headings says where
    each column starts; headings of two lines are joined ("physical status"). A heading may be wider than its dashes, so a
    word belongs to the column it starts in. A "Name..... value" line above the headings is not one of them."""
    out, spans, heads, above = [], [], [], []
    for line in text.splitlines():
        if re.fullmatch(r"-{3,}(?: +-{3,})+ *", line):
            starts = [m.start() for m in re.finditer(r"-+", line)]
            spans = list(zip(starts, starts[1:] + [None]))
            words = [(m.start(), m[0].lower()) for h in above for m in re.finditer(r"\S+", h)]
            heads = [" ".join(w for at, w in words if a <= at and (b is None or at < b)) for a, b in spans]
        elif not line.strip():
            spans, above = [], []
        elif not spans and re.search(r"\.{4,} ", line):
            above = []
        elif spans:
            out.append(dict(zip(heads, (line[a:b].strip() for a, b in spans))))
        else:
            above.append(line)
    return out


def ports(text):
    """{port: state} from `show port all`, in the switch's order."""
    out = {}
    for r in table(text):
        if not re.fullmatch(PORT, r.get("intf", "")):
            continue
        if not {"admin mode", "physical status", "link status"} <= set(r):
            raise CliError("show port all: not the columns this backend knows")
        speed = re.match(r"(\d+(?:\.\d+)?)(G?) (Full|Half)", r["physical status"], re.I)
        out[r["intf"]] = {"enabled": r["admin mode"].lower().startswith("enable"), "up": r["link status"].lower() == "up",
                          "speed": int(float(speed[1]) * (1000 if speed[2] else 1)) if speed else 0,
                          "full": not speed or speed[3].lower() == "full", "type": r.get("type", "")}
    if not out:
        raise CliError("show port all: no ports in the answer")
    return out


def names(descriptions, status):
    """{port: name}. `show interfaces status` cuts a name at 28 characters, so it only fills in for the other."""
    out = {r["port"]: r.get("name", "") for r in table(status) if "port" in r}
    return {**out, **{r["interface"]: r["description"] for r in table(descriptions) if {"interface", "description"} <= set(r)}}


def cages(found, version, status):
    """The ports that are SFP or SFP+ cages. The switch does not say so, but its model does; for a model not known here,
    the kind of module in the port."""
    m = re.search(r"^Machine Model\.+ *(\S+)", version, re.M)
    model = m[1].upper() if m else ""
    if model in ("ES-16-XG", "ES-12F"):
        return {p for p in found if int(p[2:]) <= 12}
    if m := re.match(r"E[SP]-S?(8|16|24|48)\b", model):    # ES-24-250W: 24 copper ports, then the cages
        return {p for p in found if int(p[2:]) > int(m[1])}
    media = {r["port"]: r.get("media type", "") for r in table(status) if "port" in r}
    return {p for p in found if re.search(r"SFP|FX|SX|LX|SR|LR|DAC", media.get(p, ""))}


def lags(text):
    """{aggregation: member ports} from `show port-channel all`. A member after the first has a line of its own."""
    out, lag = {}, None
    for r in table(text):
        first = r.get("log. intf", "")
        lag = first if re.fullmatch(LAG, first) else lag
        if lag and re.fullmatch(PORT, r.get("mbr ports", "")):
            out.setdefault(lag, []).append(r["mbr ports"])
    return out


def counters(text):
    """{port: counters}. Two tables, received and sent; it has no errors or drops."""
    out, heads = {}, []
    for line in text.splitlines():
        f = line.split()
        if f[:1] == ["Port"]:
            heads = [h.lower() for h in f]
        elif heads and f and re.fullmatch(PORT, f[0]):
            row = {h: int(v) for h, v in zip(heads[1:], f[1:]) if v.isdigit()}
            for way, ours in (("in", "rx"), ("out", "tx")):
                if f"{way}octets" not in row:
                    continue
                kinds = {k: row[f"{way}{k}pkts"] for k in ("ucast", "mcast", "bcast") if f"{way}{k}pkts" in row}
                got = {f"{ours}_bytes": row[f"{way}octets"], f"{ours}_multicast": kinds.get("mcast"),
                       f"{ours}_broadcast": kinds.get("bcast"),
                       f"{ours}_packets": sum(kinds.values()) if len(kinds) == 3 else None}
                out.setdefault(f[0], {}).update({k: v for k, v in got.items() if v is not None})
    return out


def macs(text, shown):
    """{port: MAC table entries}, without the switch's own addresses. `shown` is {aggregation: the port to show it on}."""
    out = {}
    for r in table(text):
        address, where, vid = r.get("mac address", ""), r.get("interface", ""), r.get("vlan id", "")
        kind, port = r.get("status", "").lower(), shown.get(where, where)
        if re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address, re.I) and re.fullmatch(PORT, port) and vid.isdigit() \
                and kind not in ("management", "self"):
            out.setdefault(port, []).append({"mac": address.lower(), "vlan": int(vid), "age": 0, "static": kind == "static"})
    return out


def spanning(summary, active):
    """{port: (takes part, role or None, state or None)} from `show spanning-tree mst port summary 0 all`, and for the ports
    it does not have from `show spanning-tree`, which lists only the active ones, instance 0 first."""
    out = {}
    for r in table(summary) + table(active):
        if "interface" in r:
            role, state = r.get("port role", r.get("role", "")), r.get("stp state", r.get("state", ""))
            out.setdefault(r["interface"], (r.get("stp mode", "").lower() != "disabled", ROLES.get(role.lower()),
                                            STATES.get(state.lower())))
    return out


def environment(text):
    """The inform's temperature (the hottest sensor's) and fan fields from `show environment`; only what it has."""
    out, temps = {}, [int(r["temp (c)"]) for r in table(text) if r.get("temp (c)", "").isdigit()]
    if temps:
        out.update(has_temperature=True, general_temperature=max(temps))
    if any("duty level" in r for r in table(text)):
        out["has_fan"] = True
        if m := re.search(r"^Fan Duty Level: *(\d+)%", text, re.M):
            out["fan_level"] = int(m[1])
    return out


def neighbours(text, mapped):
    """The inform's lldp_table: the neighbours that name themselves by a MAC."""
    out = []
    for r in table(text):
        port, chassis = r.get("local interface", ""), r.get("chassis id", "")
        if port in mapped and re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", chassis, re.I):
            idx = mapped.index(port) + 1
            out.append({"chassis_id": chassis.upper(), "is_wired": True, "local_port_idx": idx,
                        "local_port_name": f"Port {idx}", "port_descr": "", "port_id": r.get("port id", "")})
    return out


def uptime(text):
    m = re.search(r"^System Up Time\.+ *(.*)", text, re.M)
    size = {"day": 86400, "hr": 3600, "min": 60, "sec": 1}
    return m and sum(int(n) * size[u] for n, u in re.findall(r"(\d+) (day|hr|min|sec)", m[1])) or None


def _ids(spec):
    """VLAN ids of "1,10,50-51", or portcfg.ALL."""
    if spec.strip().lower() == "all":
        return portcfg.ALL
    out = set()
    for a, b in re.findall(r"(\d+)(?:-(\d+))?", spec):
        out |= set(range(int(a), int(b or a) + 1))
    return portcfg.ALL if len(out) >= 4092 else out


def _switchport(text):
    """[(port, {heading: value})] of `show interfaces switchport`, the headings in lower case."""
    out = []
    for block in re.split(r"^Port: *", text, flags=re.M)[1:]:
        port, _, body = block.partition("\n")
        said, key = {}, None
        for line in body.splitlines():
            head, colon, value = line.partition(":")
            if colon:
                key = head.strip().lower()
                said[key] = value.strip()
            elif key and line.strip():       # a long list goes on on the next line
                said[key] += line.strip()
        out.append((port.strip(), said))
    return out


ONLY_TAGGED = re.compile(r"vlan only|only tagged|^tagged", re.I)


def states(text, found, named):
    """{port: plan.State} of the ports themselves, for the outputs of `show interfaces switchport`, ports() and names()."""
    def ids(said, name):
        return frozenset() if (got := _ids(said.get(f"general mode {name} vlans", ""))) == portcfg.ALL else frozenset(got)
    out = {}
    for port, said in _switchport(text):
        if port not in found:
            continue
        frames = said.get("general mode acceptable frame type", "")
        accept = "tagged" if ONLY_TAGGED.search(frames) else "untagged" if re.search("untagged", frames, re.I) else \
            "all" if re.match("admit all", frames, re.I) else frames
        m = re.match(r"\d+", said.get("general mode pvid", ""))
        out[port] = plan.State(said.get("vlan membership mode", "").split(" ")[0].lower().replace("trunking", "trunk"),
                               int(m[0]) if m else 1, ids(said, "untagged"), ids(said, "tagged"), ids(said, "forbidden"),
                               accept, found[port]["enabled"], named.get(port, ""))
    return out


def switchport(text):
    """{port: (native VLAN or None, tagged VLANs or ALL, what UniFi cannot express)} from `show interfaces switchport`."""
    out = {}
    for port, said in _switchport(text):
        def vid(name):
            m = re.match(r"\d+", said.get(name, ""))
            if not m:
                raise CliError(f"show interfaces switchport: port {port} has no {name!r}")
            return int(m[0])
        mode, odd = said.get("vlan membership mode", "").lower(), ""
        if mode.startswith("access"):
            native, tagged = vid("access mode vlan"), set()
        elif mode.startswith("trunk"):
            native, tagged = vid("trunking mode native vlan"), _ids(said.get("trunking mode vlans enabled", ""))
            if said.get("trunking mode native vlan tagging", "").lower().startswith("enable"):
                odd = f"the native VLAN {native} is sent tagged"
        elif mode.startswith("general"):
            pvid, plain = vid("general mode pvid"), _ids(said.get("general mode untagged vlans", ""))
            tagged = _ids(said.get("general mode tagged vlans", ""))
            only_tagged = ONLY_TAGGED.search(said.get("general mode acceptable frame type", ""))
            native = pvid if not only_tagged and pvid in plain else None
            if more := plain - {native}:
                odd = f"sends VLANs {','.join(map(str, sorted(more)))} untagged" + \
                    (" besides its native one" if native else ", but takes no untagged frames")
        else:
            raise CliError(f"show interfaces switchport: port {port} is in the unknown mode {mode!r}")
        out[port] = (native, tagged if tagged == portcfg.ALL else frozenset(tagged - {native}), odd)
    if not out:
        raise CliError("show interfaces switchport: no ports in the answer")
    return out


def vlans(text):
    """The VLAN ids of `show vlan brief`; None when it was refused."""
    return frozenset(int(r["vlan id"]) for r in table(text) if r.get("vlan id", "").isdigit()) or None


# --- meaning --------------------------------------------------------------------------------------------------------

def config(mapped, found, named, members, trees, switched, ids):
    """The switch's settings as a portcfg.Config."""
    lag_of, out = {p: lag for lag, ps in members.items() for p in ps}, {}
    for idx, name in enumerate(mapped, start=1):
        if name not in found or name not in switched:
            out[idx] = portcfg.Port(odd="not found on the switch")
            continue
        i, (native, tagged, odd) = found[name], switched[name]
        if name in lag_of or "mbr" in i["type"].lower():
            odd = f"in link aggregation {lag_of.get(name, '')}".strip()
        elif i["type"]:
            odd = f"a special port ({i['type']})"
        out[idx] = portcfg.Port(enabled=i["enabled"], name=portcfg.clean_name(named.get(name)), native=native, tagged=tagged,
                                stp=trees.get(name, (True,))[0], odd=odd)
    return portcfg.Config(out, ids)


def rows(mapped, found, named, sfp, count, table_, trees, model):
    out = []
    for idx, name in enumerate(mapped, start=1):
        i = found.get(name)
        if i is None:
            out.append(polled.row(idx, name, False, 0, False, enable=False))
            continue
        _, role, state = trees.get(name, (True, None, None))
        more = COPPER_10G if name not in sfp and "ES-16-XG" in model else {}
        out.append(polled.row(idx, named.get(name) or name, i["up"], i["speed"], name in sfp, i["full"], i["enabled"],
                              table_.get(name, []), count.get(name),
                              **polled.stp_fields(role if state else None, state, 0, False, i["up"]), **more))
    return out


class EdgeSwitchBackend(CliBackend):
    label, docs = "edgeswitch", "docs/edgeswitch.md"
    cli = Cli
    read_only = False
    features = frozenset({"device-ssh", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("EDGESWITCH_PORTS", "auto")
        self.read_only = os.environ.get("EDGESWITCH_READ_ONLY", "0") == "1"
        super().__init__(state_dir, mac, os.environ["EDGESWITCH_HOST"], [] if spec == "auto" else expand(spec),
                         os.environ.get("EDGESWITCH_UPLINK"), os.environ.get("EDGESWITCH_REPIN"), "EDGESWITCH_REPIN",
                         (int(os.environ.get("EDGESWITCH_PORT", "22")), os.environ["EDGESWITCH_USER"],
                          os.environ["EDGESWITCH_PW"], os.environ.get("EDGESWITCH_ENABLE_PW", "")),
                         os.environ.get("EDGESWITCH_APPLY", "0") == "1" and not self.read_only)
        self.protect = portcfg.port_numbers(os.environ.get("EDGESWITCH_PROTECT", ""))
        self.save = os.environ.get("EDGESWITCH_SAVE", "1") == "1"
        self._now, self._up, self._management = {}, set(), None     # as read_config() found them
        self._cut_names = set()      # (port, name) the switch did not store as sent
        # A change under way, the config that failed last and an outstanding save, kept across restarts of the agent
        self._journal = os.path.join(state_dir, "edgeswitch-change.json")
        try:
            with open(self._journal) as fh:
                self._note = dict(json.load(fh))
        except FileNotFoundError:
            self._note = {}
        if self.read_only:
            self.features = frozenset({"device-ssh"})
        else:
            self.limits["max_vlan_count"] = plan.MAX_VLANS

    def _map(self, found):
        """The port map of "auto", made once and logged so it can be checked."""
        if not self.ports:
            self.ports = list(found)
            log.info("edgeswitch: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))
        for name, ports_ in (("EDGESWITCH_UPLINK", {self.uplink or 0}), ("EDGESWITCH_PROTECT", self.protect)):
            if max(ports_, default=0) > len(self.ports):
                raise ValueError(f"{name}={max(ports_)}: only {len(self.ports)} ports are mapped")

    def read_state(self):
        a = self._get(STATE, STATE[:1])
        found = ports(a[PORTS])
        self._map(found)
        shown = {}                       # an aggregation's clients are shown on its first port that is up
        for lag, members in lags(a[LAGS]).items():
            here = [p for p in members if p in self.ports and p in found]
            if here:
                shown[lag] = next((p for p in here if found[p]["up"]), here[0])
        up = uptime(a["show sysinfo"])
        return rows(self.ports, found, names(a[DESCRIPTIONS], a[STATUS]), cages(found, a["show version"], a[STATUS]),
                    counters(a[COUNTERS]), macs(a[MACS], shown), spanning(a[STP], a[STP_ACTIVE]),
                    a["show version"].upper()), \
            {} if up is None else {"uptime": up}, neighbours(a[LLDP], self.ports), environment(a[ENVIRONMENT])

    def read_config(self):
        a = self._get(CONFIG if self.read_only else CONFIG + (NETWORK,), CONFIG[:2])
        found, named = ports(a[PORTS]), names(a[DESCRIPTIONS], a[STATUS])
        self._map(found)
        if not self.read_only:
            self._now = states(a[SWITCHPORT], found, named)
            self._up = {i for i, p in enumerate(self.ports, start=1) if p in found and found[p]["up"]}
            m = re.search(r"^Management VLAN ID\.+ *(\d+)", a[NETWORK], re.M)
            self._management = int(m[1]) if m else None
        # Spanning tree is compared only by the read-only mode: some firmware lists the active ports alone.
        trees = spanning(a[STP], a[STP_ACTIVE]) if self.read_only else {}
        return config(self.ports, found, named, lags(a[LAGS]), trees, switchport(a[SWITCHPORT]), vlans(a[VLANS]))

    def fit(self, want, notes):
        """Edge ports, BPDU guard and the bridge priority are not read, so not compared. When it may write, neither is
        spanning tree, and a port without a name in UniFi keeps the switch's."""
        fitted = {}
        for i, p in want.ports.items():
            p = p._replace(edge="auto", guard=False)
            if not self.read_only:
                port = self.ports[i - 1]
                has = portcfg.clean_name(self._now[port].name) if port in self._now else None
                name = re.sub(r"['!|]", "", p.name or "")[:NAME_MAX].strip()
                p = p._replace(stp=True, name=name if name and (i, name) not in self._cut_names else has)
            fitted[i] = p
        return want._replace(ports=fitted, priority=None)

    # --- write --------------------------------------------------------------------------------------------------
    def _write_note(self, **change):
        """Remember what must survive a restart of the agent; None forgets a key."""
        self._note = {k: v for k, v in {**self._note, **change}.items() if v is not None}
        with open(os.open(self._journal + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(self._note, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(self._journal + ".tmp", self._journal)

    def _reconcile(self, drift=False):
        result = super()._reconcile(drift)
        return self._save() if result is True and self.apply_enabled and self._note.get("unsaved") else result

    def refused(self, want, live):
        out = plan.refusals(self.ports, want, live, self._now, self.uplink, self._up, self._management)
        out += portcfg.protected(want, live, self.protect, "EDGESWITCH_PROTECT")
        lag = [i for i, p in portcfg.parse(self._cfg or "", len(self.ports))[0].ports.items() if p.lag]
        if lag:
            out.append(f"ports {lag} would be in a link aggregation, which the agent does not set")
        if plan.digest(want) == self._note.get("failed"):
            out.append("this config failed on the switch before. Change it in UniFi to try again")
        return out

    def _plan(self, want, live):
        """(the ports' states to reach, the VLANs to make)."""
        return plan.goal(self.ports, want, live, self._now), want.vlans - live.vlans

    def rehearse(self, want, live):
        to, make = self._plan(want, live)
        for command in plan.steps(self._now, to, make):
            log.info("translator: dry run: would send %s", command)

    async def _type(self, commands, timeout):
        said = ""
        async with self._login(Writer) as cli:
            cli.timeout = timeout
            for c in commands:
                log.info("  %s", c)
                said = (await cli.run(c)).strip()
                if said:             # most commands say nothing; what it does say is not known to be an error
                    log.info("  the switch: %s", " / ".join(said.split("\n"))[:300])
        return said

    def _send(self, commands, timeout=clishell.TIMEOUT):
        """Type `commands` in one login; the answer to the last. Raises one of polled.ERRORS."""
        try:
            return asyncio.run(self._type(commands, timeout))
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None

    def push(self, want, live):
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        before = self._now
        if self.read_config() != live or self._now != before:        # somebody is changing it by hand
            log.info("translator: %s changed since it was compared; nothing sent before it is compared again", self.host)
            self._said, self._repair_t = None, 0
            return None
        to, make = self._plan(want, live)
        commands = plan.steps(before, to, make)
        log.info("translator: %d commands for %s", len(commands), self.host)
        self._write_note(before=plan.dump(before), goal=plan.dump(to), made=sorted(make), config=plan.digest(want))
        why = ""
        try:
            self._send(commands)
        except polled.ERRORS as exc:
            why = str(exc)
            log.info("translator: %s: %s", self.host, why)
        try:
            left = portcfg.diff(want, self._read_back())
        except polled.ERRORS as exc:
            log.info("WARNING: %s cannot be read after the change (%s). Nothing was saved: turning the switch off and on brings its "
                     "saved settings back", self.host, exc)
            return None
        names_ = [(i, want.ports[i].name) for i, words, _ in left if words.startswith("name ")]
        if left and len(names_) == len(left) and not why:
            self._cut_names.update(names_)
            log.info("translator: %s stored the names of ports %s differently; left so", self.host, [i for i, _ in names_])
            left = []
        if not left:
            self._write_note(before=None, goal=None, made=None, config=None, failed=None, unsaved=True)
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); taking the change back", self.host,
                 why or "; ".join(f"{w}: {t}" for w, t, _ in left))
        try:
            return False if self._undo() else None
        except polled.ERRORS as exc:
            log.info("WARNING: the old settings of %s are not confirmed (%s). Nothing was saved: turning the switch off and on "
                     "brings its saved settings back", self.host, exc)
            return None

    def _read_back(self):
        """read_config() over a new login, tried again while the network settles."""
        for n, wait in enumerate(READ_BACK, start=1):
            time.sleep(wait)
            try:
                return self.read_config()
            except polled.ERRORS:
                if n == len(READ_BACK):
                    raise

    def _undo(self):
        """Take the change in the journal back: the ports it touched, and the VLANs it made that no other port uses. True once
        the switch runs its old settings; None, and tried again later, when it does not."""
        before, goal, made = plan.load(self._note["before"]), plan.load(self._note["goal"]), set(self._note["made"])
        live, now = self.read_config(), self._now
        touched = {p for p in before if before[p] != goal[p]}
        # A name stays: the switch has no documented command that clears one.
        to = {p: before[p]._replace(name=before[p].name or s.name) if p in touched else s for p, s in now.items()}
        used = {v for s in to.values() for v in s.plain | s.tagged | {s.pvid}}
        drop = (made & (live.vlans or frozenset())) - used
        commands = plan.steps(now, to, drop=drop)
        if commands:
            self._send(commands)
            self._read_back()
        if not plan.same({p: self._now[p] for p in touched}, {p: before[p] for p in touched}):
            log.info("WARNING: %s does not run all of its old settings yet; tried again later", self.host)
            return None
        self._failed()
        log.info("translator: %s runs its settings from before the change again", self.host)
        return True

    def _failed(self):
        """The change in the journal is off the switch: over, and its config is not sent again."""
        self._write_note(before=None, goal=None, made=None, config=None, failed=self._note.get("config"))

    def unsettled(self):
        """Finish a change that was cut off, by a lost connection or a restart of the agent, before anything is compared."""
        if "goal" not in self._note:
            return False
        self.read_config()
        if plan.same(self._now, plan.load(self._note["goal"])):
            log.info("translator: %s runs the change that was cut off", self.host)
            self._write_note(before=None, goal=None, made=None, config=None, unsaved=True)
            return False
        if plan.same(self._now, plan.load(self._note["before"])) and not self._note["made"]:
            # Most likely it was turned off and on after a lockout. Sent again, the config would lock the agent out again.
            log.info("translator: %s is back with its old settings", self.host)
            self._failed()
            return False
        return self._undo() is None

    def _save(self):
        """To flash. None when the switch did not answer: tried again, and until then a restart brings the old settings back."""
        if not self.save:
            log.info("translator: not saved on %s (EDGESWITCH_SAVE=0): a restart of the switch undoes the change", self.host)
        else:
            try:
                said = self._send([SAVE], SAVE_TIME)
                if re.search(r"fail|error|unable|not saved", said, re.I):
                    raise CliError(said.splitlines()[0][:100])
                log.info("translator: saved on %s", self.host)
            except CliError as exc:
                log.info("WARNING: %s runs the new settings but did not save them (%s): save them by hand", self.host, exc)
            except polled.ERRORS as exc:
                log.info("translator: saving on %s failed (%s); tried again", self.host, exc)
                return None
        self._write_note(unsaved=None)
        return True

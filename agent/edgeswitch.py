"""Backend for a Ubiquiti EdgeSwitch over its SSH command line (docs/edgeswitch.md).

  read    ports, traffic, clients, spanning tree, LLDP neighbours, with nothing but `show` commands (Cli)
  write   only with EDGESWITCH_APPLY=1: VLANs, port names and ports on or off (Writer; edgeswitch_plan.py makes the commands).
          A change is read back over a new login, and saved only when it is right; otherwise it is taken back

The parsers are pure functions of the command output, written from recorded output of firmware 1.7, 1.8 and 1.12
and from Ubiquiti's command reference.
"""

import logging
import os
import re

import clishell
import edgeswitch_plan as plan
import polled
import portcfg
from clishell import CliError
from cliwrite import CliWriteBackend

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
                         r"|description '[^\x00-\x1f'\"\\?!|]{1,%d}'|write memory confirm" % NAME_MAX)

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


class EdgeSwitchBackend(CliWriteBackend):
    label, docs = "edgeswitch", "docs/edgeswitch.md"
    cli = Cli
    prefix, writer, plan, save_command = "EDGESWITCH", Writer, plan, "write memory confirm"

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("EDGESWITCH_PORTS", "auto")
        super().__init__(state_dir, mac, os.environ["EDGESWITCH_HOST"], [] if spec == "auto" else expand(spec),
                         os.environ.get("EDGESWITCH_UPLINK"), os.environ.get("EDGESWITCH_REPIN"), "EDGESWITCH_REPIN",
                         (int(os.environ.get("EDGESWITCH_PORT", "22")), os.environ["EDGESWITCH_USER"],
                          os.environ["EDGESWITCH_PW"], os.environ.get("EDGESWITCH_ENABLE_PW", "")),
                         read_only=os.environ.get("EDGESWITCH_READ_ONLY", "0"), apply=os.environ.get("EDGESWITCH_APPLY", "0"),
                         protect=os.environ.get("EDGESWITCH_PROTECT", ""), save=os.environ.get("EDGESWITCH_SAVE", "1"))
        self._management = None      # the VLAN of the switch's own address, as read_config() found it
        if not self.read_only:
            self.limits["max_vlan_count"] = plan.MAX_VLANS

    def _map(self, found):
        """The port map of "auto", made once and logged so it can be checked."""
        if not self.ports:
            self.ports = list(found)
            log.info("edgeswitch: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))
        self._check_map()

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

    def cannot(self, want, live):
        return plan.refusals(self.ports, want, live, self._now, self.uplink, self._up, self._management)

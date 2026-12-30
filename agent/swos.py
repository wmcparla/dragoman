"""MikroTik SwOS Lite backend: a CSS610 behind the UniFi controller, over the API its web page uses (docs/swos.md).

  read     link.b, rstp.b, !stats.b, !dhost.b and sys.b: ports, spanning tree, counters, MAC table, temperature
  write    vlan.b (VLAN membership), fwd.b (VLAN mode, receive and default VLAN), link.b (port name, enabled) and
           rstp.b (spanning tree per port)
  safety   SwOS has no transaction and nothing that undoes a change by itself. So the uplink's untagged VLAN and link
           and the ports in SWOS_PROTECT are never changed, VLANs are widened before the ports move and narrowed after,
           and what was written is read back: when it differs, the agent writes the old settings back

Plain HTTP with digest authentication, which is all SwOS offers: the password does not cross the network, but nothing
is encrypted.
"""

import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import time
import urllib.request

import polled
import portcfg
import webread
from polled import PolledBackend

log = logging.getLogger("dragoman.swos")

TIMEOUT = 10
READ_EVERY = 15          # seconds: the switch's own page asks more often than this
CONFIRM = 30             # seconds a written config has to read back
NAME_MAX = 15            # characters in a port name
STRICT = 2               # VLAN mode: 0 disabled, 1 optional, 2 strict
ANY, ONLY_TAGGED, ONLY_UNTAGGED = 0, 1, 2   # VLAN receive
SPEEDS = (10, 100, 1000, 10000, 200, 2500, 5000)   # other codes: no link
ROLES = ("disabled", "alternate", "root", "designated", "backup")
STATES = ("discarding", "learning", "forwarding", "forwarding")
LINK_FIELDS = ("i01", "i0a", "i02", "i05", "i03", "i16", "i12")   # what the web page sends for its Link tab


# --- the wire format -----------------------------------------------------------------------------------------------

def decode(text):
    """SwOS's "{i01:0x03ff,i0a:['506f','']}" as Python values. Raises ValueError for anything else."""
    def token(m):
        if m[1] is not None:
            return json.dumps(m[1])
        return str(int(m[2], 16)) if m[2] else f'"{m[3]}":'
    return json.loads(re.sub(r"'([^'\\]*)'|\b0x([0-9a-fA-F]+)|\b([A-Za-z]\w*):", token, text))


def encode(value):
    """The same format as the switch's own page writes it."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{k}:{encode(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(map(encode, value)) + "]"
    if isinstance(value, int):
        digits = f"{value:x}"
        return "0x" + "0" * (len(digits) % 2) + digits
    if not re.fullmatch(r"[0-9a-f]*", value):
        raise ValueError(f"{value!r} is not a hex string")
    return f"'{value}'"


def text(value):
    return bytes.fromhex(value).split(b"\0")[0].decode("latin-1")


def bit(mask, i):
    return bool(mask >> i & 1)


def mask_of(indexes):
    return sum(1 << i for i in set(indexes))


class Api:
    """One request per connection, each with a challenge of its own: SwOS keeps few connections and nonces."""

    def __init__(self, host, port, user, password):
        self.host, self.port, self.user, self.password = host, port, user, password

    def _once(self, method, path, body, auth=None):
        headers = {"Content-Type": "text/plain"} if method == "POST" else {}
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        try:
            with webread.deadline(conn):
                conn.request(method, path, body, {**headers, **({"Authorization": auth} if auth else {})})
                r = conn.getresponse()
                answer = r.status, r.getheader("WWW-Authenticate") or "", webread.read(r)
            return answer
        except http.client.HTTPException as exc:
            raise OSError(f"{method} {path}: {type(exc).__name__}") from None
        finally:
            conn.close()

    def _authorization(self, method, path, challenge):
        c = urllib.request.parse_keqv_list(urllib.request.parse_http_list(challenge.partition(" ")[2]))
        if not challenge.lower().startswith("digest ") or not {"realm", "nonce"} <= set(c):
            raise OSError("the switch did not ask for digest authentication")
        digest = lambda s: hashlib.md5(s.encode(), usedforsecurity=False).hexdigest()
        one, two = digest(f"{self.user}:{c['realm']}:{self.password}"), digest(f"{method}:{path}")
        client = secrets.token_hex(8)
        answer = digest(f"{one}:{c['nonce']}:00000001:{client}:auth:{two}")
        return (f'Digest username="{self.user}", realm="{c["realm"]}", nonce="{c["nonce"]}", uri="{path}", '
                f'cnonce="{client}", nc=00000001, qop=auth, response="{answer}"')

    def __call__(self, method, page, value=None):
        """GET a page as Python values, or POST `value` to it. Raises OSError or ValueError."""
        path, body = f"/{page}", None if value is None else encode(value)
        status, challenge, _ = self._once(method, path, "" if method == "POST" else None)
        if status != 401:   # never seen: SwOS asks for a login on every page with settings
            raise OSError(f"{method} {path}: HTTP {status} without a login")
        status, _, raw = self._once(method, path, body, self._authorization(method, path, challenge))
        if status == 401:
            raise PermissionError(f"{self.host} refused the login (SWOS_USER, SWOS_PW)")
        if status != 200:
            raise OSError(f"{method} {path}: HTTP {status}")
        return decode(raw.decode("latin-1")) if method == "GET" else None


# --- the switch's configuration ------------------------------------------------------------------------------------

class Raw:
    """The pages that hold the settings the agent changes, as read. Raises ValueError for a layout it does not know."""

    def __init__(self, fwd, vlan, link, rstp, lacp):
        self.fwd, self.link, self.rstp, self.lacp = fwd, link, rstp, lacp
        try:
            self.count = len(link["i0a"])
            self.members = {v["i01"]: v["i02"] for v in vlan}
            self.igmp = {v["i01"]: v["i03"] for v in vlan}
            lists = [fwd["i15"], fwd["i17"], fwd["i18"], link["i05"], lacp["i03"]]
            numbers = [fwd["i19"], rstp["i01"], *(link[k] for k in LINK_FIELDS if k not in ("i0a", "i05")), link["i06"], link["i15"]]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"not the SwOS Lite settings this backend knows ({exc} missing)") from None
        if not self.count or any(not isinstance(x, list) or len(x) != self.count for x in lists) \
                or not all(isinstance(n, int) for n in (*numbers, *self.members, *self.members.values(), *(n for x in lists for n in x))):
            raise ValueError("not the SwOS Lite settings this backend knows")


def link_up(link, i):
    return bit(link["i06"], i) and not bit(link["i15"], i)   # i15: a link that is paused


def default_name(i, count, sfp):
    """SwOS's own name of port index `i` (from 0), which stands for "no name" in UniFi."""
    return f"SFP{i - (count - sfp) + 1}" if i >= count - sfp else f"Port{i + 1}"


def config(raw, sfp):
    """The switch's configuration as a portcfg.Config. A frame leaves a port untagged when its VLAN is the port's
    default VLAN, and tagged in every other VLAN the port is a member of."""
    out = {}
    for i in range(raw.count):
        mode, receive, default = raw.fwd["i15"][i], raw.fwd["i17"][i], raw.fwd["i18"][i]
        member = {v for v, m in raw.members.items() if bit(m, i)}
        native = default if receive != ONLY_TAGGED and (default in member or mode != STRICT) else None
        tagged, odd = frozenset(member - {default}), []
        if mode != STRICT:
            odd.append(f"VLAN mode is {('disabled', 'optional')[mode] if mode < 2 else mode}, not strict")
        if bit(raw.fwd["i19"], i):
            odd.append("Force VLAN ID is on")
        if receive == ONLY_UNTAGGED and tagged:
            odd.append("tagged frames are dropped on the way in")
        if native is None and default in member:
            odd.append(f"VLAN {default} leaves untagged but is not taken in untagged")
        if raw.lacp["i03"][i]:
            odd.append("in a link aggregation, which the agent does not manage")
        name = text(raw.link["i0a"][i])
        out[i + 1] = portcfg.Port(
            enabled=bit(raw.link["i01"], i), native=native, tagged=tagged, stp=bit(raw.rstp["i01"], i),
            name=None if name == default_name(i, raw.count, sfp) else portcfg.clean_name(name), odd="; ".join(odd))
    return portcfg.Config(out)


def refusals(want, live, raw, uplink, protect=frozenset()):
    """Why `want` must not be sent, in words; empty when it may be. Nothing on SwOS undoes a change that cuts the agent
    off, so what the agent's own traffic needs is not the controller's to change."""
    out = []
    if uplink is None:
        out.append("SWOS_UPLINK is not set, so the port that must stay reachable is not known")
    elif no := portcfg.no_link(uplink, {i + 1 for i in range(raw.count) if link_up(raw.link, i)}, "SWOS_UPLINK"):
        out += no
    else:
        w, have = want.ports[uplink], live.ports[uplink]
        if not w.enabled:
            out.append(f"port {uplink} is the uplink and would be disabled")
        if w.native != have.native:
            out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {have.native} to {w.native}")
        if w.stp != have.stp:
            out.append(f"port {uplink} is the uplink and its spanning tree would be turned {'on' if w.stp else 'off'}")
    out += portcfg.protected(want, live, protect, "SWOS_PROTECT")
    lag = [i + 1 for i, group in enumerate(raw.lacp["i03"]) if group]
    if lag:
        out.append(f"ports {lag} are in a link aggregation: take them out on the switch first")
    for idx, p in want.ports.items():
        if p.native is None and 1 in p.tagged:
            out.append(f"port {idx}: VLAN 1 tagged without an untagged VLAN is not translated")
    return out


def vlan_page(members, igmp):
    return [{"i01": v, "i03": igmp.get(v, 0), "i02": m} for v, m in sorted(members.items()) if m]


def merged(*tables):
    out = {}
    for t in tables:
        for v, m in t.items():
            out[v] = out.get(v, 0) | m
    return out


def target(want, raw, sfp):
    """(VLAN membership, fwd.b, link.b, rstp.b) that make the switch run `want`. Everything on a page that is not a
    setting of the agent's (isolation, mirroring, rate limits, speeds) goes back as it was read."""
    members, now = {}, config(raw, sfp).ports
    receive, default = [], []
    for idx, p in sorted(want.ports.items()):
        for v in p.tagged | ({p.native} if p.native else set()):
            members[v] = members.get(v, 0) | 1 << idx - 1
        have = now[idx]
        if (p.native, p.tagged) == (have.native, have.tagged) and not have.odd:
            # The same VLANs can be written in more than one way: a port that keeps its VLANs keeps its values.
            receive.append(raw.fwd["i17"][idx - 1])
            default.append(raw.fwd["i18"][idx - 1])
            continue
        receive.append(ONLY_TAGGED if p.native is None else ANY if p.tagged else ONLY_UNTAGGED)
        default.append(p.native or 1)
    # "Any" on a port without tagged VLANs is the same in strict mode: not worth a write.
    receive = [ANY if r == ONLY_UNTAGGED and have == ANY else r for r, have in zip(receive, raw.fwd["i17"])]
    fwd = {**raw.fwd, "i15": [STRICT] * raw.count, "i17": receive, "i18": default, "i19": 0}
    # A name on the switch can hold characters a UniFi name loses on the way: it stays unless the two really differ.
    names = [raw.link["i0a"][idx - 1] if p.name == now[idx].name else
             (p.name or default_name(idx - 1, raw.count, sfp)).encode("ascii").hex() for idx, p in sorted(want.ports.items())]
    link = {**{k: raw.link[k] for k in LINK_FIELDS}, "i0a": names,
            "i01": mask_of(i - 1 for i, p in want.ports.items() if p.enabled)}
    return members, fwd, link, {"i01": mask_of(i - 1 for i, p in want.ports.items() if p.stp)}


def operations(want, raw, sfp):
    """[(page, value)] in an order that never leaves a port in a VLAN it is not a member of."""
    members, fwd, link, rstp = target(want, raw, sfp)
    ops, now = [], raw.members
    if fwd != raw.fwd:
        wide = merged(raw.members, members)
        if wide != now:
            ops.append(("vlan.b", vlan_page(wide, raw.igmp)))
            now = wide
        ops.append(("fwd.b", fwd))
    if members != now:
        ops.append(("vlan.b", vlan_page(members, raw.igmp)))
    if any(link[k] != raw.link[k] for k in LINK_FIELDS):
        ops.append(("link.b", link))
    if rstp["i01"] != raw.rstp["i01"]:
        ops.append(("rstp.b", rstp))
    return ops


def written(raw):
    """{page: value} of everything operations() can change, as `raw` has it, in the order restore() writes them."""
    return {"fwd.b": raw.fwd, "vlan.b": vlan_page(raw.members, raw.igmp), "link.b": {k: raw.link[k] for k in LINK_FIELDS},
            "rstp.b": {"i01": raw.rstp["i01"]}}


def restore(want, raw, sfp):
    """[(page, value)] that put back everything operations() can change, whatever part of it was done."""
    members = target(want, raw, sfp)[0]
    return [("vlan.b", vlan_page(merged(raw.members, members), raw.igmp)), *written(raw).items()]


# --- the port table ------------------------------------------------------------------------------------------------

def table(link, rstp, stats, hosts, natives, sfp):
    """`natives` is each port's default VLAN: SwOS Lite's host table does not say which VLAN a MAC address is in."""
    count, macs, rows = len(link["i0a"]), {}, []
    for h in hosts:
        macs.setdefault(h["i02"], []).append(h["i01"])
    for i in range(count):
        wide = lambda low, high: stats[low][i] + (stats[high][i] << 32)
        up = link_up(link, i)
        code = link["i08"][i]
        rx = {"unicast": wide("i05", "i27"), "multicast": wide("i08", "i2b"), "broadcast": wide("i07", "i29")}
        tx = {"unicast": wide("i11", "i28"), "multicast": wide("i13", "i2c"), "broadcast": wide("i14", "i2a")}
        counters = {"rx_bytes": wide("i01", "i02"), "tx_bytes": wide("i0f", "i10"), "rx_packets": sum(rx.values()),
                    "tx_packets": sum(tx.values()), "rx_errors": stats["i1d"][i], "tx_errors": stats["i04"][i],
                    **{f"{way}_{k}": n for way, kinds in (("rx", rx), ("tx", tx)) for k, n in kinds.items()
                       if k != "unicast"}}
        role = ROLES[rstp["i02"][i]] if bit(rstp["i01"], i) and rstp["i02"][i] < len(ROLES) else None
        state = STATES[bit(rstp["i08"], i) + 2 * bit(rstp["i09"], i)]
        rows.append(polled.row(
            i + 1, text(link["i0a"][i]), up, SPEEDS[code] if code < len(SPEEDS) else 0, i >= count - sfp,
            bit(link["i07"], i), bit(link["i01"], i),
            [{"mac": ":".join(re.findall("..", m)), "vlan": natives[i], "static": False, "age": 0}
             for m in macs.get(i, [])], counters,
            **polled.stp_fields(role, state, rstp["i04"][i], bit(rstp["i07"], i), up)))
    return rows


class SwosBackend(PolledBackend):
    label, docs = "swos", "docs/swos.md"
    read_every = READ_EVERY
    features = frozenset({"device-ssh", "stp", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ["SWOS_HOST"], [], int(os.environ.get("SWOS_UPLINK", "0") or 0),
                         os.environ.get("SWOS_APPLY", "0") == "1", False, "")
        self.protect = portcfg.port_numbers(os.environ.get("SWOS_PROTECT", ""))
        self.sfp = int(os.environ.get("SWOS_SFP", "2"))
        self.api = Api(self.host, int(os.environ.get("SWOS_PORT", "80")), os.environ["SWOS_USER"], os.environ["SWOS_PW"])
        self._raw = None

    # --- read ---------------------------------------------------------------------------------------------------
    def read_state(self):
        link, rstp, stats, hosts, sys, fwd = (self.api("GET", p) for p in
                                              ("link.b", "rstp.b", "!stats.b", "!dhost.b", "sys.b", "fwd.b"))
        try:
            rows = table(link, rstp, stats, hosts, fwd["i18"], self.sfp)
            system, env = {"uptime": sys["i01"]}, {}
            if 0 < sys.get("i22", 0) < 128:
                env = {"has_temperature": True, "general_temperature": sys["i22"]}
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError(f"an answer this backend does not know ({type(exc).__name__}: {exc})") from None
        self._found(len(rows))
        return rows, system, [], env

    def _found(self, count):
        """The switch says how many ports it has."""
        if self.uplink and self.uplink > count:
            raise ValueError(f"SWOS_UPLINK={self.uplink}: the switch has {count} ports")
        if any(p > count for p in self.protect):
            raise ValueError(f"SWOS_PROTECT names port {max(self.protect)}: the switch has {count} ports")
        self.ports = [f"port{i}" for i in range(1, count + 1)]

    def read_config(self):
        try:
            self._raw = Raw(*(self.api("GET", p) for p in ("fwd.b", "vlan.b", "link.b", "rstp.b", "lacp.b")))
            self._found(self._raw.count)
            return config(self._raw, self.sfp)
        except (AttributeError, LookupError, TypeError, OverflowError, RecursionError) as exc:   # push() must get to its undo
            raise ValueError(f"an answer this backend does not know ({type(exc).__name__}: {exc})") from None

    def _reconcile(self, drift=False):
        if not self.ports:   # the number of ports comes from the switch
            try:
                self.read_config()
            except polled.ERRORS as exc:
                log.info("swos: cannot read %s (%s)", self.host, exc)
                return None
        return super()._reconcile(drift)

    def fit(self, want, notes):
        """SwOS finds edge ports by itself and has no BPDU guard; the bridge priority is on the page with the switch's
        own address, which the agent does not write."""
        def odd(words, test):
            ports = [i for i, p in want.ports.items() if test(p)]
            if ports:
                notes.append(f"ports {ports}: {words}")
        odd("SwOS always finds edge ports by itself", lambda p: p.edge != "auto")
        odd("SwOS has no BPDU guard", lambda p: p.guard)
        odd(f"name cut to {NAME_MAX} characters", lambda p: p.name and len(p.name) > NAME_MAX)
        if not want.stp:
            notes.append("spanning tree is off in UniFi; left as it is on the switch")
        if want.priority not in (None, 32768):
            notes.append(f"bridge priority {want.priority} is not translated; set it on the switch")

        def port(idx, p):
            name = p.name and p.name[:NAME_MAX].rstrip()
            return p._replace(edge="auto", guard=False,
                              name=None if name == default_name(idx - 1, len(self.ports), self.sfp) else name)
        return want._replace(ports={i: port(i, p) for i, p in want.ports.items()}, priority=None)

    # --- write --------------------------------------------------------------------------------------------------
    def refused(self, want, live):
        return refusals(want, live, self._raw, self.uplink, self.protect)

    def push(self, want, live):
        raw = self._raw
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        ops = operations(want, raw, self.sfp)
        log.info("translator: %d writes for %s", len(ops), self.host)
        try:
            for page, value in ops:
                log.info("  %s %s", page, encode(value))
                self.api("POST", page, value)
            left = self.differs(want, CONFIRM)
        except polled.ERRORS as exc:
            left = f"a write failed: {exc}"
        if not left:
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); writing the old settings back", self.host, left)
        return self._undo(want, live, raw)

    def _unlike(self, live, pages):
        """differs(), and then the pages that do not read back as in `pages`, {page: value}. read_config() shows VLAN Receive only
        as far as UniFi has a word for it, and a switch may answer a write it did not take with 200."""
        end = time.monotonic() + CONFIRM
        while not (left := self.differs(live, max(end - time.monotonic(), 0.01))):
            now = written(self._raw)
            left = ", ".join(f"{page} reads back differently" for page, value in pages.items() if now[page] != value)
            if not left or time.monotonic() >= end:
                break
            time.sleep(2)
        return left

    def _undo(self, want, live, raw):
        """False once the switch runs its settings from before the push again, None when that is not known."""
        for page, value in restore(want, raw, self.sfp):
            try:
                self.api("POST", page, value)
            except polled.ERRORS as exc:
                log.info("translator: %s did not take %s back (%s)", self.host, page, exc)
        left = self._unlike(live, written(raw))
        if left:
            log.info("WARNING: the old settings of %s are not confirmed (%s): check its web page", self.host, left)
            return None
        log.info("translator: %s runs its settings from before the change again", self.host)
        return False

"""Zyxel GS1200 backend: a GS1200-5 or GS1200-8 behind the UniFi controller, through its web page (docs/zyxel.md).

  read     system_data.js (needs no login), link_data.js, VLAN_1Q_List_data.js: uptime, link, speed, packets, VLANs. It has
           no MAC table, spanning tree or byte counters
  write    with ZYXEL_APPLY=1 only: vlan_new.cgi and vlan_del.cgi (802.1Q VLANs), pvid_set.cgi (the untagged VLAN of each
           port). Otherwise _request() refuses, before it connects, everything but the login, the logout and those files
  safety   the switch has no save: a change is kept at once, and turning the switch off does not undo it. So the uplink never
           leaves a VLAN and keeps its untagged one, the ports in ZYXEL_PROTECT are never changed, VLANs are widened before
           the ports move and narrowed after, and what does not read back right is written back

HTTP only, and the login only scrambles the password. The switch lets one user in at a time: the agent logs out after every
visit, and when somebody else is in it leaves them alone and tries again at the next visit.
"""

import ast
import contextlib
import http.client
import logging
import os
import re
import secrets
import string
import time
import urllib.parse

import polled
import portcfg
import webread
from polled import PolledBackend

log = logging.getLogger("dragoman.zyxel")

TIMEOUT = 10
READ_EVERY = 60          # seconds between visits; nobody else can log in during one
CONFIRM = 20             # seconds a written config has to read back
MOST = 32                # VLANs
REFUSED = 600            # seconds without another try after a refused login
READING = frozenset({("POST", "/login.cgi"), ("GET", "/logout.html"), ("GET", "/system_data.js"),
                     ("GET", "/link_data.js"), ("GET", "/VLAN_1Q_List_data.js")})
WRITING = frozenset({("POST", "/vlan_new.cgi"), ("POST", "/vlan_del.cgi"), ("POST", "/pvid_set.cgi")})
PAGE_MAX = 1024 * 1024   # bytes of one page; the real ones are a few KB
PORT_MAX = 16            # more than any GS1200 has
ODD = (*polled.ERRORS, LookupError, TypeError)   # the last two: an answer of another shape
SENT, RECEIVED = (1, 2, 3), (6, 7, 8, 10)   # the columns of Stats that the switch's own page adds up
LETTERS = string.ascii_letters + string.digits


class Busy(OSError):
    """Somebody else is logged in."""


def scramble(password):
    """The password as the login page sends it: each character less the length, between random ones."""
    codes = [ord(c) - len(password) for c in password]
    if any(c < 0 or c > 126 for c in codes):
        raise ValueError("ZYXEL_PW: a character the switch's login page cannot send")
    return "".join(secrets.choice(LETTERS) + chr(c) for c in codes) + secrets.choice(LETTERS)


def value(page, name):
    """The value of `var name = ...;` in a data file: a string, a number or a list. ValueError when it is not there."""
    # Without "=" in the list: else each start on a page of "var x = [var x = [" is searched to the end of the page.
    m = re.search(rf"\bvar\s+{name}\s*=\s*('[^'\n]*'|-?\d+|\[[^=]*?\])\s*;", page)
    if not m:
        raise ValueError(f"no {name} in the data: not a GS1200 this backend knows")
    try:
        return ast.literal_eval(m[1])
    except (SyntaxError, ValueError, MemoryError, RecursionError):   # the last two: nested too deep
        raise ValueError(f"{name} in the data is not readable: not a GS1200 this backend knows") from None


class Web:
    def __init__(self, host, port, password, writes=False):
        self.host, self.port, self.password = host, port, password
        self.allowed = READING | WRITING if writes else READING
        self.refused = 0          # when the switch last refused the login
        self.cookie = None        # of this visit

    def _request(self, method, path, form=None):
        if (method, path) not in self.allowed:
            raise AssertionError(f"{method} {path.partition('?')[0]}: not sent (ZYXEL_APPLY=0, or not a page this backend uses)")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        headers = {"Connection": "close", "Referer": f"http://{self.host}/VLAN_1Q_List.html"}
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if self.cookie:
            headers["Cookie"] = self.cookie
        try:
            with webread.deadline(conn):
                conn.request(method, path, None if form is None else urllib.parse.urlencode(form), headers)
                r = conn.getresponse()
                body = webread.read(r, PAGE_MAX).decode("latin-1")
                self.cookie = (r.getheader("Set-Cookie") or "").partition(";")[0].strip() or self.cookie
        except http.client.HTTPException as exc:
            raise OSError(f"{path}: {type(exc).__name__}") from None
        finally:
            conn.close()
        if r.status != 200:
            raise OSError(f"{path}: HTTP {r.status}")
        if "user is logged in already" in body:
            raise Busy(f"somebody else is logged in to {self.host}, which lets one user in at a time")
        return body

    def system(self):
        """system_data.js, which needs no login."""
        self.cookie = None
        return self._request("GET", "/system_data.js")

    @contextlib.contextmanager
    def visit(self):
        """Log in, yield get(file), log out. Raises OSError or ValueError."""
        if self.refused and time.monotonic() - self.refused < REFUSED:
            raise PermissionError(f"{self.host} refused the login; tried again {REFUSED // 60} minutes after that")
        self.cookie = None
        page = self._request("POST", "/login.cgi", {"password": scramble(self.password)})   # Busy: not our login to end
        if "Incorrect password" in page:
            self.refused = time.monotonic()
            raise PermissionError(f"{self.host} refused the login (ZYXEL_PW)")
        self.refused = 0
        try:
            yield self._file
        finally:
            with contextlib.suppress(OSError):
                self._request("GET", "/logout.html")
            self.cookie = None

    def _file(self, name, form=None):
        body = self._request("GET" if form is None else "POST", f"/{name}", form)
        if 'action="login.cgi"' in body:   # what it answers without a login, with status 200
            raise OSError(f"{self.host} ended the login")
        return body


class Raw:
    """What read_config() read. `vlans` is {id: (member mask, tagged mask)}, `up` the ports with a link."""

    def __init__(self, page, link, count):
        self.count, self.lag = count, bool(value(page, "isTrunkGroupOne") or value(page, "isTrunkGroupTwo"))
        self.pvids = [int(p) for p in value(page, "pvids")[:count]]
        self.vlans = {int(v): (int(m, 16), int(t, 16)) for v, m, t in value(page, "qvlans")}
        self.up = {i for i, s in enumerate(value(link, "portstatus")[:count], 1) if s == "Up"}
        if len(self.pvids) != count or not self.vlans:
            raise ValueError("the switch's lists do not fit together: not a GS1200 this backend knows")


def config(raw):
    """The switch's VLANs as a portcfg.Config."""
    out = {}
    for i, pvid in enumerate(raw.pvids):
        plain = {v for v, (m, t) in raw.vlans.items() if m >> i & 1 and not t >> i & 1}
        tagged = {v for v, (m, t) in raw.vlans.items() if m >> i & 1 and t >> i & 1}
        odd = []
        if pvid not in plain:
            odd.append(f"its PVID {pvid} is not an untagged VLAN of the port")
        if plain - {pvid}:
            odd.append(f"also untagged in VLAN {sorted(plain - {pvid})}")
        out[i + 1] = portcfg.Port(native=pvid, tagged=frozenset(tagged), odd="; ".join(odd))
    return portcfg.Config(out)


def target(want):
    """{VLAN id: (member mask, tagged mask)} of a Config."""
    out = {}
    for idx, p in want.ports.items():
        for v in p.tagged | {p.native}:
            m, t = out.get(v, (0, 0))
            out[v] = (m | 1 << idx - 1, t | (0 if v == p.native else 1 << idx - 1))
    return out


def refusals(want, live, raw, uplink, protect=frozenset()):
    """Why `want` must not be sent, in words; empty when it may be."""
    if not uplink:
        return ["ZYXEL_UPLINK is not set"]
    out = portcfg.no_link(uplink, raw.up, "ZYXEL_UPLINK")
    w, have = want.ports[uplink], live.ports[uplink]
    if w.native != have.native:
        out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {have.native} to {w.native}")
    if have.tagged - w.tagged:
        out.append(f"port {uplink} is the uplink and would leave VLAN {sorted(have.tagged - w.tagged)}")
    more = sorted(v for v, (m, t) in raw.vlans.items() if (m & ~t) >> uplink - 1 & 1 and v != have.native)
    if more:
        out.append(f"port {uplink} is the uplink and is also untagged in VLAN {more}, which UniFi cannot express: change it on the switch")
    out += portcfg.protected(want, live, protect, "ZYXEL_PROTECT")
    if raw.lag:
        out.append("the switch has a link aggregation, which the agent does not manage")
    bare = [i for i, p in want.ports.items() if p.native is None]
    if bare:
        out.append(f"ports {bare}: this switch has no port without an untagged VLAN")
        return out
    new = target(want)
    if 1 not in new:
        out.append("VLAN 1 cannot be deleted, and no port would be left in it")
    if len(set(new) | set(raw.vlans)) > MOST:
        out.append(f"more than {MOST} VLANs")
    return out


def moves(old, new, pvids, new_pvids):
    """[(page, form)] from the VLANs `old` to `new`, both {id: (members, tagged)}: every port is added to its new VLANs, then
    the PVIDs move, then the ports leave the old ones. A port keeps how it is in a VLAN until its PVID has moved."""
    def put(v, masks):
        return "vlan_new.cgi", {"vid": v, "lplist": masks[0], "tpbmp": masks[1]}
    ops, now = [], dict(old)
    for v, (m, t) in sorted(new.items()):
        have_m, have_t = old.get(v, (0, 0))
        wide = (m | have_m, have_t | t & ~have_m)
        if now.get(v) != wide:
            ops.append(put(v, wide))
            now[v] = wide
    if pvids != new_pvids:
        ops.append(("pvid_set.cgi", {f"pvid{i}": p for i, p in enumerate(new_pvids)}))
    for v in sorted(now):
        if v not in new:
            ops.append(("vlan_del.cgi", {"del_vid": v}))
        elif now[v] != new[v]:
            ops.append(put(v, new[v]))
    return ops


def table(page, count):
    status, speeds, stats = (value(page, k) for k in ("portstatus", "speed", "Stats"))
    if min(map(len, (status, speeds, stats))) < count:
        raise ValueError("fewer ports in the data than the switch has")
    rows = []
    for i in range(count):
        m = re.match(r"(\d+)\s*([MG])bps(?:\s+(\w+))?", speeds[i])   # "1000 Mbps Full"; "0 Mbps" without a link
        if not m:
            raise ValueError(f"port {i + 1}: a speed of {speeds[i]!r}")
        rows.append(polled.row(i + 1, f"Port {i + 1}", status[i] == "Up", int(m[1]) * (1000 if m[2] == "G" else 1), False,
                               (m[3] or "Full").lower() != "half", True, (),
                               {"tx_packets": sum(int(stats[i][c]) for c in SENT),
                                "rx_packets": sum(int(stats[i][c]) for c in RECEIVED)},
                               **polled.stp_fields(None, None, 0, False, True)))
    return rows


class ZyxelBackend(PolledBackend):
    label, docs = "zyxel", "docs/zyxel.md"
    read_every = READ_EVERY
    features = frozenset({"device-ssh", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        self.read_only = os.environ.get("ZYXEL_READ_ONLY", "0") == "1"
        apply = os.environ.get("ZYXEL_APPLY", "0") == "1" and not self.read_only
        super().__init__(state_dir, mac, os.environ["ZYXEL_HOST"], [], int(os.environ.get("ZYXEL_UPLINK") or 0), apply, False, "")
        if self.read_only:   # the controller then offers no VLANs, which would change nothing
            self.features = frozenset({"device-ssh"})
        self.protect = portcfg.port_numbers(os.environ.get("ZYXEL_PROTECT", ""))
        self.limits["max_vlan_count"] = MOST
        self.web = Web(self.host, int(os.environ.get("ZYXEL_PORT", "80")), os.environ["ZYXEL_PW"], apply)
        self._raw = None

    # --- read ---------------------------------------------------------------------------------------------------
    def _found(self, page):
        """The switch says what it is and how many ports it has."""
        count = int(value(page, "Max_port"))
        if not 0 < count <= PORT_MAX:
            raise ValueError(f"{count} ports: not a GS1200 this backend knows")
        for name, ports in (("ZYXEL_UPLINK", {self.uplink or 0}), ("ZYXEL_PROTECT", self.protect)):
            if max(ports, default=0) > count:
                raise ValueError(f"{name} names port {max(ports)}: the switch has {count} ports")
        if not self.ports:
            self._hardware = value(page, "model_name"), value(page, "sys_fmw_ver")
            log.info("zyxel: %s is a %s on firmware %s with %d ports", self.host, *self._hardware, count)
        self.ports = [f"port{i}" for i in range(1, count + 1)]

    def read_state(self):
        system = self.web.system()
        self._found(system)
        with self.web.visit() as get:
            page = get("link_data.js")
        return table(page, len(self.ports)), {"uptime": int(value(system, "system_uptime"))}, [], {}

    def read_config(self):
        if not self.ports:
            self._found(self.web.system())
        with self.web.visit() as get:
            self._raw = Raw(get("VLAN_1Q_List_data.js"), get("link_data.js"), len(self.ports))
        return config(self._raw)

    def fit(self, want, notes):
        """What the switch or the agent has no setting for compares as equal."""
        def odd(words, test):
            ports = [i for i, p in want.ports.items() if test(p)]
            if ports:
                notes.append(f"ports {ports}: {words}")
        odd("the switch has no port names; the name is in UniFi only", lambda p: p.name)
        odd("the switch has no BPDU guard", lambda p: p.guard)
        odd("switching a port off is not translated; it stays on, in the VLANs it has", lambda p: not p.enabled)
        live = config(self._raw)
        ports = {}
        for i, p in want.ports.items():
            if not p.enabled:   # the controller's "disabled" also takes the port out of every VLAN
                p = p._replace(enabled=True, native=live.ports[i].native, tagged=live.ports[i].tagged)
            ports[i] = p._replace(name=None, edge="auto", guard=False, stp=True)
        return want._replace(priority=None, ports=ports)

    # --- write --------------------------------------------------------------------------------------------------
    def _reconcile(self, drift=False):
        if not self.ports:   # the number of ports comes from the switch
            try:
                self.read_config()
            except polled.ERRORS as exc:
                log.info("zyxel: cannot read %s (%s)", self.host, exc)
                return True if self.read_only else None
        result = super()._reconcile(drift)
        return True if self.read_only else result   # nothing is ever sent, whatever the comparison said

    def refused(self, want, live):
        return refusals(want, live, self._raw, self.uplink, self.protect)

    def _operations(self, want):
        return moves(self._raw.vlans, target(want), self._raw.pvids, [want.ports[i].native for i in range(1, self._raw.count + 1)])

    def rehearse(self, want, live):
        for page, form in self._operations(want):
            log.info("  would send %s %s", page, urllib.parse.urlencode(form))

    def _send(self, ops):
        with self.web.visit() as get:
            for page, form in ops:
                log.info("  %s %s", page, urllib.parse.urlencode(form))
                alert = re.search(r'alert\("([^"]*)"\)', get(page, form))
                if alert and "<title>Message</title>" in alert.string:
                    raise ValueError(f"{page}: {alert[1]}")

    def push(self, want, live):
        if not self.apply_enabled:
            raise AssertionError("not sent (ZYXEL_APPLY=0)")
        raw = self._raw
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        ops = self._operations(want)
        log.info("translator: %d writes for %s", len(ops), self.host)
        try:
            self._send(ops)
            left = self.differs(want, CONFIRM)
        except ODD as exc:
            left = f"a write failed: {exc}"
        if not left:
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); writing the old settings back", self.host, left)
        return self._undo(raw)

    def _undo(self, raw):
        """False once the switch runs its settings from before the push again, None when that is not known."""
        end, sent = time.monotonic() + CONFIRM, False
        while True:
            try:
                self.read_config()
                if (self._raw.vlans, self._raw.pvids) == (raw.vlans, raw.pvids):
                    log.info("translator: %s runs its settings from before the change again", self.host)
                    return False
                if not sent:
                    self._send(moves(self._raw.vlans, raw.vlans, self._raw.pvids, raw.pvids))
                    sent = True
                    continue
            except ODD as exc:
                log.info("translator: undoing on %s: %s", self.host, exc)
            if time.monotonic() >= end:
                log.info("WARNING: the old settings of %s are not confirmed, and turning it off and on does not bring them "
                         "back: compare its VLAN page. Before the change: PVIDs %s, VLANs %s", self.host, raw.pvids, raw.vlans)
                return None
            time.sleep(2)

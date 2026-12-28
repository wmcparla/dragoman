"""TP-Link Easy Smart backend: a TL-SG108PE behind the UniFi controller, through its web pages (docs/tplink.md).

  read     PortSettingRpm, PortStatisticsRpm: link, speed, packets. It has no MAC table, spanning tree or byte counters
  write    qvlanSet.cgi (802.1Q VLANs), vlanPvidSet.cgi (the untagged VLAN of a port), port_setting.cgi (disabled)
  safety   a change runs at once but survives a restart only when it is saved. It is saved once it reads back right, so
           a change that cuts the agent off is undone by turning the switch off and on. The uplink's untagged VLAN and
           link and the ports in TPLINK_PROTECT are never changed, and VLANs are widened before the ports move and
           narrowed after
  read-only  with TPLINK_READ_ONLY=1 none of the writes: ReadOnlyWeb asks for the login and the pages in READING only

HTTP only, and the login sends the password in clear text. The switch remembers a login by address, or by a cookie as a
TL-SG108PE 5.0 does: the agent logs out after every visit, so nothing else at its address is let in.
"""

import contextlib
import http.client
import logging
import os
import re
import time
import urllib.parse

import polled
import portcfg
import webread
from polled import PolledBackend

log = logging.getLogger("dragoman.tplink")

TIMEOUT = 10
SILENT = 3               # the same, for a VLAN change on a switch that has left one unanswered
READ_EVERY = 30          # seconds between visits
CONFIRM = 20             # seconds a written config has to read back
REFUSED = 600            # seconds without another try after a refused login
SPEEDS = {2: 10, 3: 10, 4: 100, 5: 100, 6: 1000}   # spd_act; 0: no link
PAGE_MAX = 1024 * 1024   # bytes of one page; the real ones are a few KB
PORT_MAX, VLAN_MAX = 64, 4094   # more than any of these switches has
HALF = (2, 4)
WITH_FLOW = (1, 6)       # speed settings for which the page sends flow control: auto and 1000M
UNTAGGED, TAGGED, OUT = 0, 1, 2   # selType_N
# The page a browser sends each change from.
FORMS = {"/qvlanSet.cgi": "Vlan8021QRpm.htm", "/vlanPvidSet.cgi": "Vlan8021QPvidRpm.htm",
         "/port_setting.cgi": "PortSettingRpm.htm", "/savingconfig.cgi": "SavingConfigRpm.htm"}
# All a read needs. The switch takes changes as GET requests too (qvlanSet.cgi?...), so the method says nothing.
READING = frozenset({("POST", "/logon.cgi"), ("GET", "/Logout.htm"), ("GET", "/Vlan8021QRpm.htm"),
                     ("GET", "/Vlan8021QPvidRpm.htm"), ("GET", "/PortSettingRpm.htm"), ("GET", "/PortStatisticsRpm.htm")})


def numbers(page, key):
    """The list `key:[1,0x8]` of a page's data. Raises ValueError when it is not there."""
    # Without "[" in the list: else each start on a page of "key:[key:[" is searched to the end of the page.
    m = re.search(rf"\b{key}:\s*\[([^\[\]]*)\]", page)
    if not m:
        raise ValueError(f"no {key} on the page: not an Easy Smart switch this backend knows")
    return [int(x, 0) for x in m[1].split(",") if x.strip()]


def number(page, key):
    m = re.search(rf"\b{key}:\s*(\d+)", page)
    if not m:
        raise ValueError(f"no {key} on the page: not an Easy Smart switch this backend knows")
    return int(m[1])


def strings(page, key):
    m = re.search(rf"\b{key}:\s*\[((?:'[^']*'|[^'\[\]])*)\]", page)
    return re.findall(r"'([^']*)'", m[1]) if m else []


class Web:
    def __init__(self, host, port, user, password):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.refused = 0          # when the switch last refused the login
        self.cookie = None        # of this visit; older hardware sends none and goes by address
        self.silent = False       # it has carried out a VLAN change without an answer

    def _request(self, method, path, form=None):
        page = path.partition("?")[0]
        conn = http.client.HTTPConnection(self.host, self.port,
                                          timeout=SILENT if self.silent and page == "/qvlanSet.cgi" else TIMEOUT)
        # It answers no request without one.
        headers = {"Referer": f"http://{self.host}/{FORMS.get(page, '')}"}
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
        except http.client.HTTPException as exc:   # what it does for a page it does not have
            raise OSError(f"{page}: {type(exc).__name__}") from None
        finally:
            conn.close()
        if r.status != 200 and not (r.status == 401 and "logonInfo" in body):   # firmware from 2017: its login page
            raise OSError(f"{page}: HTTP {r.status}")
        return body

    @contextlib.contextmanager
    def visit(self):
        """Log in, yield get(path, **query), log out. Raises OSError or ValueError."""
        if self.refused and time.monotonic() - self.refused < REFUSED:
            raise PermissionError(f"{self.host} refused the login; tried again {REFUSED // 60} minutes after that")
        self.cookie = None
        page = self._request("POST", "/logon.cgi", {"username": self.user, "password": self.password, "cpassword": "",
                                                    "logon": "Login"})
        m = re.search(r"logonInfo\s*=\s*new Array\(\s*(\d+)", page)
        code = int(m[1]) if m else 0
        if code in (1, 2):
            self.refused = time.monotonic()
            raise PermissionError(f"{self.host} refused the login (TPLINK_USER, TPLINK_PW)")
        if code:
            raise OSError(f"{self.host} did not let the agent in (code {code}: perhaps too many logins)")
        self.refused = 0
        try:
            yield self._page
        finally:
            with contextlib.suppress(OSError):
                self._request("GET", "/Logout.htm")
            self.cookie = None

    def _page(self, path, form=None, **query):
        body = self._request("GET" if form is None else "POST",
                             f"/{path}" + ("?" + urllib.parse.urlencode(query) if query else ""), form)
        if "logonInfo" in body:
            raise OSError(f"{self.host} ended the login")
        return body


class ReadOnlyWeb(Web):
    """Web that refuses, before it connects, everything but READING. A query makes a path another one."""

    def _request(self, method, path, form=None):
        if (method, path) not in READING:
            raise AssertionError(f"{method} {path.partition('?')[0]}: not sent (TPLINK_READ_ONLY=1)")
        return super()._request(method, path, form)


# --- the switch's configuration ------------------------------------------------------------------------------------

class Raw:
    """What read_config() read. `vlans` is {id: (name, untagged mask, tagged mask)}."""

    def __init__(self, vlan, pvid, port):
        if number(vlan, "state") != 1:
            raise ValueError("802.1Q VLAN is off on the switch; turn it on there first (that deletes its port-based VLANs)")
        self.count, self.most = number(vlan, "portNum"), number(vlan, "maxVids")
        ids, plain, tagged = (numbers(vlan, k) for k in ("vids", "untagMbrs", "tagMbrs"))
        if len(ids) > VLAN_MAX:
            raise ValueError(f"{len(ids)} VLANs: not an Easy Smart switch this backend knows")
        names = strings(vlan, "names")
        self.pvids, self.lags = numbers(pvid, "pvids"), numbers(vlan, "lagIds")
        self.state, self.speed, self.flow, self.actual = (numbers(port, k)[:self.count] for k in ("state", "spd_cfg", "fc_cfg", "spd_act"))
        if not len(ids) == len(plain) == len(tagged) == len(names) or \
                any(len(x) != self.count for x in (self.pvids, self.lags, self.state, self.speed, self.flow, self.actual)):
            raise ValueError("the switch's lists do not fit together: not an Easy Smart switch this backend knows")
        self.vlans = {v: (n, u, t) for v, n, u, t in zip(ids, names, plain, tagged)}


def config(raw):
    """The switch's configuration as a portcfg.Config."""
    out = {}
    for i in range(raw.count):
        plain = {v for v, (_, u, _) in raw.vlans.items() if u >> i & 1}
        tagged = {v for v, (_, _, t) in raw.vlans.items() if t >> i & 1}
        pvid, odd = raw.pvids[i], []
        if pvid not in plain:
            odd.append(f"its PVID {pvid} is not an untagged VLAN of the port")
        if plain - {pvid}:
            odd.append(f"also untagged in VLAN {sorted(plain - {pvid})}")
        if raw.lags[i]:
            odd.append("in a link aggregation, which the agent does not manage")
        out[i + 1] = portcfg.Port(enabled=raw.state[i] == 1, native=pvid, tagged=frozenset(tagged), odd="; ".join(odd))
    return portcfg.Config(out)


def target(want):
    """{VLAN id: (untagged mask, tagged mask)} of a Config."""
    out = {}
    for idx, p in want.ports.items():
        for v in p.tagged | {p.native}:
            u, t = out.get(v, (0, 0))
            out[v] = (u | 1 << idx - 1, t) if v == p.native else (u, t | 1 << idx - 1)
    return out


def refusals(want, live, raw, uplink, protect=frozenset()):
    """Why `want` must not be sent, in words; empty when it may be."""
    out = portcfg.no_link(uplink, {i for i, speed in enumerate(raw.actual, start=1) if speed in SPEEDS}, "TPLINK_UPLINK")
    w, have = want.ports[uplink], live.ports[uplink]
    if not w.enabled:
        out.append(f"port {uplink} is the uplink and would be disabled")
    if w.native != have.native:
        out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {have.native} to {w.native}")
    out += portcfg.protected(want, live, protect, "TPLINK_PROTECT")
    lag = [i + 1 for i, group in enumerate(raw.lags) if group]
    if lag:
        out.append(f"ports {lag} are in a link aggregation: take them out on the switch first")
    bare = [i for i, p in want.ports.items() if p.native is None]
    if bare:
        out.append(f"ports {bare}: this switch has no port without an untagged VLAN")
    elif len(set(target(want)) | set(raw.vlans)) > raw.most:
        out.append(f"more than {raw.most} VLANs")
    return out


def set_vlan(raw, vid, plain, tagged):
    sel = {f"selType_{i + 1}": UNTAGGED if plain >> i & 1 else TAGGED if tagged >> i & 1 else OUT for i in range(raw.count)}
    name = raw.vlans[vid][0] if vid in raw.vlans else f"VLAN{vid}"
    return "qvlanSet.cgi", {"vid": vid, "vname": name, **sel, "qvlan_add": "Add/Modify"}


def took(query, vlans):
    """Whether `vlans`, a Raw's, shows what a qvlanSet.cgi with `query` asked for."""
    if "qvlan_del" in query:
        return query["selVlans"] not in vlans
    sel = [query[k] for k in sorted((k for k in query if k.startswith("selType_")), key=lambda k: int(k[8:]))]
    return vlans.get(query["vid"], ())[1:] == tuple(sum(1 << i for i, s in enumerate(sel) if s == kind) for kind in (UNTAGGED, TAGGED))


def moves(old, new, raw, pvids, new_pvids):
    """[(page, query)] from the VLANs `old` to `new`, both {id: (untagged, tagged)}: every port is added to its new VLANs,
    then its PVID moves, then it leaves the old ones."""
    ops, now = [], dict(old)
    for v, (u, t) in sorted(new.items()):
        have_u, have_t = old.get(v, (0, 0))
        wide = (u | have_u & ~t, t | have_t & ~u)
        if now.get(v) != wide:
            ops.append(set_vlan(raw, v, *wide))
            now[v] = wide
    for v in sorted(set(new_pvids)):
        mask = sum(1 << i for i, p in enumerate(new_pvids) if p == v and pvids[i] != v)
        if mask:
            ops.append(("vlanPvidSet.cgi", {"pbm": mask, "pvid": v}))
    for v in sorted(now):
        if v not in new and v != 1:
            ops.append(("qvlanSet.cgi", {"selVlans": v, "qvlan_del": "Delete"}))
        elif now[v] != new.get(v, (0, 0)):
            ops.append(set_vlan(raw, v, *new.get(v, (0, 0))))   # VLAN 1 cannot be deleted
    return ops


def set_state(raw, idx, on):
    speed = raw.speed[idx - 1]
    flow = {"flowcontrol": raw.flow[idx - 1]} if speed in WITH_FLOW else {}
    return "port_setting.cgi", {"portid": idx, "state": int(on), "speed": speed, **flow, "apply": "Apply"}


def operations(want, raw):
    """[(page, query)] that make the switch run `want`."""
    ports = [want.ports[i] for i in range(1, raw.count + 1)]
    ops = moves({v: (u, t) for v, (_, u, t) in raw.vlans.items()}, target(want), raw, raw.pvids, [p.native for p in ports])
    return ops + [set_state(raw, i, p.enabled) for i, p in enumerate(ports, 1) if p.enabled != (raw.state[i - 1] == 1)]


def restore(now, raw):
    """[(page, query)] from what the switch runs `now` back to `raw`, both Raw."""
    ops = moves({v: (u, t) for v, (_, u, t) in now.vlans.items()}, {v: (u, t) for v, (_, u, t) in raw.vlans.items()},
                raw, now.pvids, raw.pvids)
    return ops + [set_state(raw, i + 1, raw.state[i] == 1) for i in range(raw.count) if now.state[i] != raw.state[i]]


# --- the port table ------------------------------------------------------------------------------------------------

def table(port, stats, count):
    state, actual, setting = (numbers(port, k) for k in ("state", "spd_act", "spd_cfg"))
    packets = numbers(stats, "pkts")   # per port: sent, sent with errors, received, received with errors
    if min(len(state), len(actual), len(setting), len(packets) // 4) < count:
        raise ValueError("fewer ports on the page than the switch has")
    rows = []
    for i in range(count):
        tx, tx_bad, rx, rx_bad = packets[4 * i:4 * i + 4]
        rows.append({**polled.row(i + 1, f"Port {i + 1}", actual[i] in SPEEDS, SPEEDS.get(actual[i], 0), False,
                                  actual[i] not in HALF, state[i] == 1, (),
                                  {"tx_packets": tx, "tx_errors": tx_bad, "rx_packets": rx, "rx_errors": rx_bad},
                                  **polled.stp_fields(None, None, 0, False, True)), "autoneg": setting[i] == 1})
    return rows


class TplinkBackend(PolledBackend):
    label, docs = "tplink", "docs/tplink.md"
    read_every = READ_EVERY
    features = frozenset({"device-ssh", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        self.read_only = os.environ.get("TPLINK_READ_ONLY", "0") == "1"
        super().__init__(state_dir, mac, os.environ["TPLINK_HOST"], [], int(os.environ["TPLINK_UPLINK"]),
                         os.environ.get("TPLINK_APPLY", "0") == "1" and not self.read_only, False, "")
        if self.read_only:   # the controller then offers no VLANs, which would change nothing
            self.features = frozenset({"device-ssh"})
        self.protect = portcfg.port_numbers(os.environ.get("TPLINK_PROTECT", ""))
        self.limits["max_vlan_count"] = 32
        self.web = (ReadOnlyWeb if self.read_only else Web)(
            self.host, int(os.environ.get("TPLINK_PORT", "80")), os.environ["TPLINK_USER"], os.environ["TPLINK_PW"])
        self._raw, self._unsaved = None, False

    # --- read ---------------------------------------------------------------------------------------------------
    def read_state(self):
        with self.web.visit() as get:
            if not self.ports:
                self._found(number(get("Vlan8021QRpm.htm"), "portNum"))
            port, stats = get("PortSettingRpm.htm"), get("PortStatisticsRpm.htm")
        return table(port, stats, len(self.ports)), {}, [], {}

    def _found(self, count):
        """The switch says how many ports it has."""
        if count > PORT_MAX:
            raise ValueError(f"{count} ports: not an Easy Smart switch this backend knows")
        if self.uplink > count:
            raise ValueError(f"TPLINK_UPLINK={self.uplink}: the switch has {count} ports")
        if any(p > count for p in self.protect):
            raise ValueError(f"TPLINK_PROTECT names port {max(self.protect)}: the switch has {count} ports")
        self.ports = [f"port{i}" for i in range(1, count + 1)]

    def _read_raw(self, get):
        raw = Raw(get("Vlan8021QRpm.htm"), get("Vlan8021QPvidRpm.htm"), get("PortSettingRpm.htm"))
        self._found(raw.count)
        return raw

    def read_config(self):
        with self.web.visit() as get:
            self._raw = self._read_raw(get)
        return config(self._raw)

    def fit(self, want, notes):
        """What the switch has no setting for compares as equal."""
        def odd(words, test):
            ports = [i for i, p in want.ports.items() if test(p)]
            if ports:
                notes.append(f"ports {ports}: {words}")
        odd("the switch has no port names; the name is in UniFi only", lambda p: p.name)
        odd("the switch has no BPDU guard", lambda p: p.guard)
        live = config(self._raw)
        ports = {}
        for i, p in want.ports.items():
            if not p.enabled:   # the controller's "disabled" also takes the port out of every VLAN
                p = p._replace(native=live.ports[i].native, tagged=live.ports[i].tagged)
            ports[i] = p._replace(name=None, edge="auto", guard=False, stp=True)
        return want._replace(priority=None, ports=ports)

    # --- write --------------------------------------------------------------------------------------------------
    def _reconcile(self, drift=False):
        if not self.ports:   # the number of ports comes from the switch
            try:
                self.read_config()
            except polled.ERRORS as exc:
                log.info("tplink: cannot read %s (%s)", self.host, exc)
                return True if self.read_only else None
        result = super()._reconcile(drift)
        if self.read_only:
            return True   # nothing is ever sent, whatever the comparison said
        return self._save() if result is True and self._unsaved else result

    def _send(self, ops):
        """In one visit, or a new one after each change that got no answer."""
        ops = list(ops)
        while ops:
            silent = None
            with self.web.visit() as get:
                while ops and not silent:
                    page, query = ops.pop(0)
                    log.info("  %s %s", page, urllib.parse.urlencode(query))
                    try:
                        answer = get(page, **query)
                    except TimeoutError:
                        if page != "qvlanSet.cgi":
                            raise
                        silent = query   # a TL-SG108PE 5.0 carries it out and never answers: its table tells
                        continue
                    tip = re.search(r'var tip\s*=\s*"([^"]*)"', answer)
                    if tip and tip[1] and "success" not in tip[1].lower():
                        raise ValueError(f"{page}: {tip[1]}")
            if silent:
                if not took(silent, self._read_patiently(lambda raw, asked=silent: took(asked, raw.vlans)).vlans):
                    raise OSError("qvlanSet.cgi: no answer, and the VLAN is not as asked")
                log.info("  no answer, but the switch's table shows the change")
                self.web.silent = True   # no use in waiting long for the next ones

    def _read_patiently(self, enough=lambda raw: True):
        """The switch's Raw, read again for up to CONFIRM seconds until it answers and `enough(raw)`. The last one read
        otherwise; raises one of polled.ERRORS when there was none."""
        end, raw, failed = time.monotonic() + CONFIRM, None, None
        while True:
            try:
                with self.web.visit() as get:
                    raw = self._read_raw(get)
                if enough(raw):
                    return raw
            except polled.ERRORS as exc:
                failed = exc
            if time.monotonic() >= end:
                if raw is None:
                    raise failed
                return raw
            time.sleep(2)

    def refused(self, want, live):
        return refusals(want, live, self._raw, self.uplink, self.protect)

    def push(self, want, live):
        if self.read_only:
            raise AssertionError("not sent (TPLINK_READ_ONLY=1)")
        raw = self._raw
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        ops = operations(want, raw)
        log.info("translator: %d writes for %s", len(ops), self.host)
        try:
            self._send(ops)
            left = self.differs(want, CONFIRM)
        except polled.ERRORS as exc:
            left = f"a write failed: {exc}"
        if not left:
            self._unsaved = True
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); writing the old settings back", self.host, left)
        return self._undo(live, raw)

    def _save(self):
        """To flash. None when it did not work: tried again, and until then a restart brings the old settings back."""
        try:
            with self.web.visit() as get:
                done = "Operation successful" in get("savingconfig.cgi", {"action_op": "save"})
        except polled.ERRORS as exc:
            log.info("translator: saving on %s failed (%s)", self.host, exc)
            return None
        if not done:
            log.info("WARNING: %s runs the new settings but did not save them", self.host)
            return None
        self._unsaved = False
        log.info("translator: saved on %s", self.host)
        return True

    def _undo(self, live, raw):
        """False once the switch runs its settings from before the push again, None when that is not known."""
        try:
            self._send(restore(self._read_patiently(), raw))
        except (*polled.ERRORS, LookupError) as exc:      # LookupError: it says now that it has fewer ports
            log.info("translator: %s did not take the old settings back (%s)", self.host, exc)
        # Without what UniFi cannot express, an odd port would count as different from itself.
        left = "" if self._same(raw) else self.differs(live, CONFIRM)
        if left:
            log.info("WARNING: the old settings of %s are not confirmed (%s). Nothing was saved: turning the switch off "
                     "and on brings them back", self.host, left)
            return None
        log.info("translator: %s runs its settings from before the change again", self.host)
        return False

    def _same(self, raw):
        try:
            self.read_config()
        except polled.ERRORS:
            return False
        now = self._raw
        return (now.vlans, now.pvids, now.state) == (raw.vlans, raw.pvids, raw.state)

"""Netgear GS308Ev4 backend: a small Netgear Plus switch behind the UniFi controller, through its web page (docs/netgear_web.md).

  read     dashboard.cgi (model, firmware, port names, link, speed), portStatistics.cgi (bytes per port) and vlan.cgi (the VLANs, when
           the switch is in its Basic 802.1Q mode). It shows no MAC table, LLDP, packet counters or uptime
  write    with NETGEAR_WEB_APPLY=1 only: 8021qBasic.cgi (a new VLAN; the VLANs of all ports in one form) and port_status.cgi (a port's
           name, on or off). Otherwise _request() refuses, before it connects, everything but the login, the logout and those pages
  safety   the switch keeps a change at once, and turning it off does not undo it. So the uplink and the ports in NETGEAR_WEB_PROTECT
           never change, no VLAN is deleted, the VLAN mode is never touched (that deletes every VLAN), nothing is sent when the pages
           changed since they were compared, and of a change that does not read back right only its own settings are written back
  login    HTTP only: the MD5 of the password mixed with a number from the login page. The switch lets a few users in at a time and
           locks the login for a while after wrong passwords, so the agent logs out after every visit and waits after a refused one
"""

import contextlib
import hashlib
from html.parser import HTMLParser
import http.client
import itertools
import logging
import os
import re
import time
from typing import NamedTuple
import urllib.parse

import polled
import portcfg
import webread
from polled import PolledBackend

log = logging.getLogger("dragoman.netgear_web")

TIMEOUT = 10
READ_EVERY = 30          # seconds between visits; one takes about 2
REFUSED = 600            # seconds without another try after a refused login
FULL = 60                # the same when the switch has too many users
CONFIRM = 20             # seconds a written config has to read back
READING = frozenset({("GET", "/login.cgi"), ("POST", "/login.cgi"), ("POST", "/logout.cgi"),
                     ("GET", "/dashboard.cgi"), ("GET", "/portStatistics.cgi"), ("GET", "/vlan.cgi")})
WRITING = frozenset({("POST", "/8021qBasic.cgi"), ("POST", "/port_status.cgi")})
PAGE_MAX = 1024 * 1024   # bytes of one page; the real ones are up to 32 KB
PORT_MAX = 48
VLAN_TOP, NAME_MAX = 4093, 16     # the highest VLAN id and the longest port name its forms take
AUTO, OFF = "1", "2"              # of a port's Speed: negotiated, and switched off
FORM = ("Speed", "portName", "flowCtr", "ingressRate", "egressRate")      # what the form of a port has, by its names on the page
TRUNK = (None, portcfg.ALL)       # (native, tagged) of its Trunk; its Access is (VLAN, nothing)
ODD = (*polled.ERRORS, LookupError)
MODES = {"0": "no VLANs", "1": "Basic Port-Based VLAN", "2": "Advanced Port-Based VLAN", "3": "Basic 802.1Q VLAN",
         "4": "Advanced 802.1Q VLAN"}


def digest(password, number):
    """The password as the login page sends it: the MD5 of its characters and those of the page's number, taken in turn."""
    mixed = "".join(itertools.chain.from_iterable(itertools.zip_longest(password, number, fillvalue="")))
    return hashlib.md5(mixed.encode(), usedforsecurity=False).hexdigest()


def encoded(form):
    return urllib.parse.urlencode(form, quote_via=urllib.parse.quote)      # a space as %20, as the switch's own page sends it


class Page(HTMLParser):
    """What the switch's pages keep their data in: `inputs`, the attributes of every <input>, and `items`, (tag, attributes, text up
    to the next tag) of everything."""

    def __init__(self, text):
        super().__init__()
        self.inputs, self.items = [], []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = {k: v or "" for k, v in attrs}
        self.items.append((tag, attrs, []))
        if tag == "input":
            self.inputs.append(attrs)

    def handle_data(self, data):
        if self.items:
            self.items[-1][2].append(data)

    def has(self, key):
        return any(a.get("id") == key for a in self.inputs)

    def value(self, key):
        """The value of the input with this id. ValueError when there is none."""
        for a in self.inputs:
            if a.get("id") == key:
                return a.get("value", "")
        raise ValueError(f"no {key} on the page: not a switch this backend knows")

    def texts(self):
        """(tag, attributes, text) of what has a text."""
        for tag, attrs, parts in self.items:
            text = " ".join("".join(parts).split())
            if text:
                yield tag, attrs, text


class Web:
    def __init__(self, host, port, password, writes=False):
        self.host, self.port, self.password = host, port, password
        self.allowed = READING | WRITING if writes else READING
        self.wait, self.until = 0, 0      # after a login that failed: seconds without another one, and when they end (monotonic)
        self.cookie = None        # of this visit

    def _request(self, method, path, form=None):
        if (method, path) not in self.allowed:
            raise AssertionError(f"{method} {path}: not sent (NETGEAR_WEB_APPLY=0, or not a page this backend uses)")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        headers = {"Connection": "close"}
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if self.cookie:
            headers["Cookie"] = self.cookie
        try:
            with webread.deadline(conn):
                conn.request(method, path, None if form is None else encoded(form), headers)
                r = conn.getresponse()
                body = webread.read(r, PAGE_MAX).decode("utf-8", "replace")
        except http.client.HTTPException as exc:
            raise OSError(f"{path}: {type(exc).__name__}") from None
        finally:
            conn.close()
        if r.status != 200:
            raise OSError(f"{path}: HTTP {r.status}")
        return r, body

    def _notice(self, page):
        """What the login page says went wrong: a wrong password, too many users ("The maximum number of sessions has been reached..."),
        a locked login ("Your account is temporarily locked. Try again in ...")."""
        return next((text for _, a, text in page.texts() if "pwdErrStyle" in a.get("class", "").split()), "")

    def _login(self):
        self.cookie = None
        page = Page(self._request("GET", "/login.cgi")[1])
        notice = self._notice(page)
        # Locked: a try now would only be another wrong one. Anything else may be about somebody else's login. With too many users the
        # page may come without its form.
        if "locked" not in notice.lower() and not (self._full(notice) and not page.has("rand")):
            r, body = self._request("POST", "/login.cgi", {"password": digest(self.password, page.value("rand"))})
            for name, value in r.getheaders():
                sid = re.match(r"SID=[^;\s]+", value) if name.lower() == "set-cookie" else None
                if sid:
                    self.cookie = sid[0]
                    return
            notice = self._notice(Page(body)) or "no session"
        self.wait = FULL if self._full(notice) else REFUSED
        self.until = time.monotonic() + self.wait
        raise PermissionError(f"{self.host} refused the login: {notice}")

    @staticmethod
    def _full(notice):
        return "maximum" in notice.lower() and "sessions" in notice.lower()

    @contextlib.contextmanager
    def visit(self):
        """Log in, yield get(page), log out. Raises OSError or ValueError."""
        if time.monotonic() < self.until:
            raise PermissionError(f"{self.host} refused the login; tried again {self.wait} seconds after that")
        self._login()
        try:
            yield self._page
        finally:
            with contextlib.suppress(OSError):   # it closes the connection instead of an answer
                self._request("POST", "/logout.cgi", {})
            self.cookie = None

    def _page(self, name):
        body = self._request("GET", f"/{name}")[1]
        if 'location.href = "/login.cgi"' in body:   # what it answers without a login, with status 200
            raise OSError(f"{self.host} ended the login")
        return Page(body)

    def send(self, name, form):
        """Send one of the forms in WRITING. ValueError when the switch says no: it answers the page again, SUCCESS, or the number of
        a text."""
        body = self._request("POST", f"/{name}", form)[1].strip()
        if body != "SUCCESS" and not body.startswith("<div"):
            raise ValueError(f"{name}: the switch answered {body[:60]!r}")


def ports_of(page):
    """[{port, portName, LinkedSpeed, ..., "off"}] of dashboard.cgi, port 1 first."""
    out = []
    for tag, a, parts in page.items:
        if tag == "li" and "index_li" in a.get("class", "").split():      # a port's part starts here, with its state
            out.append({"off": False})
        elif out and tag == "input" and a.get("class"):
            out[-1].setdefault(a["class"], a.get("value", ""))
        elif out and tag == "span" and "".join(parts).strip().lower() in ("disable", "disabled"):
            out[-1]["off"] = True
    if not 0 < len(out) <= PORT_MAX or [p.get("port") for p in out] != [str(i) for i in range(1, len(out) + 1)]:
        raise ValueError(f"{len(out)} ports on the page, or not in order: not a switch this backend knows")
    return out


def speed_of(text):
    """(Mbit/s, full duplex) of "1000M full"; (0, True) of "No Speed", a port without a link."""
    if text == "No Speed":
        return 0, True
    m = re.fullmatch(r"(\d{1,5})M (full|half)", text or "")
    if not m:
        raise ValueError(f"a link speed of {text!r}: not a switch this backend knows")
    return int(m[1]), m[2] == "full"


def counters_of(page, count):
    """[{"rx_bytes", "tx_bytes", "rx_errors"}] of portStatistics.cgi. Each number is two inputs, the upper 32 bits first."""
    words = [a.get("value", "") for a in page.inputs if a.get("type") == "hidden" and "id" not in a and "name" not in a]
    if len(words) != 6 * count or not all(re.fullmatch(r"[0-9]{1,10}", w) for w in words):
        raise ValueError(f"{len(words)} counters for {count} ports: not a switch this backend knows")
    numbers = [(int(hi) << 32) + int(lo) for hi, lo in zip(words[::2], words[1::2])]
    return [dict(zip(("rx_bytes", "tx_bytes", "rx_errors"), numbers[i:i + 3])) for i in range(0, len(numbers), 3)]


def table(ports, counters):
    rows = []
    for i, (p, c) in enumerate(zip(ports, counters), 1):
        speed, full = speed_of(p.get("LinkedSpeed"))
        rows.append(polled.row(i, portcfg.clean_name(p.get("portName")) or f"Port {i}", speed > 0, speed, False, full, not p["off"],
                               (), c, **polled.stp_fields(None, None, 0, False, speed > 0)))
    return rows


def vlans_of(page, count):
    """({port: (native, tagged)}, VLAN ids) of vlan.cgi. NotCompared in a mode that is not read."""
    mode = page.value("vlanMod")
    if mode == "0":
        return {i: (1, frozenset()) for i in range(1, count + 1)}, frozenset({1})
    if mode != "3":
        raise polled.NotCompared(f"the switch is in the VLAN mode {MODES.get(mode, mode)}, and only Basic 802.1Q VLAN is read")
    modes, access, vlans = [], {}, set()
    for tag, a, parts in page.items:
        text = "".join(parts).strip()
        if tag == "li" and "pot-mod" in a:
            modes.append(a["pot-mod"])
        elif tag == "span" and "vid-3" in a:
            vlans.add(int(text))
        elif tag == "span" and "vid-str-3" in a:      # "20 - SERVER"; there for a trunk too, where it means nothing
            access[len(modes)] = int(text.partition(" ")[0])
    if len(modes) != count or set(access) != set(range(1, count + 1)) or not set(modes) <= {"Access", "Trunk"}:
        raise ValueError("the VLAN page does not fit the ports: not a switch this backend knows")
    # A trunk is in every VLAN and tags what it sends (the manual, "Types of supported VLANs").
    return {i: (access[i], frozenset()) if m == "Access" else (None, portcfg.ALL) for i, m in enumerate(modes, 1)}, frozenset(vlans)


class Raw(NamedTuple):
    """What read_config() read, as the switch has it."""
    mode: str
    ports: list         # ports_of()
    members: dict       # {port: (native, tagged)}
    vlans: frozenset
    lag: bool           # a link aggregation has a link
    keys: dict          # {page: the hash its next form needs}

    def cells(self):
        """What a push may change, one by one: {("vlan", port): (native, tagged), ("speed", port): .., ("name", port): .., ("has", id): True}."""
        out = {("vlan", i): m for i, m in self.members.items()}
        for i, p in enumerate(self.ports, 1):
            out["speed", i], out["name", i] = p.get("Speed"), portcfg.clean_name(p.get("portName"))
        return {**out, **{("has", v): True for v in self.vlans}}

    def settings(self):
        """Everything a form is made from, to compare."""
        return self.mode, self.lag, self.vlans, self.members, [[p.get(k) for k in (*FORM, "priority")] for p in self.ports]


def raw_of(dashboard, vlan, ports):
    members, vlans = vlans_of(vlan, len(ports))
    states = [a.get("value") for a in dashboard.inputs if re.fullmatch(r"lag_[0-9]+_state", a.get("id", ""))]
    return Raw(vlan.value("vlanMod"), ports, members, vlans, any(s != "Link Down" for s in states),
               {"8021qBasic.cgi": vlan.value("hash"), "port_status.cgi": dashboard.value("hash")})


def unfit(raw):
    """Why nothing may be sent to the switch at all, in words, or ""."""
    if raw.mode != "3":
        return f"the switch is in the VLAN mode {MODES.get(raw.mode, raw.mode)}: choose {MODES['3']} on its page"
    return "the switch has a link aggregation, which the agent does not manage" if raw.lag else ""


def refusals(want, live, raw, uplink, protect=frozenset()):
    """Why `want` must not be sent, in words; empty when it may be."""
    out = portcfg.no_link(uplink, {i for i, p in enumerate(raw.ports, 1) if speed_of(p.get("LinkedSpeed"))[0]}, "NETGEAR_WEB_UPLINK")
    out += portcfg.protected(want, live, {uplink}, "NETGEAR_WEB_UPLINK") + portcfg.protected(want, live, protect, "NETGEAR_WEB_PROTECT")
    if unfit(raw):
        return [*out, unfit(raw)]
    lacks = sorted({k for p in raw.ports for k in FORM if k not in p})
    if lacks:
        out.append(f"the page does not show {', '.join(lacks)} of every port, which its form would then change")
    neither = [i for i, p in want.ports.items() if (p.native, p.tagged) != TRUNK and (p.native is None or p.tagged)]
    if neither:
        out.append(f"ports {neither}: this switch has only ports with one untagged VLAN and nothing tagged, and ports with every VLAN tagged "
                   "and no untagged one")
    high = sorted(v for v in want.vlans if v > VLAN_TOP)
    if high:
        out.append(f"VLANs {high}: the switch takes ids up to {VLAN_TOP}")
    return out


def words(cells):
    return ", ".join(f"VLAN {i}" if kind == "has" else f"port {i} ({kind})" for kind, i in sorted(cells))


def told(cell, value):
    kind, i = cell
    if kind == "vlan":
        return f"port {i} {'trunk' if value == TRUNK else f'VLAN {value[0]}'}"
    return f"port {i} {kind} {value or ''!r}"


def steps(new):
    """The cells in `new` as one {cell: value} per form. VLANs come first, so a port never moves to one that is not there."""
    out = [{c: True} for c in sorted(c for c in new if c[0] == "has")]
    out.append({c: v for c, v in new.items() if c[0] == "vlan"})
    out += [{c: v for c, v in new.items() if c[0] in ("speed", "name") and c[1] == i} for i in sorted({i for _, i in new})]
    return [s for s in out if s]


def form_of(step, now):
    """(page, form) for one of steps(). All the form says besides is what the switch has `now`."""
    kind, i = next(iter(step))
    if kind == "has":
        return "8021qBasic.cgi", {"page": "vlanCfg", "Action": "Apply", "VLAN_ID": i, "vlanNum": len(now.vlans), "VLAN_NAME": f"VLAN{i}"}
    if kind == "vlan":
        members = {port: step.get(("vlan", port), m) for port, m in sorted(now.members.items())}
        return "8021qBasic.cgi", {"page": "portCfg", **{f"port{port - 1}": "ALL" if m == TRUNK else m[0] for port, m in members.items()}}
    p = now.ports[i - 1]
    # The form has every setting of the port. The page shows a priority only in port-based QoS, and sends 0 otherwise.
    return "port_status.cgi", {f"port{i}": "checked", "SPEED": step.get(("speed", i), p["Speed"]), "FLOW_CONTROL": p["flowCtr"],
                               "DESCRIPTION": step[("name", i)] or "" if ("name", i) in step else p["portName"],
                               "IngressRate": p["ingressRate"], "EgressRate": p["egressRate"], "priority": p.get("priority", "0")}


class NetgearWebBackend(PolledBackend):
    label, docs = "netgear_web", "docs/netgear_web.md"
    read_every = READ_EVERY
    features = frozenset({"device-ssh"})

    def __init__(self, state_dir, mac=None):
        apply = os.environ.get("NETGEAR_WEB_APPLY") == "1"
        self.read_only = not apply
        super().__init__(state_dir, mac, os.environ["NETGEAR_WEB_HOST"], [], int(os.environ["NETGEAR_WEB_UPLINK"]), apply, False, "")
        self.web = Web(self.host, int(os.environ.get("NETGEAR_WEB_PORT", "80")), os.environ["NETGEAR_WEB_PW"], apply)
        self.protect = portcfg.port_numbers(os.environ.get("NETGEAR_WEB_PROTECT", ""))
        self._raw = None
        self._open = None      # (the cells as they should become, {cell: (before, sent)}) of a push not known to have worked or be undone
        # The controller refuses a trunk's VLANs for a switch that does not claim them.
        if apply or os.environ.get("NETGEAR_WEB_SHOW_VLANS") == "1":
            self.features = self.features | {"vlan-access", "vlan-tagging"}

    # --- read ---------------------------------------------------------------------------------------------------
    def _found(self, page):
        """The ports of the dashboard, checked against the settings and, the first time, logged."""
        ports = ports_of(page)
        for name, named in (("NETGEAR_WEB_UPLINK", self.uplink), ("NETGEAR_WEB_PROTECT", max(self.protect, default=0))):
            if named > len(ports):
                raise ValueError(f"{name} names port {named}: the switch has {len(ports)} ports")
        if not self.ports:
            firmware = next((t for tag, _, t in page.texts() if tag == "span" and re.fullmatch(r"V[0-9.]+", t)), "?")
            self._hardware = page.value("prctName"), firmware
            log.info("netgear_web: %s is a %s on firmware %s with %d ports", self.host, *self._hardware, len(ports))
        self.ports = [f"port{i}" for i in range(1, len(ports) + 1)]
        return ports

    def read_state(self):
        with self.web.visit() as get:
            ports = self._found(get("dashboard.cgi"))
            counters = counters_of(get("portStatistics.cgi"), len(ports))
        return table(ports, counters), {}, [], {}

    def _read_raw(self, get):
        dashboard = get("dashboard.cgi")
        return raw_of(dashboard, get("vlan.cgi"), self._found(dashboard))

    def read_config(self):
        with self.web.visit() as get:
            self._raw = raw = self._read_raw(get)
        return portcfg.Config({i: portcfg.Port(enabled=not p["off"], name=portcfg.clean_name(p.get("portName")),
                                               native=raw.members[i][0], tagged=raw.members[i][1])
                               for i, p in enumerate(raw.ports, 1)}, raw.vlans)

    def fit(self, want, notes):
        """What the switch or the agent has no setting for compares as equal, and a port with every network tagged is its Trunk."""
        if self.read_only:
            return want
        ports = {}
        for i, p in want.ports.items():
            p = p._replace(edge="auto", guard=False, stp=True)
            own = portcfg.clean_name(self._raw.ports[i - 1].get("portName"))
            if p.name and len(p.name) > NAME_MAX:
                p = p._replace(name=p.name[:NAME_MAX].rstrip())
                notes.append(f"port {i}: the switch takes names of up to {NAME_MAX} characters; {p.name!r} there")
            if i == self.uplink and p.name != own:
                notes.append(f"port {i}: the uplink's name is not changed on the switch")
                p = p._replace(name=own)
            if not p.enabled:      # the controller's "disabled" also takes the port out of every VLAN
                p = p._replace(native=self._raw.members[i][0], tagged=self._raw.members[i][1])
            elif p.native is None and p.tagged and want.vlans <= p.tagged:
                p = p._replace(tagged=portcfg.ALL)
            ports[i] = p
        return want._replace(priority=None, ports=ports)

    # --- write --------------------------------------------------------------------------------------------------
    def _reconcile(self, drift=False):
        result = super()._reconcile(drift)
        return True if self.read_only else result   # nothing is ever sent, whatever the comparison said

    def refused(self, want, live):
        return refusals(want, live, self._raw, self.uplink, self.protect)

    def _goal(self, want):
        """The cells to change for `want`."""
        goal = {("has", v): True for v in want.vlans - self._raw.vlans}
        for i, p in enumerate(self._raw.ports, 1):
            w = want.ports[i]
            if (w.native, w.tagged) != self._raw.members[i]:
                goal["vlan", i] = w.native, w.tagged
            if w.enabled == p["off"]:
                goal["speed", i] = AUTO if w.enabled else OFF
            if w.name != portcfg.clean_name(p["portName"]):
                goal["name", i] = w.name
        return goal

    def _send(self, new, was, sent, whole=None):
        """Send the cells in `new`, noting each in `sent` as (before, sent) first. A form also has settings that are not to change, so the
        pages are read again before each. False, and nothing sent, when the switch no longer has the settings in `whole`; ValueError when
        a cell is no longer as in `was`, which is somebody else's change."""
        with self.web.visit() as get:
            for step in steps(new):
                now = self._read_raw(get)
                if whole and now.settings() != whole.settings():
                    log.info("translator: somebody changed %s in the meantime; nothing sent, compared again later", self.host)
                    return False
                whole, cells = None, now.cells()      # only before the first form
                if unfit(now):
                    raise ValueError(unfit(now))
                if all(cells.get(c) == v for c, v in step.items()):
                    continue
                theirs = [c for c in step if cells.get(c) != was.get(c)]
                if theirs:
                    raise ValueError(f"somebody changed {words(theirs)} in the meantime")
                page, form = form_of(step, now)
                log.info("  %s %s", page, encoded(form))
                sent.update({c: (was.get(c), v) for c, v in step.items()})
                self.web.send(page, {"hash": now.keys[page], **form})
        return True

    def push(self, want, live):
        if not self.apply_enabled:
            raise AssertionError("not sent (NETGEAR_WEB_APPLY=0)")
        raw, sent, failed = self._raw, {}, ""
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        goal = self._goal(want)
        log.info("translator: %d writes for %s", len(steps(goal)), self.host)
        try:
            if not self._send(goal, raw.cells(), sent, raw):
                return None
        except ODD as exc:
            if not sent:
                log.info("translator: %s: %s; nothing was sent", self.host, exc)
                return None
            if isinstance(exc, OSError):      # it may have done it and closed the connection instead of an answer, as at a logout
                log.info("translator: %s broke off (%s); reading what it has now", self.host, exc)
            else:
                failed = f"a write failed: {exc}"
        self._open = goal, sent
        try:
            failed = failed or self._missing(CONFIRM)
        except PermissionError as exc:
            self._later(exc)
            return None
        if not failed:
            self._open = None
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); writing the old settings back", self.host, failed)
        return self._undo()

    def _missing(self, seconds):
        """What the switch does not have of the open push after so many seconds, in words. Other settings are not this push's matter.
        PermissionError when it lets nobody in: that lasts longer."""
        end = time.monotonic() + seconds
        while True:
            try:
                self.read_config()
                cells = self._raw.cells()
                left = words(c for c, v in self._open[0].items() if cells.get(c) != v)
                if not left:
                    return ""
                left += " not as sent"
            except PermissionError:
                raise
            except ODD as exc:
                left = str(exc)
            if time.monotonic() >= end:
                return left
            time.sleep(2)

    def _later(self, exc):
        log.info("translator: %s: %s. Whether the change worked is not known; tried again when the switch lets the agent in", self.host, exc)

    def unsettled(self):
        if not self._open:
            return False
        try:
            left = self._missing(0)
        except PermissionError:
            return True
        if left:
            self._undo()
        else:
            log.info("translator: %s has the earlier change", self.host)
            self._open = None
        return self._open is not None

    def _undo(self):
        """Put back what the open push sent, and nothing else. False once that is read back; None when it is not known, or when somebody
        changed one of those settings since, which stays. A new VLAN stays too: no port but the trunks is in it."""
        sent = {c: v for c, v in self._open[1].items() if c[0] != "has"}
        end, again = time.monotonic() + CONFIRM, {}
        while True:
            try:
                self.read_config()
                if unfit(self._raw):
                    raise ValueError(unfit(self._raw))
                cells = self._raw.cells()
                back = {c: old for c, (old, new) in sent.items() if cells.get(c) == new != old}
                theirs = [c for c, pair in sent.items() if cells.get(c) not in pair]
                if not back:
                    self._open = None
                    if theirs:
                        log.info("translator: somebody changed %s of %s since; left as it is", words(theirs), self.host)
                        return None
                    log.info("translator: %s has the settings from before the change again", self.host)
                    return False
                gone = {m[0] for (kind, _), m in back.items() if kind == "vlan" and m != TRUNK} - self._raw.vlans
                if gone:
                    raise ValueError(f"it no longer has the VLANs {sorted(gone)}")
                if not again:
                    self._send(back, cells, again)
                    continue
                wrong = ValueError(f"{words(back)} not as before")
            except PermissionError as exc:
                self._later(exc)
                return None
            except ODD as exc:
                wrong = exc
                if isinstance(exc, OSError):      # it may not have got there: looked at, and sent again if need be
                    again = {}
            if time.monotonic() >= end:
                break
            time.sleep(2)
        if not isinstance(wrong, OSError):      # it answers, so trying for ever would not help; without an answer unsettled() goes on
            self._open = None
        log.info("WARNING: the old settings of %s are not confirmed (%s), and turning it off and on does not bring them back: compare its "
                 "page. Before the change: %s", self.host, wrong, "; ".join(told(c, old) for c, (old, _) in sorted(sent.items())))
        return None

"""Netgear GS308Ev4 backend: a small Netgear Plus switch behind the UniFi controller, through its web page (docs/netgear_web.md).
Read-only: Web sends nothing but the login, the logout and the pages in READING.

  read     dashboard.cgi (model, firmware, port names, link, speed), portStatistics.cgi (bytes per port) and vlan.cgi (the VLANs, when
           the switch is in its Basic 802.1Q mode). It shows no MAC table, LLDP, packet counters or uptime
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
READING = frozenset({("GET", "/login.cgi"), ("POST", "/login.cgi"), ("POST", "/logout.cgi"),
                     ("GET", "/dashboard.cgi"), ("GET", "/portStatistics.cgi"), ("GET", "/vlan.cgi")})
PAGE_MAX = 1024 * 1024   # bytes of one page; the real ones are up to 32 KB
PORT_MAX = 48
MODES = {"0": "no VLANs", "1": "Basic Port-Based VLAN", "2": "Advanced Port-Based VLAN", "3": "Basic 802.1Q VLAN",
         "4": "Advanced 802.1Q VLAN"}


def digest(password, number):
    """The password as the login page sends it: the MD5 of its characters and those of the page's number, taken in turn."""
    mixed = "".join(itertools.chain.from_iterable(itertools.zip_longest(password, number, fillvalue="")))
    return hashlib.md5(mixed.encode(), usedforsecurity=False).hexdigest()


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
    def __init__(self, host, port, password):
        self.host, self.port, self.password = host, port, password
        self.wait, self.until = 0, 0      # after a login that failed: seconds without another one, and when they end (monotonic)
        self.cookie = None        # of this visit

    def _request(self, method, path, form=None):
        if (method, path) not in READING:
            raise AssertionError(f"{method} {path}: not sent, this backend only reads")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        headers = {"Connection": "close"}
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if self.cookie:
            headers["Cookie"] = self.cookie
        try:
            with webread.deadline(conn):
                conn.request(method, path, None if form is None else urllib.parse.urlencode(form), headers)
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


class NetgearWebBackend(PolledBackend):
    label, docs = "netgear_web", "docs/netgear_web.md"
    read_every = READ_EVERY
    read_only = True
    features = frozenset({"device-ssh"})

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ["NETGEAR_WEB_HOST"], [], int(os.environ["NETGEAR_WEB_UPLINK"]), False, False, "")
        self.web = Web(self.host, int(os.environ.get("NETGEAR_WEB_PORT", "80")), os.environ["NETGEAR_WEB_PW"])
        if os.environ.get("NETGEAR_WEB_SHOW_VLANS") == "1":   # the controller refuses a trunk's VLANs for a switch that does not claim them
            self.features = self.features | {"vlan-access", "vlan-tagging"}

    def _found(self, page):
        """The ports of the dashboard, checked against the settings and, the first time, logged."""
        ports = ports_of(page)
        if self.uplink > len(ports):
            raise ValueError(f"NETGEAR_WEB_UPLINK names port {self.uplink}: the switch has {len(ports)} ports")
        if not self.ports:
            firmware = next((t for tag, _, t in page.texts() if tag == "span" and re.fullmatch(r"V[0-9.]+", t)), "?")
            log.info("netgear_web: %s is a %s on firmware %s with %d ports", self.host, page.value("prctName"), firmware, len(ports))
        self.ports = [f"port{i}" for i in range(1, len(ports) + 1)]
        return ports

    def read_state(self):
        with self.web.visit() as get:
            ports = self._found(get("dashboard.cgi"))
            counters = counters_of(get("portStatistics.cgi"), len(ports))
        return table(ports, counters), {}, [], {}

    def read_config(self):
        with self.web.visit() as get:
            ports = self._found(get("dashboard.cgi"))
            members, vlans = vlans_of(get("vlan.cgi"), len(ports))
        return portcfg.Config({i: portcfg.Port(enabled=not p["off"], name=portcfg.clean_name(p.get("portName")),
                                               native=members[i][0], tagged=members[i][1]) for i, p in enumerate(ports, 1)}, vlans)

    def _reconcile(self, drift=False):
        super()._reconcile(drift)
        return True   # nothing is ever sent, whatever the comparison said

    def push(self, want, live):
        raise AssertionError("the netgear_web backend is read-only")

"""Horaco backend, read-only: a web-managed 2.5G switch with a Realtek RTL8372 or RTL8373, through its web pages
(docs/horaco.md). Many brands sell these switches with the same pages.

  read    port.cgi, port.cgi?page=stats, mac.cgi, vlan.cgi, trunk.cgi, info.cgi. Two generations of the pages exist:
          firmware V1.x lists the member ports of each VLAN, V200.x lists each port as access, trunk or hybrid
  write   nothing. The only forms it sends are the login and "next page" of the MAC table

HTTP only. The switch knows a login by a cookie that is the MD5 of user name and password.
"""

import hashlib
from html.parser import HTMLParser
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

log = logging.getLogger("dragoman.horaco")

TIMEOUT = 10
READ_EVERY = 30          # seconds between readings; the switch's CPU is an 8051
REFUSED = 600            # seconds without another try after a refused login
MAC_PAGES = 10           # pages of the MAC table read each time
STATS, VLANS, PVIDS = "port.cgi?page=stats", "vlan.cgi?page=static", "vlan.cgi?page=port_based"
TRUNKS, MACS = "trunk.cgi?page=group", "mac.cgi?page=fwd_tbl"
COUNTERS = {"TxGoodPkt": "tx_packets", "TxBadPkt": "tx_errors", "RxGoodPkt": "rx_packets", "RxBadPkt": "rx_errors",
            "TxGoodBytes": "tx_bytes", "RxGoodBytes": "rx_bytes"}


class Page(HTMLParser):
    """The rows of a page's tables as lists of cell texts, and the names of the ticked boxes. The switch leaves out
    closing tags, so a cell ends where the next one starts."""

    def __init__(self, text):
        super().__init__()
        self.rows, self.checked, self._open = [], set(), False
        self.feed(text)
        self.close()
        self.rows = [[" ".join(c.split()) for c in r] for r in self.rows]

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.rows.append([])
            self._open = False
        elif tag in ("td", "th") and self.rows:
            self.rows[-1].append("")
            self._open = True
        elif tag == "input" and "checked" in dict(attrs):
            self.checked.add(dict(attrs).get("name"))

    def handle_endtag(self, tag):
        if tag in ("td", "th", "tr", "table"):
            self._open = False

    def handle_data(self, data):
        if self._open:
            self.rows[-1][-1] += data

    def under(self, *heads):
        """The rows below the last one that starts with `heads`. ValueError when there is none."""
        at = [i for i, r in enumerate(self.rows) if tuple(r[:len(heads)]) == heads]
        if not at:
            raise ValueError(f"no table {'/'.join(heads)} on the page: not a switch this backend knows")
        return self.rows[at[-1] + 1:]


def login_page(text):
    """Whether the switch answered with its login page, or with the script that leads there."""
    return bool(re.search(r"location\.replace\(\"/login\.cgi\"\)|name=\"Response\"", text))


def port_name(text):
    """The number of "Port 3", the name "Trunk1" for an aggregation, None for anything else."""
    m = re.fullmatch(r"Port (\d+)|(Trunk\d+)", text)
    return None if not m else int(m[1]) if m[1] else m[2]


def members(text):
    """{1, 2, 3, "Trunk1"} of "1-3,Trunk1"; the switch writes "-" for none."""
    out = set()
    for part in re.split(r"[,\s]+", text):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if m:
            out |= set(range(int(m[1]), int(m[2] or m[1]) + 1))
        elif re.fullmatch(r"Trunk\d+", part):
            out.add(part)
        elif part not in ("", "-"):
            raise ValueError(f"{text!r} is not a list of ports or VLANs")
    return out


def on(word):
    """The switch's "Enable" and "Disable". Any other word is not guessed at."""
    if word not in ("Enable", "Disable"):
        raise ValueError(f"port state {word!r}: neither Enable nor Disable")
    return word == "Enable"


def count(text):
    """A counter: "123", or on V200.x "1-5", the upper and the lower 32 bits."""
    high, _, low = text.rpartition("-")
    return (int(high or 0) << 32) + int(low)


def speed(text):
    """(Mbit/s, full duplex) of "2500Full", "100Half", "10GFull", "2500M" or "10G"."""
    m = re.match(r"(\d+)(G?)", text)
    return (int(m[1]) * (1000 if m[2] else 1) if m else 0), "half" not in text.lower()


def trunks(page):
    """{"Trunk1": its ports} of the aggregations."""
    out = {}
    for r in page.rows:
        name = next((c for c in r[:2] if re.fullmatch(r"Trunk\d+", c)), None)   # V200.x: a box to tick comes first
        if name:
            out[name] = members(r[r.index(name) + 2])
    return out


def cages(page):
    """The SFP+ ports: those with 10G, but neither 10M nor 5G, to choose from. Copper ports have one of the two."""
    out = set()
    for r in page.rows:
        offered = [set(re.split(r"[ /]", c)) for c in r[1:]]
        if any("10G" in o and not o & {"10M", "5G"} for o in offered):
            out |= {int(n) for n in re.findall(r"Port (\d+)", r[0])}
    return out


def ports_of(page):
    """{port number or aggregation: (enabled, Mbit/s, full duplex)} of the Port Setting page."""
    out = {}
    for r in page.rows:
        name = port_name(r[0]) if r else None
        if name is None or len(r) not in (6, 8):
            continue
        rate, full = speed(r[3] if len(r) == 6 else r[5])    # V200.x: duplex has its own columns
        out[name] = on(r[1]), rate, full if len(r) == 6 else r[3] != "Half Duplex"
    if not out:
        raise ValueError("no ports on the Port Setting page: not a switch this backend knows")
    return out


def stats_of(page):
    """{port number or aggregation: (link, counters)} of the statistics page."""
    head = next((r for r in page.rows if r[:3] == ["Port", "State", "Link Status"]), None)
    if not head:
        raise ValueError("no port statistics on the page: not a switch this backend knows")
    out = {}
    for r in page.rows:
        name = port_name(r[0]) if r else None
        if name is not None and len(r) == len(head):
            out[name] = r[2] == "Link Up", {COUNTERS[h]: count(v) for h, v in zip(head, r) if h in COUNTERS}
    return out


def macs_of(page):
    """{port number or aggregation: MAC table entries} of one page of the MAC table."""
    head = next((r for r in page.rows if "MAC Address" in r and "VLAN ID" in r), None)
    if not head:
        raise ValueError("no MAC table on the page: not a switch this backend knows")
    mac, vlan, kind, port = (head.index(h) for h in ("MAC Address", "VLAN ID", "Type", "Port"))
    out = {}
    for r in page.rows:
        if len(r) >= len(head) and re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", r[mac]) and \
                r[kind].lower() == "dynamic":
            for p in members(r[port]):
                out.setdefault(p, []).append({"mac": r[mac].lower(), "vlan": int(r[vlan]), "static": False, "age": 0})
    return out


def more_macs(text, shown):
    """The form that asks for the page of the MAC table after page `shown`; None on the last one."""
    pages = re.search(r"/\s*(?:<[^>]*>\s*)*(\d+)(?:\s|<[^>]*>)*Pages", text)
    if pages:                                            # V200.x
        return {"pageidx": shown + 1, "cmd": "goto"} if shown < int(pages[1]) else None
    button = re.search(r"<input[^>]*\bid=\"?next\b[^>]*>", text)
    return {"cmd": "nextpage"} if button and "disabled" not in button[0] else None


def facts(page):
    """{"Device Model": "...", ...} of the system information page."""
    out = {}
    for r in page.rows:
        out.update((k.rstrip(":"), v) for k, v in zip(r[::2], r[1::2]) if port_name(k) is None)
    return out


def uptime(text):
    m = re.fullmatch(r"(\d+)\s*Days?\s*(\d+)\s*Hours?\s*(\d+)\s*Minutes?\s*(\d+)\s*Seconds?", text or "", re.I)
    return None if not m else ((int(m[1]) * 24 + int(m[2])) * 60 + int(m[3])) * 60 + int(m[4])


# --- the switch's configuration ------------------------------------------------------------------------------------

def member_vlans(static, pvids):
    """V1.x: ({port or aggregation: portcfg.Port}, VLAN ids) from each VLAN's member ports and each port's PVID."""
    plain, tagged, ids = {}, {}, set()
    for r in static.under("VLAN", "VLAN Name", "Member Ports", "Tagged Ports", "Untagged Ports"):
        if len(r) >= 5 and r[0].isdigit():
            ids.add(int(r[0]))
            for of, cell in ((tagged, r[3]), (plain, r[4])):
                for p in members(cell):
                    of.setdefault(p, set()).add(int(r[0]))
    out = {}
    for r in pvids.under("Port", "PVID", "Accepted Frame Type"):
        name = port_name(r[0]) if len(r) >= 3 else None
        if name is None:
            continue
        pvid, untagged, tags, odd = int(r[1]), plain.get(name, set()), tagged.get(name, set()), []
        if r[2] == "Tag-only":
            pvid = None
        elif pvid not in untagged:
            odd.append(f"its PVID {pvid} is not an untagged VLAN of the port")
        if untagged - {pvid}:
            odd.append(f"also untagged in VLAN {sorted(untagged - {pvid})}")
        if r[2] == "Untag-only" and tags:
            odd.append("accepts untagged frames only")
        out[name] = portcfg.Port(native=pvid, tagged=frozenset(tags - {pvid}), odd="; ".join(odd))
    return out, ids


def typed_vlans(static, ports):
    """V200.x: ({port or aggregation: portcfg.Port}, VLAN ids) from the list of VLANs and each port's type."""
    if "enable_vlan" not in static.checked:
        raise ValueError("VLANs are switched off on the switch (VLAN Manage), so they are not compared")
    ids = {int(r[2]) for r in static.under("Select", "No.", "VLAN ID") if len(r) >= 4 and r[2].isdigit()}
    out = {}
    for r in ports.under("Port", "Port vlan type", "Access VLAN", "Native VLAN"):
        name = port_name(r[0]) if len(r) >= 5 else None
        if name is None:
            continue
        kind, odd = r[1].lower().replace(" ", "-"), []
        if kind == "access":
            out[name] = portcfg.Port(native=int(r[2]))
            continue
        native = int(r[3])
        if kind == "trunk":
            plain, tags = {native}, members(r[4])
            if native not in tags:
                odd.append(f"its native VLAN {native} is not in its list of VLANs")
        elif kind.startswith("hybrid"):
            m = re.fullmatch(r"(?:Tagged VLAN: ?([\d,\s-]*))?(?:Untagged VLAN: ?([\d,\s-]*))?", r[4])
            if not m:
                raise ValueError(f"port {name}: {r[4]!r} is not a list of VLANs")
            tags, plain = members(m[1] or ""), members(m[2] or "")
            if native not in plain and "tag-only" not in kind.split(":"):
                odd.append(f"its native VLAN {native} is not an untagged VLAN of the port")
        else:
            raise ValueError(f"port {name}: VLAN type {r[1]!r} is not known")
        if plain - {native}:
            odd.append(f"also untagged in VLAN {sorted(plain - {native})}")
        if "untag-only" in kind and tags:
            odd.append("accepts untagged frames only")
        if kind.endswith(":tag-only"):
            native = None
        out[name] = portcfg.Port(native=native, tagged=frozenset(tags - {native}), odd="; ".join(odd))
    return out, ids


def config(total, port, static, pvids, groups):
    """The switch's configuration as a portcfg.Config."""
    typed = any(r[:2] == ["Port", "Port vlan type"] for r in pvids.rows)
    vlans, ids = (typed_vlans if typed else member_vlans)(static, pvids)
    in_group, out = {p: name for name, ports in groups.items() for p in ports}, {}
    for i in range(1, total + 1):
        name = in_group.get(i, i)
        if name not in vlans or name not in port:
            raise ValueError(f"port {i} is missing on a page: not a switch this backend knows")
        p = vlans[name]._replace(enabled=port[name][0])
        out[i] = p if name == i else p._replace(odd="; ".join(filter(None, (
            p.odd, f"in the link aggregation {name}, which the agent does not manage"))))
    return portcfg.Config(out, frozenset(ids))


def table(total, port, stats, macs, groups, sfp):
    """The port table. The switch lists an aggregation in place of its ports: each of them gets its state, and the
    lowest one its counters and clients."""
    in_group, rows = {p: name for name, ports in groups.items() for p in ports}, []
    for i in range(1, total + 1):
        name = in_group.get(i, i)
        if name not in port or name not in stats:
            raise ValueError(f"port {i} is missing on a page: not a switch this backend knows")
        (enabled, rate, full), (up, counters) = port[name], stats[name]
        first = name == i or i == min(groups[name])
        rows.append(polled.row(i, f"Port {i}", up, rate, i in sfp, full, enabled, macs.get(name, ()) if first else (),
                               counters if first else {}, **polled.stp_fields(None, None, 0, False, up)))
    return rows


class Web:
    def __init__(self, host, port, user, password):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.token = hashlib.md5((user + password).encode(), usedforsecurity=False).hexdigest()
        self.refused = None          # when the switch last refused the login

    def _request(self, path, form=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        headers = {"Cookie": f"admin={self.token}", "Referer": f"http://{self.host}/"}   # some answer 404 without one
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            conn.request("GET" if form is None else "POST", f"/{path}",
                         None if form is None else urllib.parse.urlencode(form), headers)
            r = conn.getresponse()
            body = webread.read(r).decode("utf-8", "replace")
        except http.client.HTTPException as exc:
            raise OSError(f"{path}: {type(exc).__name__}") from None
        finally:
            conn.close()
        if r.status != 200:
            raise OSError(f"{path}: HTTP {r.status}")
        return body

    def get(self, path, form=None):
        """A page's text, after a login if the switch asks for one."""
        if self.refused is not None and time.monotonic() - self.refused < REFUSED:
            raise PermissionError(f"{self.host} refused the login; tried again {REFUSED // 60} minutes after that")
        body = self._request(path, form)
        if not login_page(body):
            return body
        # V1.x answers a wrong password as it does a right one: only the next page tells. The pages are read in English.
        self._request("login.cgi", {"username": self.user, "password": self.password, "language": "EN",
                                    "Response": self.token})
        body = self._request(path, form)
        if login_page(body):
            self.refused = time.monotonic()
            raise PermissionError(f"{self.host} refused the login (HORACO_USER, HORACO_PW)")
        self.refused = None
        return body


class HoracoBackend(PolledBackend):
    label, docs = "horaco", "docs/horaco.md"
    read_only, read_every = True, READ_EVERY
    features = frozenset({"device-ssh"})

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ["HORACO_HOST"], [], int(os.environ.get("HORACO_UPLINK", "0") or 0),
                         False, False, "")
        self.web = Web(self.host, int(os.environ.get("HORACO_PORT", "80")), os.environ["HORACO_USER"],
                       os.environ["HORACO_PW"])
        self._sfp, self._cut = set(), False

    def _page(self, path):
        return Page(self.web.get(path))

    def _ports(self):
        """(Port Setting by port or aggregation, the aggregations). The number of ports comes from the switch."""
        page, groups = self._page("port.cgi"), trunks(self._page(TRUNKS))
        port = ports_of(page)
        self._sfp |= cages(page)
        if not self.ports:
            total = max({p for p in port if isinstance(p, int)} | {p for g in groups.values() for p in g})
            if self.uplink and self.uplink > total:
                raise ValueError(f"HORACO_UPLINK={self.uplink}: the switch has {total} ports")
            about = facts(self._page("info.cgi"))
            log.info("horaco: %s is a %s on firmware %s with %d ports, SFP+: %s", self.host, about.get("Device Model"),
                     about.get("Firmware Version"), total, sorted(self._sfp) or "none")
            self.ports = [f"port{i}" for i in range(1, total + 1)]
        return port, groups

    def _macs(self):
        out, form = {}, None
        for shown in range(1, MAC_PAGES + 1):
            text = self.web.get(MACS, form)
            for port, entries in macs_of(Page(text)).items():
                out.setdefault(port, []).extend(entries)
            form = more_macs(text, shown)
            if not form:
                break
        if form and not self._cut:
            log.info("horaco: the MAC table of %s has more than %d pages; the clients on the others are not shown",
                     self.host, MAC_PAGES)
        self._cut = bool(form)
        return out

    def read_state(self):
        port, groups = self._ports()
        rows = table(len(self.ports), port, stats_of(self._page(STATS)), self._macs(), groups, self._sfp)
        up = uptime(facts(self._page("info.cgi")).get("Sys Uptime"))
        return rows, {} if up is None else {"uptime": up}, [], {}

    def read_config(self):
        port, groups = self._ports()
        return config(len(self.ports), port, self._page(VLANS), self._page(PVIDS), groups)

    def push(self, want, live):
        raise NotImplementedError("read-only")   # never called: apply_enabled is False

    def fit(self, want, notes):
        """The switch has no port names and no BPDU guard, and its spanning tree is not read: not compared."""
        return want._replace(priority=None, ports={i: p._replace(name=None, edge="auto", guard=False, stp=True)
                                                   for i, p in want.ports.items()})

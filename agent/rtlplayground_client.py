"""HTTP client and pure parsers/planners for RTLPlayground switches (RTL8372/RTL8373).

Speaks RTLPlayground's native JSON endpoints (/information.json, /ports.json, /traffic.json, /counters.json?port=N,
/vlanlist.json, /vlan.json?vid=N, /l2.json?idx=N, /poe.json, /lldp.json), POST /login (pwd=<password>) and POST /cmd
(plain-text CLI command).
Pure functions handle parsing and command planning so tests run without a switch.
"""

import http.client
import json
import logging
import re
import time
import urllib.parse

import polled
import portcfg
import webread

log = logging.getLogger("dragoman.rtlplayground")

LOGIN_BACKOFF = 600   # seconds to wait after a refused login before trying again
MAX_L2_PAGES = 32     # safety cap on /l2.json pagination
MAX_PORTS = 52        # in /ports.json: the most a UniFi switch has
TIMEOUT = 8           # HTTP socket timeout in seconds
PORT_NAME_MAX = 31    # PORT_NAME_SIZE = 32 in rtlplayground-fw rtl837x_common.h (including NUL)

SPEED_MBPS = {
    "10M": 10,
    "100M": 100,
    "500M": 500,
    "1000M": 1000,
    "1G": 1000,
    "2.5G": 2500,
    "5G": 5000,
    "10G": 10000,
}

POE_CLASS_NAMES = {
    0: "Class 0",
    1: "Class 1",
    2: "Class 2",
    3: "Class 3",
    4: "Class 4",
}


class AuthError(ValueError):
    """The switch refused the password."""


class HttpError(OSError):
    """Unexpected HTTP status or malformed response."""


def _parse_int(value, default=0, base=None):
    """Parse an int from decimal or hex string. When `base=16`, unprefixed hex (e.g. '001a') is accepted."""
    if value is None:
        return default
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s:
        return default
    try:
        if base == 16:
            return int(s[2:], 16) if s.lower().startswith("0x") else int(s, 16)
        return int(s, 16) if s.lower().startswith("0x") else int(s, 10)
    except ValueError:
        return default


def _parse_sfp_temp_c(raw):
    """Decode signed 8.8 fixed-point SFP DDM temperature (e.g. '0x2a80' -> 42.5 C)."""
    if not raw:
        return None
    val = _parse_int(raw, None, base=16)
    if val is None:
        return None
    if val & 0x8000:
        val -= 0x10000
    return round(val / 256.0, 1)


def sanitize_port_name(name):
    """Normalize a port name to what RTLPlayground's `port <p> name <tok>` CLI stores (no drift)."""
    cleaned = portcfg.clean_name(name)
    if not cleaned:
        return None
    safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", cleaned)[:PORT_NAME_MAX]
    return safe or None


def _read(resp):
    """The whole body, up to webread's limit. Read with a limit, http.client says nothing about a body cut short."""
    raw = webread.read(resp)
    if resp.length:
        raise http.client.IncompleteRead(raw, resp.length)
    return raw


def _extract_cookie(set_cookie_headers):
    for hdr in set_cookie_headers:
        m = re.search(r"\bsession=([^;\s]+)", hdr or "")
        if m:
            return m.group(1)
    return None


def parse_system_cfg_kv(text):
    """Parse UniFi system_cfg text into a plain {key: value} dict (for backend.apply_poe)."""
    kv = {}
    for line in (text or "").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            kv[k.strip()] = v.strip()
    return kv


def ports_up(traffic_json):
    """The ports with a link."""
    return {int(t["port"]) for t in traffic_json or [] if "port" in t and str(t.get("link") or "DOWN").upper() != "DOWN"}


def parse_port_counters(counters_json):
    """The two 64-bit octet counters from /counters.json?port=N.

    Counter 0 is ifInOctets (rx_bytes) and 1 is ifOutOctets (tx_bytes) of the RTL8372/RTL8373 port MIB.
    """
    if not isinstance(counters_json, list) or len(counters_json) < 2:
        return {}
    out = {}
    for name, pos in (("rx_bytes", 0), ("tx_bytes", 1)):
        value = _parse_int(counters_json[pos], None)
        if value is not None:
            out[name] = value
    return out


def parse_port_table(ports_json, traffic_json, l2_entries=None, counters_json=None):
    """Build UniFi port_table rows from /ports.json, /traffic.json, optional /l2.json entries and
    /counters.json?port=N values.

    Uses polled.row() so counters the switch does not report are omitted rather than fabricated as 0.
    counters_json maps a physical port number to its /counters.json list; without it rx_bytes/tx_bytes
    are left out.
    """
    traffic_by_port = {int(t["port"]): t for t in (traffic_json or []) if "port" in t}
    macs_by_port = {}
    for entry in (l2_entries or []):
        p = entry.get("port")
        mac = str(entry.get("mac") or "").strip().lower()
        vid_raw = _parse_int(entry.get("vlan"), None, base=16)
        if isinstance(p, int) and mac:
            macs_by_port.setdefault(p, []).append({"mac": mac, "vlan": vid_raw or 1})

    rows = []
    for pinfo in sorted(ports_json or [], key=lambda x: int(x.get("port", 0))):
        idx = int(pinfo["port"])
        tinfo = traffic_by_port.get(idx, {})
        link = str(tinfo.get("link") or "DOWN").upper()
        up = link != "DOWN"
        speed = SPEED_MBPS.get(link, 0) if up else 0
        is_sfp = bool(pinfo.get("isSFP"))
        raw_enabled = bool(pinfo.get("enabled", True))
        # On SFP+, /ports.json's "enabled" means transceiver detected, not admin enable.
        enabled = True if is_sfp else raw_enabled
        name = portcfg.clean_name(pinfo.get("name")) or (f"SFP+ {idx}" if is_sfp else f"Port {idx}")
        macs = macs_by_port.get(idx, [])
        counters = parse_port_counters((counters_json or {}).get(idx))
        counters.update({
            "rx_packets": _parse_int(tinfo.get("rxG")),
            "tx_packets": _parse_int(tinfo.get("txG")),
            "rx_errors": _parse_int(tinfo.get("rxB")),
            "tx_errors": _parse_int(tinfo.get("txB")),
        })
        extra = {}
        if not macs:
            extra["mac_table_count"] = _parse_int(tinfo.get("macs"))
        if is_sfp:
            extra["sfp_found"] = raw_enabled
            if pinfo.get("sfp_vendor"):
                extra["sfp_vendor"] = str(pinfo["sfp_vendor"]).strip()
            if pinfo.get("sfp_model"):
                extra["sfp_part"] = str(pinfo["sfp_model"]).strip()
            if pinfo.get("sfp_serial"):
                extra["sfp_serial"] = str(pinfo["sfp_serial"]).strip()
            temp = _parse_sfp_temp_c(pinfo.get("sfp_temp"))
            if temp is not None:
                extra["sfp_temperature"] = str(temp)
        rows.append(polled.row(
            idx=idx,
            name=name,
            up=up,
            speed=speed,
            sfp=is_sfp,
            full_duplex=up,
            enable=enabled,
            macs=macs,
            counters=counters,
            **extra,
        ))
    return rows


def parse_system_info(info_json):
    """Map /information.json into dragoman's system() dict."""
    info = info_json or {}
    uptime = _parse_int(info.get("uptime"), 0, base=16)
    out = {
        "uptime": uptime,
        "hostname": str(info.get("hostname") or "").strip(),
        "version": str(info.get("sw_ver") or "").strip(),
        "model": str(info.get("hw_ver") or "").strip(),
        "pcb": str(info.get("pcb_ver") or "").strip(),
        "mac": str(info.get("mac_address") or "").strip().lower(),
    }
    return {k: v for k, v in out.items() if v not in ("", None)}


def parse_environment(info_json):
    """Extract chip temperature from /information.json for dragoman's environment() dict."""
    raw = (info_json or {}).get("chip_temp")
    if raw is None:
        return {}
    m = re.search(r"-?\d+(?:\.\d+)?", str(raw))
    if not m:
        return {}
    temp = float(m.group(0))
    return {"has_temperature": True, "general_temperature": int(round(temp)), "overheating": temp >= 85.0}


def parse_poe_status(poe_json):
    """Parse /poe.json into ({port_idx: readings}, budget_w)."""
    data = poe_json or {}
    budget = int(data.get("budget") or 0)
    out = {}
    for entry in data.get("ports") or []:
        port = int(entry["port"])
        admin_on = bool(entry.get("admin"))
        powered = bool(entry.get("on"))
        v2 = int(entry.get("v2") or 0)
        ma = int(entry.get("ma") or 0)
        volts = (v2 / 2.0) if powered else 0.0
        watts = (volts * ma / 1000.0) if powered else 0.0
        cls = int(entry.get("class", 0xff))
        out[port] = {
            "poe_mode": "auto" if admin_on else "off",
            "poe_enable": powered,
            "poe_good": powered,
            "poe_class": POE_CLASS_NAMES.get(cls, "Unknown") if powered else "Unknown",
            "poe_power": f"{watts:.2f}",
            "poe_voltage": f"{volts:.2f}",
            "poe_current": str(ma if powered else 0),
        }
    return out, budget


def parse_config(ports_json, vlanlist_json, vlans_by_id):
    """Build a portcfg.Config from RTLPlayground's live JSON responses.

    `Port.poe` stays None here: `RtlPlaygroundBackend.read_config()` fills it in from /poe.json.
    """
    native = {}
    tagged = {}
    vlan_ids = set()
    for v in (vlanlist_json or {}).get("vlan") or []:
        vid = int(v["id"])
        vlan_ids.add(vid)
        detail = vlans_by_id.get(vid) or {}
        for p in detail.get("tagged_members") or []:
            tagged.setdefault(int(p), set()).add(vid)
        for p in detail.get("pvid") or []:
            native[int(p)] = vid
        for p in detail.get("untagged_members") or []:
            native.setdefault(int(p), vid)

    ports = {}
    for pinfo in sorted(ports_json or [], key=lambda x: int(x.get("port", 0))):
        idx = int(pinfo["port"])
        is_sfp = bool(pinfo.get("isSFP"))
        enabled = True if is_sfp else bool(pinfo.get("enabled", True))
        name = sanitize_port_name(pinfo.get("name"))
        ports[idx] = portcfg.Port(
            enabled=enabled,
            name=name,
            native=native.get(idx),
            tagged=frozenset(tagged.get(idx, set())),
        )
    return portcfg.Config(
        ports=ports,
        vlans=frozenset(vlan_ids) if vlan_ids else frozenset(),
    )


def _format_vlan_members(vid, cfg):
    """Return member tokens (e.g. ['1', '2t', '6t']) for VLAN `vid` from a portcfg.Config."""
    tokens = []
    for idx in sorted(cfg.ports):
        p = cfg.ports[idx]
        if p.native == vid:
            tokens.append(str(idx))
        elif isinstance(p.tagged, frozenset) and vid in p.tagged:
            tokens.append(f"{idx}t")
    return tokens


def vlan_members(vlans_by_id):
    """{VLAN: member tokens} as the switch has them. A Config names a port's untagged VLAN by its PVID, so it does not show a port
    that is an untagged member of another VLAN too, or none of the VLAN of its PVID."""
    out = {}
    for vid, detail in vlans_by_id.items():
        members = [(int(p), "") for p in detail.get("untagged_members") or []] + [(int(p), "t") for p in detail.get("tagged_members") or []]
        out[vid] = tuple(f"{p}{t}" for p, t in sorted(members))
    return out


def written_vlans(commands):
    """{VLAN: the member tokens it has after `commands`, None when they delete it}."""
    out = {}
    for words in (c.split() for c in commands):
        if words[0] == "vlan":
            out[int(words[1])] = None if words[2:] == ["d"] else tuple(words[2:])
    return out


def _hidden_changes(writes, members, uplink, protect):
    """What `writes` ({VLAN: member tokens}) would change on a port in `protect`, or on the uplink's untagged VLANs, that two Configs
    do not show: they have a port untagged in the VLAN of its PVID, and only there."""
    out = []
    for vid, tokens in sorted(writes.items()):
        for token in sorted(set(members.get(vid, ())) ^ set(tokens), key=lambda t: int(t.rstrip("t"))):
            port = int(token.rstrip("t"))
            if port in protect or (port == uplink and not token.endswith("t")):
                out.append(f"port {port} ({'RTLP_PROTECT' if port in protect else 'RTLP_UPLINK'}) would "
                           f"{'join' if token in tokens else 'leave'} VLAN {vid} ({'tagged' if token.endswith('t') else 'untagged'}): its "
                           "PVID and its untagged VLANs differ on the switch; make them the same there first")
    return out


def _used_vlans(cfg):
    vids = set()
    for p in cfg.ports.values():
        if p.native is not None:
            vids.add(p.native)
        if isinstance(p.tagged, frozenset):
            vids.update(p.tagged)
    return vids


def plan_commands(want, live, *, uplink=None, up=frozenset(), protect=frozenset(), mgmt_vlan=1, sfp_ports=frozenset(),
                  members=None, undo=None):
    """Compute (commands, refusals) to move RTLPlayground from `live` to `want`.

    Refuses the entire config when any protected port would change (using portcfg.protected()), when uplink has no link (`up` are
    the ports with one), when it would be disabled or lose its PoE, native VLAN or management VLAN, or when VLAN 1 / mgmt_vlan would have to be emptied.

    `members` are the real ones of the VLANs (vlan_members()): a protected port or the uplink that is untagged in another VLAN than
    that of its PVID is refused too, when a change would end that.

    `undo` is given when `want` is what the switch ran before: {VLAN that the change wrote: its member tokens before, None when there
    was no such VLAN}. Those VLANs are written again whatever `live` says of them, and no others. What is refused then only names
    what stays, and everything else is put back.
    """
    refusals = portcfg.protected(want, live, set(protect or ()), "RTLP_PROTECT")
    sfp = set(sfp_ports or ())

    if uplink:
        refusals += portcfg.no_link(uplink, up, "RTLP_UPLINK") + portcfg.powerless(want, live, uplink)
        wp, lp = want.ports[uplink], live.ports[uplink]
        if not wp.enabled and lp.enabled and uplink not in sfp:
            refusals.append(f"refusing to disable uplink port {uplink}")
        if wp.native != lp.native:
            refusals.append(f"refusing to change native VLAN of uplink port {uplink} ({lp.native} -> {wp.native})")
        if mgmt_vlan and mgmt_vlan != lp.native:
            live_tagged = lp.tagged if isinstance(lp.tagged, frozenset) else frozenset()
            want_tagged = wp.tagged if isinstance(wp.tagged, frozenset) else frozenset()
            if mgmt_vlan in live_tagged and mgmt_vlan not in want_tagged:
                refusals.append(f"refusing to remove management VLAN {mgmt_vlan} from uplink port {uplink}")

    want_vids = _used_vlans(want)
    live_vids = set(live.vlans or ())
    keep_vids = {1}
    if mgmt_vlan:
        keep_vids.add(int(mgmt_vlan))

    # Refuse emptying VLAN 1 or the active management VLAN while ports are still members on the switch.
    for vid in sorted(keep_vids):
        if undo is None and vid in live_vids and _format_vlan_members(vid, live) and not _format_vlan_members(vid, want):
            refusals.append(f"refusing to remove all ports from VLAN {vid}")

    # The PVID cannot be taken away, so a port without an untagged VLAN would never read back as wanted.
    for idx, p in sorted(want.ports.items()):
        if p.native is None and idx in live.ports and live.ports[idx].native is not None:
            refusals.append(f"port {idx} would have no untagged VLAN, which RTLPlayground cannot do")

    if undo is None:
        writes = {vid: _format_vlan_members(vid, want) for vid in want_vids}
        writes = {vid: tokens for vid, tokens in writes.items() if vid not in live_vids or tokens != _format_vlan_members(vid, live)}
        gone = live_vids - want_vids - keep_vids
    else:
        writes = {vid: tokens for vid, tokens in undo.items() if tokens is not None}
        gone = live_vids & {vid for vid, tokens in undo.items() if tokens is None}

    if undo is None and members is not None and not refusals:
        refusals = _hidden_changes({**writes, **dict.fromkeys(gone, ())}, members, uplink, set(protect or ()))
    if refusals and undo is None:
        return [], refusals

    commands = []

    # 1. VLANs: create/update desired VLANs before deleting removed ones so ports never lose membership.
    for vid, tokens in sorted(writes.items()):
        commands.append(" ".join(("vlan", str(vid), *tokens)))   # without a port, the firmware leaves the CPU port in it

    # 2. PVIDs
    for idx in sorted(want.ports):
        wp = want.ports[idx]
        lp = live.ports.get(idx)
        if lp is None:
            continue
        if wp.native is not None and wp.native != lp.native:
            commands.append(f"pvid {idx} {wp.native}")

    # 3. Port enable/disable (copper only) and custom name (including clearing back to default)
    for idx in sorted(want.ports):
        wp = want.ports[idx]
        lp = live.ports.get(idx)
        if lp is None:
            continue
        if idx not in sfp and wp.enabled != lp.enabled:
            commands.append(f"port {idx} {'on' if wp.enabled else 'off'}")
        want_name = sanitize_port_name(wp.name)
        if want_name != lp.name:
            if want_name:
                commands.append(f"port {idx} name {want_name}")
            else:
                # cmd_parser.c clears port_names[p][0] when `port <p> name` has no argument.
                commands.append(f"port {idx} name")

    # 4. PoE
    for idx, p in sorted(want.ports.items()):
        have = live.ports.get(idx)
        if have and None not in (p.poe, have.poe) and p.poe != have.poe:
            commands.append(f"poe port {idx} {'on' if p.poe else 'off'}")

    # 5. Delete removed VLANs (never VLAN 1 or mgmt_vlan, unless the change made them)
    for vid in sorted(gone):
        commands.append(f"vlan {vid} d")

    return commands, refusals


class Client:
    """Minimal stdlib HTTP client for RTLPlayground's web UI and CLI-over-HTTP."""

    def __init__(self, host, port=80, password="", timeout=TIMEOUT):
        self.host = host
        self.port = int(port)
        self.password = password
        self.timeout = timeout
        self._cookie = None
        self._auth_fail_at = 0.0
        self.end = None   # when the read that runs now must be over (webread.in_time)

    def _conn(self):
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def _request(self, method, path, body=None, content_type=None, retry_auth=True):
        headers = {"Connection": "close"}
        if self._cookie:
            headers["Cookie"] = f"session={self._cookie}"
        if content_type:
            headers["Content-Type"] = content_type
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn = self._conn()
        try:
            with webread.deadline(conn, webread.left(self.end)):
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = _read(resp)
            status = resp.status
            location = resp.getheader("Location") or ""
            set_cookies = resp.headers.get_all("Set-Cookie") or []
        except http.client.HTTPException as exc:   # an answer cut short, for one: no OSError by itself
            raise HttpError(f"{method} {path}: {type(exc).__name__}: {exc}") from None
        finally:
            conn.close()

        # Session expired or missing -> re-authenticate once.
        if retry_auth and (status == 401 or (status == 302 and "login.html" in location)):
            self._cookie = None
            self.login()
            return self._request(method, path, body=body, content_type=content_type, retry_auth=False)
        return status, raw, location, set_cookies

    def login(self):
        now = time.monotonic()
        if self._auth_fail_at and now - self._auth_fail_at < LOGIN_BACKOFF:
            raise AuthError(f"RTLPlayground login on {self.host} refused recently; backing off")
        body = urllib.parse.urlencode({"pwd": self.password}).encode("ascii")
        conn = self._conn()
        try:
            with webread.deadline(conn, webread.left(self.end)):
                conn.request("POST", "/login", body=body, headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Content-Length": str(len(body)),
                    "Connection": "close",
                })
                resp = conn.getresponse()
                _read(resp)
            location = resp.getheader("Location") or ""
            set_cookies = resp.headers.get_all("Set-Cookie") or []
        except http.client.HTTPException as exc:
            raise HttpError(f"POST /login: {type(exc).__name__}: {exc}") from None
        finally:
            conn.close()
        cookie = _extract_cookie(set_cookies)
        if not cookie or "login.html" in location:
            self._auth_fail_at = now
            raise AuthError(f"RTLPlayground login on {self.host} refused")
        self._auth_fail_at = 0.0
        self._cookie = cookie

    def get_json(self, path):
        status, raw, _, _ = self._request("GET", path)
        if status != 200:
            raise HttpError(f"GET {path} returned HTTP {status}")
        return json.loads(raw.decode("utf-8", errors="replace"))

    def run_cmd(self, cmd):
        body = (cmd.strip() + "\n").encode("utf-8")
        status, raw, _, _ = self._request("POST", "/cmd", body=body, content_type="text/plain")
        text = raw.decode("utf-8", errors="replace")
        if status != 200:
            raise HttpError(f"POST /cmd {cmd!r} failed (HTTP {status}): {text.strip()}")
        return text

    def information(self):
        return self.get_json("/information.json")

    def ports(self):
        ports = self.get_json("/ports.json")
        if isinstance(ports, list) and len(ports) > MAX_PORTS:   # each is asked for its counters
            raise HttpError(f"/ports.json lists {len(ports)} ports")
        return ports

    def traffic(self):
        return self.get_json("/traffic.json")

    def vlanlist(self):
        return self.get_json("/vlanlist.json")

    def vlan(self, vid):
        return self.get_json(f"/vlan.json?vid={int(vid)}")

    def poe(self):
        return self.get_json("/poe.json")

    def counters(self, port):
        return self.get_json(f"/counters.json?port={int(port)}")

    def l2_all(self):
        entries = []
        seen = set()
        idx = 0
        for _ in range(MAX_L2_PAGES):
            page = self.get_json(f"/l2.json?idx={idx}")
            if not page:
                break
            added = 0
            last_idx = None
            for e in page:
                key = (e.get("vlan"), e.get("mac"))
                if key not in seen:
                    seen.add(key)
                    entries.append(e)
                    added += 1
                # Firmware emits 4-digit hex with no '0x' prefix (page_impl.c:419-424).
                raw_idx = _parse_int(e.get("idx"), None, base=16)
                if raw_idx is not None:
                    last_idx = raw_idx
            if added == 0 or last_idx is None:
                break
            nxt = (last_idx + 1) & 0xfff
            if nxt == 0 or nxt <= idx:
                break
            idx = nxt
        return entries

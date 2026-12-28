"""802.1X port authentication and its RADIUS servers for the Cisco backend (docs/cisco.md, "802.1X").

UniFi system_cfg                        IOS-XE 16.12 (the "authentication" syntax a 3850 runs by default)
switch.dot1x.status=enabled             dot1x system-auth-control, aaa authentication dot1x default group unifi
switch.radius.auth.N.ip/.port/.secret   radius server unifi-N (address, auth-port, acct-port, key), all of them in
                                        aaa group server radius unifi (CISCO_RADIUS_VRF / CISCO_RADIUS_SOURCE there)
switch.dot1x.dynvlan=enabled            aaa authorization network default group unifi (a VLAN in the Access-Accept
                                        places the port; without authorization IOS ignores it)
switch.dot1x.guest_vlan=<id>            authentication event fail / no-response action authorize vlan <id>, on
                                        access ports that authenticate (IOS assigns VLANs to access ports only)
switch.port.N.dot1x.mode                per port, below
switch.port.N.dot1x.idle_timeout        authentication timer inactivity <s> (sent with mac_based)
switch.dot1x.status=disabled            no dot1x system-auth-control, no aaa authentication dot1x default, and the
                                        agent's own servers, group and authorization line removed

Port modes, as UniFi's help describes them (help.ui.com 115004589707) and as IOS has them:
  force_authorized    (802.1X on, no method)  nothing: an IOS port with no authentication lines is open
  auto                Credentials: one host authenticating opens the port to every host behind it
                                              -> host-mode multi-host, port-control auto
  multi_host          Multiple Credentials: each host authenticates; only those pass
                                              -> host-mode multi-auth, port-control auto
  mac_based           MAC Address: each host, by 802.1X or by its MAC as user name and password
                                              -> host-mode multi-auth, port-control auto, mab
  force_unauthorized  Always Unauthorized: the port passes nothing
                                              -> port-control force-unauthorized
Every controlled port also gets `dot1x pae authenticator`, and the authenticating ones `authentication periodic`
with `authentication timer reauthenticate server` (re-authenticate only when the server sends a Session-Timeout).
UniFi's `multi_host` is IOS's multi-auth, not IOS's multi-host: the names cross.

render writes only the lines that turn something on; undo() removes the port lines a new config no longer has, and
block_commands() removes the agent's servers, group and authorization line, the same way as port policy.

The RADIUS secret goes to the switch in `key 0 <secret>` and nowhere else: every log line of the dragoman loggers
passes mask(), which hides each secret seen and every `key ...` line, whatever form IOS shows it in.
"""

import logging
import os
import ipaddress
import re

from cisco_num import ascii_int

BLOCK = "@dot1x"                      # the global block's key in render()'s output and the applied record
GROUP = "unifi"                       # the agent's server group; its servers are unifi-1, unifi-2, ...
SERVER_PREFIX = "unifi-"
SERVER_RE = re.compile(rf"radius server ({re.escape(SERVER_PREFIX)}\d+)$")
GROUP_LINE = f"aaa group server radius {GROUP}"
AUTHC = f"aaa authentication dot1x default group {GROUP}"
AUTHZ = f"aaa authorization network default group {GROUP}"
SYSTEM = "dot1x system-auth-control"
# The MAB user name as UniFi documents it, twelve upper-case hex digits (IOS's default is lower case). IOS needs a
# separator even for one group of twelve, and shows the line as typed (16.12).
MAB_FORMAT = "mab request format attribute 1 groupsize 12 separator - uppercase"
MODES = ("force_authorized", "auto", "multi_host", "mac_based", "force_unauthorized")
HOST_MODE = {"auto": "multi-host", "multi_host": "multi-auth", "mac_based": "multi-auth"}
# Seconds IOS takes for `authentication timer inactivity` (UniFi's MAC Address idle timeout).
IDLE_MIN, IDLE_MAX = 1, 65535

# Port lines this module writes, for undo(): (regex of a line on the port, the command that removes it). Proven on
# 16.12: each `no` form is accepted when nothing is set. `authentication open` (fail open) is never written; one
# typed by hand is removed, or a port UniFi closes would pass everything.
_FAMILIES = (
    (re.compile(r"authentication port-control \S+"), "no authentication port-control"),
    (re.compile(r"authentication host-mode \S+"), "no authentication host-mode"),
    (re.compile(r"authentication periodic"), "no authentication periodic"),
    (re.compile(r"authentication timer reauthenticate( .*)?"), "no authentication timer reauthenticate"),
    (re.compile(r"authentication timer inactivity( .*)?"), "no authentication timer inactivity"),
    (re.compile(r"authentication event fail( .*)?"), "no authentication event fail"),
    (re.compile(r"authentication event no-response( .*)?"), "no authentication event no-response"),
    (re.compile(r"authentication open"), "no authentication open"),
    (re.compile(r"mab"), "no mab"),
    (re.compile(r"dot1x pae \S+"), "no dot1x pae"),
)

# --- secrets in logs --------------------------------------------------------------------------------------------
_SECRETS = set()
# A `key` command as typed (`key 0 s3cret`) or as IOS shows it (`key s3cret`, `key 7 0822455D0A16`), where the
# agent logs a command: at the start of a line, after ": " (drift, held pushes), after "<- " (IOS errors) or a quote
# (a session error). Prose such as "new key received" is left alone. It runs to the end of the line, as a secret may hold
# a quote; only a session error (cisco_session.shown), which has no secret, keeps the words after its command.
_KEY_RE = re.compile(r"(^|: |<- |['\"])([ \t]*)key(?: [0-7])? +(?!<secret>'\))[^\n]+", re.M)


def remember(secret):
    """Register a secret for mask()."""
    if secret:
        _SECRETS.add(secret)


def mask(text):
    """text with every remembered secret and every `key ...` argument replaced."""
    for s in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(s, "<secret>")
    return _KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}key <secret>", text)


class MaskFilter(logging.Filter):
    """Rewrites a record's message through mask() before any handler sees it."""

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        masked = mask(msg)
        if masked != msg or record.args:
            record.msg, record.args = masked, None
        return True


_FILTER = MaskFilter()
for _name in ("dragoman", "dragoman.cisco"):
    # A logger's filters see only the records logged through it, so each logger the agent uses gets one.
    if _FILTER not in logging.getLogger(_name).filters:
        logging.getLogger(_name).addFilter(_FILTER)


# --- type 7 -----------------------------------------------------------------------------------------------------
_XLAT = b"dsfd;kfoA,.iyewrkldJKDHSUBsgvca69834ncxv9873254k;fg87"


def decode7(text):
    """A Cisco type 7 string in clear (IOS shows a RADIUS key so with `service password-encryption`); None if it
    is not one. Type 7 is a fixed XOR, not encryption: drift compares the clear key."""
    try:
        seed = int(text[:2])
        raw = bytes.fromhex(text[2:])
    except ValueError:
        return None
    if not 0 <= seed <= 15:
        return None
    try:
        return bytes(b ^ _XLAT[(seed + i) % len(_XLAT)] for i, b in enumerate(raw)).decode("ascii")
    except (UnicodeDecodeError, IndexError):
        return None


KEY_LINE_RE = re.compile(r"key(?: ([067]))? (\S.*)")


def canonical_key(line):
    """A `key` line in one form: `key 0 s`, `key s` and `key 7 <s encoded>` all become `key s`. A type 6 (AES) key
    cannot be read back and stays as shown."""
    m = KEY_LINE_RE.fullmatch(line)
    if not m:
        return line
    kind, value = m.groups()
    if kind == "7":
        clear = decode7(value)
        return f"key {clear}" if clear is not None else line
    if kind == "6":
        return line
    return f"key {value}"


# --- reading the config -----------------------------------------------------------------------------------------
def parse(kv):
    """The 802.1X part of system_cfg, or None when the controller sends no `switch.dot1x.status` (it sends it to a
    device that claims 802.1X: `disabled` alone while the site's 802.1X Control is off)."""
    status = kv.get("switch.dot1x.status")
    if status is None:
        return None
    servers = {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.radius\.auth\.(\d+)\.(ip|port|secret)", k)
        if m:
            servers.setdefault(int(m.group(1)), {})[m.group(2)] = v
    for s in servers.values():
        remember(s.get("secret"))
    guest = kv.get("switch.dot1x.guest_vlan", "")
    return {"enabled": status == "enabled", "dynvlan": kv.get("switch.dot1x.dynvlan") == "enabled",
            "guest_vlan": ascii_int(guest, 1, 4094),
            "servers": [servers[n] for n in sorted(servers)]}


def checked(d, vlan_ids, notes):
    """`d` with an Unauthorized VLAN the site does not have dropped (IOS would take it and then fail to place
    anyone in it)."""
    if d and d["enabled"] and d["guest_vlan"] and d["guest_vlan"] not in vlan_ids:
        notes.append(f"802.1X Unauthorized VLAN {d['guest_vlan']} is not one of the site's VLANs; not set")
        return dict(d, guest_vlan=None)
    return d


def settings(vrf=None, source=None):
    """CISCO_RADIUS_VRF and CISCO_RADIUS_SOURCE: the VRF and source interface the switch's RADIUS requests use
    (a Catalyst managed through Gi0/0 in Mgmt-vrf reaches its RADIUS server only there). A value IOS would not
    take as one word refuses the start, like CISCO_STP_MODE."""
    if vrf is None:
        vrf = os.environ.get("CISCO_RADIUS_VRF", "")
    if source is None:
        source = os.environ.get("CISCO_RADIUS_SOURCE", "")
    out = {}
    for name, value in (("CISCO_RADIUS_VRF", vrf), ("CISCO_RADIUS_SOURCE", source)):
        v = value.strip()
        if v and not re.fullmatch(r"[A-Za-z][\w./:-]{0,63}", v):
            raise ValueError(f"{name}={v!r} is not a VRF or interface name")
        out[name] = v or None
    return out["CISCO_RADIUS_VRF"], out["CISCO_RADIUS_SOURCE"]


def _server(n, s, notes):
    """The lines of one RADIUS server, or None when IOS cannot take it."""
    ip, port, secret = s.get("ip", ""), s.get("port", "1812"), s.get("secret", "")
    try:
        ip = str(ipaddress.IPv4Address(ip))
    except ValueError:
        notes.append(f"RADIUS server {n}: address {ip!r} is not an IPv4 address; not translated")
        return None
    port = ascii_int(port, 1, 65534)
    if port is None:
        notes.append(f"RADIUS server {n} ({ip}): port {s.get('port')!r} is not usable; not translated")
        return None
    # Typed on a vty, `?` calls up IOS's help (the line never completes). Spaces and keys over 128 characters were
    # not tried on IOS; UniFi makes its secrets from letters and digits. Such a key is refused, not half-typed.
    if not re.fullmatch(r"[\x21-\x7e]{1,128}", secret) or "?" in secret:
        notes.append(f"RADIUS server {n} ({ip}): its secret cannot be typed into IOS (empty, over 128 characters, "
                     "a space, a '?', or a character outside printable ASCII); not translated")
        return None
    # IOS's default accounting port is 1646 (seen on 16.12); UniFi sends none, so the next port, as 1812/1813.
    return [f"radius server {SERVER_PREFIX}{n}", f" address ipv4 {ip} auth-port {port} acct-port {int(port) + 1}",
            f" key 0 {secret}", " exit"]


def global_block(d, notes, vrf=None, source=None, mab=False):
    """The "@dot1x" block: sent whole when any line changes (servers and the group are sub-modes). `mab` adds
    MAB_FORMAT when a port authenticates by MAC."""
    if d is None:
        return []
    if not d["enabled"]:
        return [f"no {SYSTEM}", "no aaa authentication dot1x default"]
    out, names = [], []
    for n, s in enumerate(d["servers"], start=1):
        lines = _server(n, s, notes)
        if lines:
            out += lines
            names.append(f"{SERVER_PREFIX}{n}")
    if not names:
        # Fail closed, as a UniFi switch whose RADIUS server does not answer: controlled ports admit nobody.
        notes.append("802.1X is on but no RADIUS server could be translated: controlled ports will admit nobody")
    out.append(GROUP_LINE)
    out += [f" server name {n}" for n in names]
    if vrf:
        out.append(f" ip vrf forwarding {vrf}")
    if source:
        out.append(f" ip radius source-interface {source}")
    out += [" exit", AUTHC]
    if d["dynvlan"]:
        out.append(AUTHZ)
    if mab:
        out.append(MAB_FORMAT)
    out.append(SYSTEM)
    return out


def port_lines(d, p, idx, access, notes, why_not=None):
    """IOS lines for UniFi port idx's 802.1X: `d` is parse()'s result, `p` the port's keys, `access` whether the
    port is an access port (nothing tagged). `why_not` names a reason the port cannot authenticate (an aggregation
    member, a mirror destination, the uplink): its mode is logged and nothing written."""
    if not d or not d["enabled"]:
        return []
    mode = p.get("dot1x.mode", "force_authorized")
    if mode not in MODES:
        notes.append(f"port {idx}: 802.1X mode {mode!r} unknown; port left open")
        return []
    if mode == "force_authorized":
        return []
    if why_not:
        notes.append(f"port {idx}: 802.1X {mode} not translated on {why_not}; the port stays open")
        return []
    if mode == "force_unauthorized":
        return ["authentication port-control force-unauthorized", "dot1x pae authenticator"]
    lines = [f"authentication host-mode {HOST_MODE[mode]}", "authentication port-control auto",
             "authentication periodic", "authentication timer reauthenticate server"]
    if mode == "mac_based":
        lines.append("mab")
        t = p.get("dot1x.idle_timeout", "")
        secs = ascii_int(t, IDLE_MIN, IDLE_MAX)
        if secs is not None:
            lines.append(f"authentication timer inactivity {secs}")
        elif t:
            notes.append(f"port {idx}: 802.1X idle timeout {t!r} is outside {IDLE_MIN}-{IDLE_MAX} s; not set")
    if d["guest_vlan"]:
        if access:
            v = d["guest_vlan"]
            lines += [f"authentication event fail action authorize vlan {v}",
                      f"authentication event no-response action authorize vlan {v}"]
        else:
            notes.append(f"port {idx}: 802.1X Unauthorized VLAN {d['guest_vlan']} not set on a trunk (IOS assigns "
                         "VLANs to access ports only)")
    return lines + ["dot1x pae authenticator"]


def undo(old, new):
    """Commands removing the 802.1X lines in `old` (the lines last applied to a port, or what the switch shows for
    it) that `new` lacks. A line of a family still wanted with another value is overwritten and needs none."""
    out, new = [], [l.strip() for l in new]
    for l in (x.strip() for x in old or []):
        if l in new:
            continue
        for rx, neg in _FAMILIES:
            if rx.fullmatch(l):
                if neg not in out and not any(rx.fullmatch(n) for n in new):
                    out.append(neg)
                break
    return out


# --- the global block against the switch ------------------------------------------------------------------------
def _ours(lines):
    """({server name: its lines}, group child lines or None, {AUTHZ, MAB_FORMAT present}) of a block in the form
    global_block() writes."""
    servers, group, flags, cur = {}, None, set(), None
    for l in lines:
        if l[:1] == " ":
            if cur is not None:
                cur.append(l)
            continue
        cur = None
        m = SERVER_RE.fullmatch(l)
        if m:
            cur = servers.setdefault(m.group(1), [])
        elif l == GROUP_LINE:
            group = cur = []
        elif l in (AUTHZ, MAB_FORMAT):
            flags.add(l)
    return servers, group, flags


def block_commands(desired, base):
    """The commands for the "@dot1x" block: the desired lines, plus the removal of what `base` (the record, or the
    switch's own lines, live_lines()) has of the agent's and `desired` no longer does. IOS adds a `server name` to
    a group, so a server leaving it is named; the group goes only once nothing points at it."""
    if not desired:
        return []   # the controller says nothing of 802.1X: the switch's lines are left alone
    want_srv, want_grp, want_flags = _ours(desired)
    have_srv, have_grp, have_flags = _ours(base or [])
    gone = sorted(set(have_srv) - set(want_srv), key=lambda n: int(n.rsplit("-", 1)[1]))
    out = []
    for l in desired:
        out.append(l)
        if l == GROUP_LINE and have_grp is not None:
            wanted = {c.strip() for c in want_grp or []}
            out += [f" no {c.strip()}" for c in have_grp if c.strip().startswith(("server name ", "ip vrf forwarding",
                                                                                   "ip radius source-interface"))
                    and c.strip() not in wanted]
    if AUTHZ in have_flags - want_flags:
        out.append("no aaa authorization network default")
    if MAB_FORMAT in have_flags - want_flags:
        out.append("no mab request format attribute 1")
    if have_grp is not None and want_grp is None:
        out.append(f"no {GROUP_LINE}")
    return out + [f"no radius server {n}" for n in gone]


def live_lines(sections):
    """The switch's own lines of what global_block() writes (parse_running's sections), in block form, for a
    repair: block_commands() then removes what the controller's config no longer has."""
    out = []
    for parent, kids in sections.items():
        if SERVER_RE.fullmatch(parent) or parent == GROUP_LINE:
            out += [parent] + [f" {k}" for k in kids]
        elif parent in (AUTHC, AUTHZ, SYSTEM, MAB_FORMAT):
            out.append(parent)
    return out


def stale(desired, sections):
    """Lines of the agent's servers and group that the switch runs and `desired` lacks (drift reports them; the
    repair removes them through block_commands). Nothing while the controller says nothing of 802.1X."""
    if not desired:
        return []
    want_srv, want_grp, want_flags = _ours(desired)
    out = [p for p in sections if SERVER_RE.fullmatch(p) and SERVER_RE.fullmatch(p).group(1) not in want_srv]
    if want_grp is None and GROUP_LINE in sections:
        out.append(GROUP_LINE)
    return out + [f for f in (AUTHZ, MAB_FORMAT) if f in sections and f not in want_flags]


# --- what the port table reports --------------------------------------------------------------------------------
SESSIONS = "show authentication sessions"
_REPORT = {"force_authorized": "force_auth", "force_unauthorized": "force_unauth", "auto": "auto",
           "multi_host": "auto", "mac_based": "mac_based"}


def parse_sessions(text):
    """`show authentication sessions` -> {short port name: True if a host on it is authorized}. A row is
    `Interface  MAC  Method  Domain  Status  Fg  Session ID`; IOS writes Status `Auth` for an authorized host
    (`Unauth`, `Authz Failed`, ... otherwise). "No sessions currently exist" is an empty table."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 5 and re.fullmatch(r"[A-Z][a-z]{1,2}\d+(/\d+)*", parts[0]) \
                and re.fullmatch(r"[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}", parts[1]):
            out[parts[0]] = out.get(parts[0], False) or "Auth" in parts[4:6]
    return out


def port_fields(d, p, lines, authorized):
    """dot1x_mode and dot1x_status for the port table. `lines` are the port's applied lines (what IOS was told),
    `authorized` whether `show authentication sessions` lists an authorized host on it (None before a read). Words
    as UniFi's own switches report them (disunified's reading, NOTICE): 802.1X off is unknown/disabled."""
    if not d or not d["enabled"]:
        return {"dot1x_mode": "unknown", "dot1x_status": "disabled"}
    mode = p.get("dot1x.mode", "force_authorized")
    controlled = any(l.strip().startswith("authentication port-control ") for l in lines or [])
    if mode not in _REPORT or (mode != "force_authorized" and not controlled):
        # Not translated (an aggregation member, the uplink, ...): the port is open, and says so.
        return {"dot1x_mode": "force_auth", "dot1x_status": "authorized"}
    status = {"force_authorized": "authorized", "force_unauthorized": "unauthorized"}.get(
        mode, "authorized" if authorized else "unauthorized")
    return {"dot1x_mode": _REPORT[mode], "dot1x_status": status}

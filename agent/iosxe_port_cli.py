"""Single-port running-config changes on a pinned 3850, IOS XE 16.12.

The caller owns the interface and VLAN allowlists, SNMP identity and serialization.
Only explicit static access or finite 802.1Q trunks with an untagged native VLAN.
No config save, VLAN creation, power commands or retry of an uncertain write.
"""

import asyncio
import re
from typing import NamedTuple

import asyncssh

import cisco_session
from iosxe_power import PowerCLI, PowerError, _platform, _run


_PORT = re.compile(r"(TenGigabitEthernet|GigabitEthernet)([1-8])/([01])/([1-9]|[1-3][0-9]|4[0-8])")
_VID = r"[1-9][0-9]{0,3}"
_PASSIVE = re.compile(r"description .+|switchport nonegotiate|power inline (?:auto|never)"
                      r"|spanning-tree (?:portfast(?: edge)?|bpduguard enable)")
_ALLOWED = "switchport trunk allowed vlan"
_NATIVE = "switchport trunk native vlan"
_ACCESS = "switchport access vlan"


def _vlan(v):
    return type(v) is int and 1 <= v <= 4094 and not 1002 <= v <= 1005


class Profile(NamedTuple):
    enabled: bool
    native: int
    tagged: frozenset[int]

    def validate(self):
        # Bound the entire replacement list to one short IOS command, even without ranges.
        if (type(self.enabled) is not bool or not _vlan(self.native)
                or type(self.tagged) is not frozenset or len(self.tagged) > 16
                or not all(map(_vlan, self.tagged)) or self.native in self.tagged):
            raise PowerError("invalid admin state, native VLAN or tagged VLAN set")


class _Config(NamedTuple):
    """Also represents intermediate states. None means the dormant IOS default ALL."""
    enabled: bool
    trunk: bool
    access: int
    native: int
    allowed: frozenset[int] | None
    passive: tuple[str, ...]

    def profile(self):
        if self.trunk:
            if self.access != 1 or not self.allowed or self.native not in self.allowed or len(self.allowed) < 2:
                raise PowerError("expected a finite trunk with native and tagged VLANs")
            return Profile(self.enabled, self.native, self.allowed - {self.native})
        if self.native != 1 or self.allowed is not None:
            raise PowerError("unexpected dormant trunk settings")
        return Profile(self.enabled, self.access, frozenset())

    def target(self, profile):
        if profile.tagged:
            return _Config(profile.enabled, True, 1, profile.native, profile.tagged | {profile.native}, self.passive)
        return _Config(profile.enabled, False, profile.native, 1, None, self.passive)


def _allowed(text):
    if text == "none":
        return frozenset()
    ids = set()
    for item in text.split(","):
        m = re.fullmatch(f"({_VID})(?:-({_VID}))?", item)
        if not m:
            raise PowerError("expected explicit trunk VLAN ranges")
        lo, hi = int(m[1]), int(m[2] or m[1])
        if lo > hi or len(ids) + hi - lo + 1 > 17:
            raise PowerError("unexpected trunk VLAN range")
        for v in range(lo, hi + 1):
            if not _vlan(v) or v in ids:
                raise PowerError("invalid or duplicated trunk VLAN")
            ids.add(v)
    return frozenset(ids)


def _configured(text, name):
    lines = [s.strip() for s in text.splitlines() if s.strip() not in ("", "!")]
    for header in (r"Building configuration\.\.\.", r"Current configuration\s*:\s*[0-9]+ bytes"):
        if lines and re.fullmatch(header, lines[0]):
            lines.pop(0)
    if not lines or lines[0] != "interface " + name or lines[-1] != "end":
        raise PowerError("incomplete or unexpected interface configuration")
    values, passive = {}, {}
    for line in lines[1:-1]:
        if m := re.fullmatch(r"switchport mode (access|trunk)", line):
            key, value = "trunk", m[1] == "trunk"
        elif line == "shutdown":
            key, value = "enabled", False
        elif m := re.fullmatch(f"({_ACCESS}|{_NATIVE}) ({_VID})", line):
            key, value = "access" if m[1] == _ACCESS else "native", int(m[2])
            if not _vlan(value):
                raise PowerError("unexpected access or native VLAN")
        elif line.startswith(_ALLOWED + " "):
            key, value = "allowed", _allowed(line[len(_ALLOWED) + 1:])
        elif _PASSIVE.fullmatch(line):
            key = " ".join(line.split()[:2]) if line.startswith("spanning-tree ") else line.split()[0]
            if key in passive:
                raise PowerError("ambiguous interface policy")
            passive[key] = line
            continue
        else:
            raise PowerError("unsupported interface mode or policy")
        if key in values:
            raise PowerError("ambiguous interface configuration")
        values[key] = value
    if "trunk" not in values:
        raise PowerError("expected explicit access or trunk mode")
    return _Config(values.get("enabled", True), values["trunk"], values.get("access", 1),
                   values.get("native", 1), values.get("allowed"), tuple(passive.values()))


def _operational(name, short, config, status, switchport):
    link = status.partition("\n")[0].strip()
    up = link == name + " is up, line protocol is up (connected)"
    down = link == name + " is down, line protocol is down (notconnect)"
    disabled = link == name + " is administratively down, line protocol is down (disabled)"
    if not ((up or down) if config.enabled else disabled):
        raise PowerError("unexpected link or administrative state")
    fields = {}
    for line in switchport.splitlines():
        key, sep, value = line.strip().partition(":")
        if sep:
            if key in fields:
                raise PowerError("ambiguous switchport status")
            fields[key] = value.strip()
    mode = "trunk" if config.trunk else "static access"
    expected = {"Name": short, "Switchport": "Enabled", "Administrative Mode": mode,
                "Operational Mode": mode if up else "down", "Administrative Trunking Encapsulation": "dot1q",
                "Voice VLAN": "none", "Protected": "false"}
    if (any(fields.get(k) != v for k, v in expected.items())
            or fields.get("Operational private-vlan", "none") != "none"
            or "Capture Mode Enabled" in switchport):
        raise PowerError("switchport identity, policy or mode mismatch")
    for k, v in (("Access Mode VLAN", config.access), ("Trunking Native Mode VLAN", config.native)):
        value = fields.get(k, "")
        if not re.fullmatch(rf"{v}(?: \([^)]+\))?", value) or "(inactive)" in value.lower():
            raise PowerError("switchport VLAN mismatch")
    allowed = fields.get("Trunking VLANs Enabled", "")
    if (None if allowed == "ALL" else _allowed(allowed)) != config.allowed:
        raise PowerError("allowed VLANs disagree with running configuration")


async def _active(session, profiles, editing=False):
    async def show(cmd):
        return await _run(session, "do " + cmd, "config-if") if editing else await _run(session, cmd)

    if any(p.tagged for p in profiles):
        if (await show("show vlan dot1q tag native")).strip().lower() != "dot1q native vlan tagging is disabled":
            raise PowerError("expected untagged native VLANs")
    wanted = {v for p in profiles for v in (p.native, *p.tagged)}
    found = set()
    for line in (await show("show vlan brief")).splitlines():
        cells = line.split()
        if cells and re.fullmatch(_VID, cells[0]) and (v := int(cells[0])) in wanted:
            if v in found or len(cells) < 3 or cells[2] != "active" or (len(cells) > 3 and not re.fullmatch(
                    r"[A-Za-z]+[0-9]+(?:/[0-9]+)*,?", cells[3])):
                raise PowerError("inactive or ambiguous VLAN")
            found.add(v)
    if found != wanted:
        raise PowerError("missing active VLAN")


async def _inspect(session, name, short, desired=None, confirming=False):
    for delay in ((0, 0.5, 1) if confirming else (0,)):
        if delay:
            await asyncio.sleep(delay)
        status = await _run(session, "show interfaces " + name)
        switchport = await _run(session, f"show interfaces {name} switchport")
        config = _configured(await _run(session, "show running-config interface " + name), name)
        profile = config.profile()
        try:
            _operational(name, short, config, status, switchport)
        except PowerError:
            if confirming and delay != 1:   # operational state may lag, only repeat shows
                continue
            raise
        await _active(session, [profile, desired] if desired else [profile])
        return config


def _steps(old, target):
    """Set the inactive mode's VLANs first. Never reset the filter on a live trunk.
    When changing trunk native VLAN, keep only tags common to both until it is set."""
    if not target.enabled:
        yield "enabled", False, "shutdown"
    if not target.trunk:
        yield "access", target.access, f"{_ACCESS} {target.access}" if target.access != 1 else "no " + _ACCESS
        yield "trunk", False, "switchport mode access"
    elif old.trunk and old.native != target.native:
        keep = (old.allowed & target.allowed) - {old.native, target.native}
        yield "allowed", keep, _ALLOWED + " " + (",".join(cisco_session.vlan_ranges(keep)) or "none")
    yield "native", target.native, f"{_NATIVE} {target.native}" if target.native != 1 else "no " + _NATIVE
    if target.trunk:
        yield "allowed", target.allowed, _ALLOWED + " " + ",".join(cisco_session.vlan_ranges(target.allowed))
        yield "trunk", True, "switchport mode trunk"
        yield "access", 1, "no " + _ACCESS
    else:
        yield "allowed", None, "no " + _ALLOWED
    if target.enabled:
        yield "enabled", True, "no shutdown"


async def _move(session, name, current, target):
    """Return the known intermediate config on explicit refusal. A lost answer,
    prompt change, unreadable or unexpected config must stop the transaction."""
    for key, value, cmd in _steps(current, target):
        after = current._replace(**{key: value})
        if after == current:
            continue
        result = await session.run(cmd)
        if result.mode != "config-if":
            raise PowerError("lost interface prompt during port change")
        seen = _configured(await _run(session, "do show running-config interface " + name, "config-if"), name)
        if seen not in (current, after):
            raise PowerError("unexpected concurrent interface change, review required")
        if result.output.strip() or seen != after:
            return seen
        current = after
    return None


class PortCLI(PowerCLI):
    def set_mode(self, *args, **kwargs):
        # Reuse SSH pinning, never give the port writer the PoE operation.
        raise PowerError("power changes are unavailable on the port transport")

    async def _port_session(self, name, match, expected, desired, guard):
        kind, member, slot, port = match.groups()
        short = ("Te" if kind.startswith("Ten") else "Gi") + f"{member}/{slot}/{port}"
        await self._pin()
        async with self.pins.ssh(self.host, self.port, username=self.user, password=self.password, config=None,
                                 agent_path=None, client_keys=None, preferred_auth="password") as conn:
            session = cisco_session.Session(await conn.create_process(term_type="vt100", term_size=(200, 50)), timeout=8)
            await session.start()
            await _run(session, "terminal length 0")
            _platform(await _run(session, "show version"), member, port)
            old = await _inspect(session, name, short, desired)
            if desired is None:
                return old.profile()
            if old.profile() != expected:
                raise PowerError("port profile changed before write")
            if desired == expected:
                return
            target = old.target(desired)
            await _run(session, "configure terminal", "config")
            await _run(session, "interface " + name, "config-if")
            check = "do show running-config interface " + name
            await _active(session, [expected, desired], editing=True)
            if _configured(await _run(session, check, "config-if"), name) != old:
                raise PowerError("interface changed before write")
            if guard is not None:
                guard()
            refused = await _move(session, name, old, target)
            if refused is not None and refused != old:
                await _active(session, [expected], editing=True)
                if (_configured(await _run(session, check, "config-if"), name) != refused
                        or await _move(session, name, refused, old) is not None):
                    raise PowerError("port rollback incomplete, review required")
            await _run(session, "end")
            if await _inspect(session, name, short, confirming=True) != (old if refused is not None else target):
                raise PowerError("port readback mismatch, review required")
            if refused is not None:
                raise PowerError("port change refused, original profile verified")

    def _request(self, name, expected=None, desired=None, guard=None):
        m = _PORT.fullmatch(name) if type(name) is str else None
        if not m or (m[3] == "0" and m[1] != "GigabitEthernet") or (m[3] == "1" and int(m[4]) > 4):
            raise PowerError("expected a canonical 3850 physical interface")
        try:
            return asyncio.run(asyncio.wait_for(self._port_session(name, m, expected, desired, guard), 45))
        except (cisco_session.SessionError, asyncssh.Error, OSError, ValueError) as exc:
            raise PowerError(f"SSH port operation unconfirmed ({type(exc).__name__})") from None

    def inspect(self, name: str) -> Profile:
        return self._request(name)

    def change(self, name: str, expected: Profile, desired: Profile, *, guard=None) -> None:
        for profile in (expected, desired):
            if type(profile) is not Profile:
                raise PowerError("expected a typed port profile")
            profile.validate()
        self._request(name, expected, desired, guard)

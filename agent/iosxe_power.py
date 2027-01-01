"""Narrow IOS XE 16.12 PoE control for explicitly selected Catalyst 3850 edge ports.

The caller owns the port allowlist, serialization and recovery. Each change checks the
live port and its current mode in one SSH session. No enable dialog, config save, link
reset or automatic write retry. Losing the session during a write leaves the outcome unknown.
"""

import asyncio
import re

import asyncssh

import cisco_session


class PowerError(RuntimeError):
    """Do not include CLI output or credentials in a diagnostic."""


_PORT = re.compile(r"GigabitEthernet([1-9])/0/([1-9]|[1-3][0-9]|4[0-8])")
_COMMAND = {"auto": "power inline auto", "off": "power inline never"}
# An unrecognized line could be a bundle, an uplink or a policy that "auto" would
# silently reset. Admit only the plain access port configurations we understand.
_ACCESS = re.compile(r"description .+|switchport (?:access vlan [0-9]{1,4}|mode access|nonegotiate)"
                     r"|spanning-tree (?:portfast(?: edge)?|bpduguard enable)")


def _platform(version, member, port):
    # Read the selected stack member's row, not the active switch's model number.
    rows = [line.lstrip(" *").split() for line in version.splitlines()]
    rows = [row for row in rows if row[:1] == [member] and len(row) >= 3 and row[1].isdecimal()]
    if "Cisco IOS XE Software, Version 16.12." not in version or len(rows) != 1:
        raise PowerError("expected one Catalyst stack member on IOS XE 16.12")
    row = rows[0]
    model = re.fullmatch(r"WS-C3850-(24|48)[PF](?:-[ELS])?", row[2])
    if not model or int(port) > int(model[1]) or len(row) < 4 or not row[3].startswith("16.12."):
        raise PowerError("unsupported member model, software or port number")


def _configured(text, name):
    lines = [line.strip() for line in text.splitlines() if line.strip() not in ("", "!")]
    if [line for line in lines if line.startswith("interface ")] != ["interface " + name] or lines[-1] != "end":
        raise PowerError("incomplete or unexpected interface configuration")
    mode = None
    for line in lines[lines.index("interface " + name) + 1:-1]:
        if _ACCESS.fullmatch(line):
            continue
        if mode is not None or line not in _COMMAND.values():
            raise PowerError("unexpected port policy or inline power profile")
        mode = "off" if line == _COMMAND["off"] else "auto"
    return mode or "auto"   # IOS omits the default


def _access(text, short):
    def field(label):
        matches = [line.split(":", 1)[1].strip() for line in text.splitlines() if line.startswith(label + ":")]
        return matches[0] if len(matches) == 1 else None

    if (field("Name") != short or field("Switchport") != "Enabled"
            or field("Administrative Mode") not in ("static access", "dynamic auto")
            or field("Operational Mode") not in ("static access", "down")):
        raise PowerError("not a plain access port")


def _inline(text, short, require_delivery=False):
    # 'off' in the Oper column is also normal for an enabled but empty socket.
    # Require a consistent Admin column and refuse faults, denial and Cisco PDs.
    rows = [row for row in map(str.split, text.splitlines()) if row[:1] == [short]]
    if len(rows) != 1 or len(rows[0]) < 7:
        raise PowerError("missing or ambiguous inline power row")
    _, admin, oper, watts, *device, pd_class, maximum = rows[0]
    if (admin not in ("auto", "off") or maximum not in ("30", "30.0")
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", watts)):
        raise PowerError("unsupported inline power profile")
    if oper == "off" and float(watts) == 0 and device == ["n/a"] and pd_class == "n/a":
        if require_delivery:
            raise PowerError("no power delivery at cycle preflight")
        return admin
    if (oper == "on" and admin == "auto" and 0 < float(watts) <= 30
            and " ".join(device).lower() == "ieee pd" and pd_class in ("0", "1", "2", "3", "4")):
        return admin
    raise PowerError("inconsistent or unsupported inline power state")


async def _run(session, command, mode=None):
    result = await session.run(command)
    if result.errors() or result.mode != mode:
        raise PowerError("IOS refused the command or changed prompt unexpectedly")
    return result.output


async def _inspect(session, name, confirming=False, require_delivery=False):
    short = "Gi" + name.removeprefix("GigabitEthernet")
    status = await _run(session, "show interfaces " + name)
    if status.partition("\n")[0].strip() not in (name + " is up, line protocol is up (connected)",
                                               name + " is down, line protocol is down (notconnect)"):
        raise PowerError("unexpected or disabled interface")
    _access(await _run(session, f"show interfaces {name} switchport"), short)
    mode = _configured(await _run(session, "show running-config interface " + name), name)
    # Operational data can lag the running config. Only a clean but stale reading
    # after a change warrants another show; never repeat the power command.
    for delay in ((0, 0.5, 1) if confirming else (0,)):
        if delay:
            await asyncio.sleep(delay)
        if _inline(await _run(session, "show power inline " + name), short, require_delivery) == mode:
            return mode
    raise PowerError("inline power state disagrees with the running configuration")


class PowerCLI:
    def __init__(self, host, user, password, pins, fingerprint, *, port=22):
        if (not all(isinstance(v, str) and v for v in (host, user, password, fingerprint))
                or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint)):
            raise PowerError("missing SSH settings or invalid host key fingerprint")
        self.host, self.user, self.password = host, user, password
        self.pins, self.fingerprint, self.port = pins, fingerprint, port

    async def _pin(self):
        # On first use, fetch *only* the public key. Seed Pins only if the independent
        # fingerprint matches, so the authenticated connection always uses known_hosts.
        ident = f"ssh {self.host}:{self.port}"
        if self.pins.repin:
            raise PowerError("automatic repinning is not allowed for IOS XE control")
        saved = self.pins.expected(ident)
        if saved:
            key = asyncssh.import_public_key(saved)
        else:
            key = await asyncssh.get_server_host_key(self.host, self.port, config=None)
        if not key or key.get_fingerprint("sha256") != self.fingerprint:
            self.pins.mismatch(ident, "IOS XE: refusing an unexpected SSH host key")
            raise PowerError("SSH host key fingerprint mismatch")
        self.pins.check(ident, key.export_public_key("openssh").decode().strip(), self.fingerprint)

    async def _session(self, name, match, expected, desired, before_write, guard):
        await self._pin()
        async with self.pins.ssh(self.host, self.port, username=self.user, password=self.password, config=None,
                                 agent_path=None, client_keys=None, preferred_auth="password") as conn:
            session = cisco_session.Session(await conn.create_process(term_type="vt100", term_size=(200, 50)), timeout=8)
            await session.start()
            await _run(session, "terminal length 0")
            _platform(await _run(session, "show version"), *match.groups())
            # For a cycle, verify delivery independently of the preceding SNMP sample.
            mode = await _inspect(session, name, require_delivery=before_write is not None)
            if desired is None:
                return mode
            if mode != expected:
                raise PowerError("inline power state changed before write")
            await _run(session, "configure terminal", "config")
            await _run(session, "interface " + name, "config-if")
            # Arm recovery only after the preflight and prompts agree. If persisting
            # the journal fails, close the session without touching power.
            if guard is not None:
                guard()
            if before_write is not None:
                before_write()
            await _run(session, _COMMAND[desired], "config-if")
            await _run(session, "end")
            if await _inspect(session, name, confirming=True) != desired:
                raise PowerError("inline power readback did not confirm the change")

    def _call(self, name, expected=None, desired=None, before_write=None, guard=None):
        match = _PORT.fullmatch(name) if isinstance(name, str) else None
        if not match:
            raise PowerError("expected a canonical built-in GigabitEthernet port")
        try:
            operation = self._session(name, match, expected, desired, before_write, guard)
            return asyncio.run(asyncio.wait_for(operation, 35))
        except (cisco_session.SessionError, asyncssh.Error, OSError, ValueError) as exc:
            raise PowerError(f"SSH power operation failed ({type(exc).__name__})") from None

    def read(self, ifname: str) -> str:
        return self._call(ifname)

    def set_mode(self, ifname: str, expected: str, desired: str, before_write=None, *, guard=None) -> None:
        if (expected, desired) not in (("auto", "off"), ("off", "auto")):
            raise PowerError("expected a transition between auto and off")
        self._call(ifname, expected, desired, before_write, guard)

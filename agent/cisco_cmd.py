"""One-off controller commands on a Catalyst, and the device console (docs/cisco.md, "One-off commands").

  set-locate / unset-locate  hw-module beacon on|off switch N (a config-mode command that is not saved), for each
                             stack member in CISCO_PORTS; a member whose "show beacon all" reads NOT SUPPORTED
                             (the older 3850-24T) is only logged.
  power-cycle on a port      the tested Catalysts have no PoE. With CISCO_POWERCYCLE_BOUNCE=1 the link is bounced
                             instead: shutdown, CISCO_POWERCYCLE_PAUSE seconds (default 5), no shutdown. Never on
                             the uplink or a port that is already shut down.
  port-recovery on a port    the UI's Re-enable for a port held by BPDU guard or loop protection: shutdown and
                             no shutdown, only if IOS shows the port err-disabled right then (a working port is
                             never bounced). Run whatever CISCO_APPLY says, like locate: it is an operator's action.
  clear-counters on a port,  clear counters <port> / clear counters, answering IOS's [confirm]. The controller's
  clear-all-counters         Reset Stats (cmd/devmgr clear-switch-port-counters / clear-switch-counters).
  reboot                     reload, only with CISCO_ALLOW_RELOAD=1 (default: logged). The running config is not
                             saved first, and the agent pushes the controller's config again once the switch is back.
  an SSH shell on the agent  the Catalyst's own CLI over SSH, after a banner that says so (sshd.py allows it only
                             to the site's device credentials). IOS ignores window-size changes, so the size the
                             session starts with stays.
"""

import asyncio
import logging
import os
import re
import time

import asyncssh

import cisco_portstate
from cisco_dot1x import mask
from cisco_num import ascii_int
from backend import dispatch

log = logging.getLogger("dragoman.cisco")

PROMPT = re.compile(r"[\r\n][\w.\-]+(\([\w\-]+\))?[#>] ?$")
SAVE = re.compile(r"Save\? \[yes/no\]: ?$")
CONFIRM = re.compile(r"\[confirm\] ?$")
BOOT_PATH = "Cisco-IOS-XE-device-hardware-oper:device-hardware-data/device-hardware/device-system-data/boot-time"

BANNER = """\r
*** dragoman ***\r
This UniFi device is a Cisco Catalyst ({host}) run by an agent. What follows is the Catalyst's own CLI,\r
logged in with the agent's account (full privileges).\r
 - The controller does not see changes made here; the agent overwrites a port's settings when they next\r
   change in the controller.\r
 - Nothing is saved unless you run "write memory". "exit" ends the session.\r
\r
"""


def ios_errors(text):
    return [l.strip() for l in text.splitlines() if l.lstrip().startswith("%")]


def members(ports):
    """Stack member numbers that hold mapped ports: TenGigabitEthernet2/0/1 -> 2."""
    return sorted({int(m.group(1)) for p in ports if (m := re.search(r"(\d+)/\d+/\d+$", p))})


def parse_beacon(text):
    """'show beacon all' -> {member: status}: '*2        OFF' -> {2: 'OFF'}; 'NOT SUPPORTED' where there is no LED."""
    return {int(m.group(1)): m.group(2).strip().upper()
            for m in re.finditer(r"(?m)^\s*\*?(\d+)\s+([A-Za-z][A-Za-z ]*?)\s*$", text)}


class IOS:
    """One CLI session to the Catalyst over SSH."""

    def __init__(self, host, user, password, pins, port=22):
        self.host, self.user, self.password, self.port, self.pins = host, user, password, port, pins
        self.buf = ""

    async def __aenter__(self):
        self.conn = await self.pins.ssh(self.host, self.port, username=self.user, password=self.password,
                                        client_keys=None)
        self.proc = await self.conn.create_process(term_type="vt100", term_size=(200, 50))
        await self.expect(PROMPT)
        await self.run("terminal length 0")
        return self

    async def __aexit__(self, *exc):
        self.conn.close()
        try:
            await self.conn.wait_closed()
        except (OSError, asyncssh.Error):
            pass

    def send(self, text):
        self.proc.stdin.write(text)

    async def expect(self, *patterns, timeout=20):
        """Read until the output so far ends in one of the patterns: (index, output). The output is consumed."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            for i, p in enumerate(patterns):
                if p.search(self.buf):
                    out, self.buf = self.buf, ""
                    return i, out
            left = end - loop.time()
            if left <= 0:
                raise TimeoutError(f"no answer from {self.host} (last output {mask(self.buf[-80:])!r})")
            chunk = await asyncio.wait_for(self.proc.stdout.read(4096), left)
            if not chunk:
                raise ConnectionError(f"{self.host} closed the session")
            self.buf += chunk

    async def run(self, line, timeout=20):
        self.send(line + "\n")
        return (await self.expect(PROMPT, timeout=timeout))[1]

    async def config(self, lines):
        out = await self.run("configure terminal")
        for line in lines:
            out += await self.run(line)
        return out + await self.run("end")


class Commands:
    """Hooked into CiscoBackend: command(), reboot(), tick() and console(). command() runs backend.dispatch(),
    which calls the hooks below (locate, power_cycle, port_recovery, clear_counters) and logs the rest."""

    def __init__(self, backend):
        self.b = backend
        self.allow_reload = os.environ.get("CISCO_ALLOW_RELOAD", "0") == "1"
        self.bounce = os.environ.get("CISCO_POWERCYCLE_BOUNCE", "0") == "1"
        self.pause = float(os.environ.get("CISCO_POWERCYCLE_PAUSE", "5"))
        self.last_cfg = None      # the controller's last system_cfg, set by apply()
        self.reapply_at = None    # after our own reload: when to look for the switch again
        self.reloaded_at = None   # when the agent itself last reloaded the switch
        self.ssh_port = 22        # the tests point this at a fake IOS

    def ios(self):
        return IOS(self.b.host, self.b.user, self.b.password, self.b.pins, self.ssh_port)

    # --- controller messages ------------------------------------------------------------------------
    def command(self, reply):
        dispatch(self, reply)

    def locate(self, on):
        asyncio.run(self._locate(on))

    async def _locate(self, on):
        async with self.ios() as ios:
            status = parse_beacon(await ios.run("show beacon all"))
            lines = []
            for m in members(self.b.ports):
                if status.get(m) in ("ON", "OFF"):
                    lines.append(f"hw-module beacon {'on' if on else 'off'} switch {m}")
                else:
                    log.info("locate: switch %d has no beacon LED (show beacon all: %s)", m,
                             status.get(m, "not listed"))
            if not lines:
                return
            errors = ios_errors(await ios.config(lines))
        for e in errors:
            log.info("IOS: %s", e)
        if not errors:
            log.info("locate: %s beacon %s", self.b.host, "on" if on else "off")

    def power_cycle(self, port):
        n = self._port_no(port)
        if n is None:
            log.info("power-cycle: no port %r in the port map", port)
            return
        ifname = self.b.ports[n - 1]
        if not self.bounce:
            log.info("power-cycle port %s (%s): no PoE on this switch; CISCO_POWERCYCLE_BOUNCE=1 bounces the link "
                     "instead", port, ifname)
            return
        row = next((r for r in self.b._rows or [] if r["port_idx"] == n), None)
        if row is None:
            log.info("power-cycle port %s (%s): refused, the port table has not been read yet (uplink unknown)",
                     port, ifname)
            return
        if row["is_uplink"] or n == self.b.uplink:
            log.info("power-cycle port %s (%s): refused, it is the uplink", port, ifname)
            return
        if not row["enable"]:
            log.info("power-cycle port %s (%s): left alone, it is shut down", port, ifname)
            return
        asyncio.run(self._bounce(ifname))

    async def _bounce(self, ifname):
        async with self.ios() as ios:
            errors = ios_errors(await ios.config([f"interface {ifname}", "shutdown"]))
        if errors:
            log.info("power-cycle %s: IOS refused shutdown: %s", ifname, "; ".join(errors))
            return
        log.info("power-cycle %s: link down for %g s", ifname, self.pause)
        await asyncio.sleep(self.pause)
        # The port must not stay down: try "no shutdown" again on a new session if the first one fails.
        for attempt in (1, 2, 3):
            try:
                async with self.ios() as ios:
                    errors = ios_errors(await ios.config([f"interface {ifname}", "no shutdown"]))
                if not errors:
                    log.info("power-cycle %s: link up again", ifname)
                    return
                log.info("power-cycle %s: IOS: %s", ifname, "; ".join(errors))
            except (OSError, asyncssh.Error, TimeoutError) as exc:
                log.info("power-cycle %s: no shutdown failed (%s), attempt %d", ifname, exc, attempt)
            await asyncio.sleep(5)
        log.info("power-cycle %s: PORT LEFT SHUT DOWN; run 'no shutdown' on it by hand", ifname)

    def _port_no(self, port):
        """The UniFi port number as an int when it is one in the port map, else None."""
        return ascii_int(port, 1, len(self.b.ports))

    def _ifname(self, cmd, port):
        n = self._port_no(port)
        if n is None:
            log.info("%s: no port %r in the port map", cmd, port)
            return None
        return self.b.ports[n - 1]

    def port_recovery(self, port):
        ifname = self._ifname("port-recovery", port)
        if ifname:
            asyncio.run(self._recover(ifname))
            self.b._stp_t = 0   # read the port's state again at the next inform

    async def _recover(self, ifname):
        async with self.ios() as ios:
            held = cisco_portstate.parse_errdisabled(await ios.run(cisco_portstate.ERRDISABLED))
            if ifname not in held:
                log.info("port-recovery %s: IOS does not hold it err-disabled; nothing done", ifname)
                return
            errors = ios_errors(await ios.config([f"interface {ifname}", "shutdown", "no shutdown"]))
            still = cisco_portstate.parse_errdisabled(await ios.run(cisco_portstate.ERRDISABLED))
        if errors:
            log.info("port-recovery %s: IOS: %s", ifname, "; ".join(errors))
        elif ifname in still:
            log.info("port-recovery %s (%s): shutdown / no shutdown sent, IOS still holds it", ifname, held[ifname])
        else:
            log.info("port-recovery %s: re-enabled (was err-disabled by %s)", ifname, held[ifname])

    def clear_counters(self, port):
        """Zero one port's counters (port given) or every port's."""
        ifname = None
        if port is not None:
            ifname = self._ifname("clear-counters", port)
            if not ifname:
                return
        asyncio.run(self._clear(ifname))

    async def _clear(self, ifname):
        async with self.ios() as ios:
            ios.send(f"clear counters {ifname}\n" if ifname else "clear counters\n")
            i, out = await ios.expect(CONFIRM, PROMPT)
            if i == 0:
                ios.send("\r")
                _, out = await ios.expect(PROMPT)
        errors = ios_errors(out)
        if errors:
            log.info("clear counters %s: IOS: %s", ifname or "(all)", "; ".join(errors))
        else:
            log.info("clear counters: %s zeroed", ifname or "every interface's counters")

    def reboot(self, reply):
        """True when the switch is reloading."""
        if not self.allow_reload:
            log.info("restart (%s) requested: not reloading %s; CISCO_ALLOW_RELOAD=1 allows it",
                     reply.get("reboot_type"), self.b.host)
            return False
        try:
            reloading = asyncio.run(self._reload())
        except (OSError, asyncssh.Error, TimeoutError) as exc:
            log.info("restart: reload failed: %s", exc)
            return False
        if reloading:
            # The switch comes back on its startup config: once it answers, the controller's config is compared with
            # that and the difference pushed (the applied record is kept: it says which VLANs the agent made).
            self.reapply_at = time.time() + 120
            self.reloaded_at = time.time()
        return reloading

    async def _reload(self):
        async with self.ios() as ios:
            ios.send("reload\n")
            while True:
                i, out = await ios.expect(SAVE, CONFIRM, PROMPT, timeout=60)
                if i == 0:
                    ios.send("no\n")    # saving is the operator's decision, never the agent's
                elif i == 1:
                    # [confirm] takes one keystroke: Enter as a terminal sends it (CR). Then wait: a reload drops the
                    # session, a prompt means IOS did not take it. Returning at once (and closing the session) left
                    # a 3850-24T running while the agent reported a reload.
                    ios.send("\r")
                    try:
                        _, after = await ios.expect(PROMPT, timeout=15)
                    except (TimeoutError, ConnectionError, OSError, asyncssh.Error):
                        log.info("restart: %s is reloading (running config not saved)", self.b.host)
                        return True
                    log.info("restart: IOS did not reload after the confirmation: %s", after.strip()[-120:])
                    return False
                else:
                    log.info("restart: IOS did not reload: %s", "; ".join(ios_errors(out)) or out.strip()[-120:])
                    return False

    def tick(self):
        if self.reapply_at is None or time.time() < self.reapply_at:
            return
        try:
            self.b.rc.get(BOOT_PATH)
            if self.last_cfg:
                log.info("restart: %s answers again; pushing the controller's config", self.b.host)
                self.b.apply(self.last_cfg)
            self.reapply_at = None
        except Exception as exc:   # RESTCONF answers 502 for minutes after a boot
            log.info("restart: %s not back yet (%s)", self.b.host, exc)
            self.reapply_at = time.time() + 30

    # --- console ------------------------------------------------------------------------------------
    async def console(self, process):
        """Proxy an interactive SSH session to the Catalyst's CLI."""
        w, h = process.get_terminal_size()[:2]
        process.stdout.write(BANNER.format(host=self.b.host))
        try:
            async with self.b.pins.ssh(self.b.host, self.ssh_port, username=self.b.user, password=self.b.password,
                                       client_keys=None) as conn:
                remote = await conn.create_process(term_type=process.get_terminal_type() or "vt100",
                                                   term_size=(w or 80, h or 24))
                tasks = {asyncio.create_task(_down(remote, process)), asyncio.create_task(_up(process, remote))}
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in tasks:
                    t.cancel()
                remote.close()
            status = 0
        except (OSError, asyncssh.Error) as exc:
            log.info("console: cannot reach %s: %s", self.b.host, exc)
            process.stdout.write(f"Cannot reach the Catalyst's CLI: {exc}\r\n")
            status = 1
        try:
            process.exit(status)
        except (OSError, asyncssh.Error):
            pass


async def _down(remote, process):
    while data := await remote.stdout.read(4096):
        process.stdout.write(data)


async def _up(process, remote):
    while True:
        try:
            data = await process.stdin.read(1024)
        except asyncssh.TerminalSizeChanged as size:
            remote.change_terminal_size(size.width, size.height)
            continue
        except (OSError, asyncssh.Error):
            return
        if not data:
            return
        remote.stdin.write(data)

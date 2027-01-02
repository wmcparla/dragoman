"""One-off commands and the agent's SSH side: device credentials, locate, power-cycle, reload, upgrade, console.

The SSH tests run real asyncssh servers on 127.0.0.1: the agent's own server (sshd.py) and a small fake IOS
that answers like a Catalyst's CLI, so the commands the agent types and the dialogs it answers are exercised.
"""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import asyncssh
from passlib.hash import sha512_crypt

from backend import dispatch
import cisco_cmd
import devauth
import dragoman
import oneoff
import pin
import sshd

SITE_USER, SITE_PW = "siteadmin", "correct horse"


def site_cfg(extra=""):
    h = sha512_crypt.using(rounds=1000).hash(SITE_PW)
    return (f"users.status=enabled\nusers.1.name={SITE_USER}\nusers.1.password={h}\nusers.1.status=enabled\n"
            "users.2.name=nobody\nusers.2.password=x\nusers.2.shell=/bin/false\nusers.2.status=enabled\n"
            "sshd.status=enabled\nsshd.auth.passwd=enabled\n" + extra)


def ipv4_port(server):
    # The agent listens on every address; with port 0 each socket gets its own port.
    return next(s.getsockname()[1] for s in server.sockets if s.family == socket.AF_INET)


class Loop:
    """An event loop in a thread, for servers the synchronous agent code talks to."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro, timeout=30):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self, server):
        """Close a server this loop runs, on the loop's own thread: asyncio servers are not thread-safe, and a
        close from the test's thread raced the loop's own cleanup of a finished connection (an intermittent
        TypeError in asyncio's Server._wakeup)."""
        async def close():
            server.close()
            await server.wait_closed()
        self.run(close())

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


class FakeIOS:
    """Enough of a Catalyst CLI: prompts by mode, echo, show beacon, the reload dialog, a resize record."""

    def __init__(self, beacon="*2        OFF"):
        self.beacon, self.lines, self.reloaded, self.term, self.sizes = beacon, [], False, None, []
        self.refuse_reload = False
        self.errdisabled = {}   # short port name -> cause, cleared by no shutdown on the port
        self.cleared = []       # what "clear counters" was confirmed for

    async def start(self):
        self.server = await asyncssh.listen(
            "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
            process_factory=self.handle, encoding="utf-8", line_editor=False, server_factory=_AnyLogin)
        self.port = self.server.sockets[0].getsockname()[1]

    async def key(self, process):
        """One keystroke, as IOS reads the answer to [confirm]."""
        return await process.stdin.read(1)

    async def readline(self, process):
        buf = ""
        while True:
            try:
                ch = await process.stdin.read(1)
            except asyncssh.TerminalSizeChanged as size:
                self.sizes.append((size.width, size.height))
                continue
            if not ch:
                return None
            if ch in "\r\n":
                return buf.strip()
            buf += ch

    async def handle(self, process):
        self.term = (process.get_terminal_type(), process.get_terminal_size()[:2])
        mode, intf = "", None
        process.stdout.write("\r\nsw#")
        while (line := await self.readline(process)) is not None:
            if not line:
                process.stdout.write(f"\r\nsw{mode}#")
                continue
            self.lines.append(line)
            out = ""
            if line == "show beacon all":
                out = f"Switch#   Beacon Status\r\n-----------------------\r\n{self.beacon}\r\n"
            elif line == "show clock":
                out = "*12:00:00.000 UTC Sun Dec 20 2026"
            elif line == "configure terminal":
                out, mode = "Enter configuration commands, one per line.  End with CNTL/Z.", "(config)"
            elif line.startswith("interface "):
                mode, intf = "(config-if)", line.split()[1].replace("TenGigabitEthernet", "Te")
            elif line == "no shutdown" and intf:
                self.errdisabled.pop(intf, None)
            elif line == "show interfaces status err-disabled":
                out = "\r\nPort         Name         Status       Reason               Err-disabled Vlans\r\n\r\n" + \
                    "".join(f"{p:<13}             err-disabled {c}\r\n" for p, c in self.errdisabled.items())
            elif line.startswith("clear counters"):
                what = line[len("clear counters"):].strip()
                process.stdout.write(line + '\r\nClear "show interface" counters on ' +
                                     ("this interface" if what else "all interfaces") + " [confirm]")
                if await self.key(process) == "\r":
                    self.cleared.append(what or "all")
                process.stdout.write(f"\r\nsw{mode}#")
                continue
            elif line == "end":
                mode = ""
            elif line.startswith("hw-module beacon") and "NOT" in self.beacon:
                out = "% Invalid input detected at '^' marker."
            elif line == "exit" and not mode:
                process.exit(0)
                return
            elif line == "reload":
                process.stdout.write(line + "\r\nSystem configuration has been modified. Save? [yes/no]: ")
                self.lines.append(await self.readline(process))
                process.stdout.write("\r\nProceed with reload? [confirm]")
                key = await self.key(process)
                self.lines.append(key)
                if key in ("\r", "y") and not self.refuse_reload:   # IOS: Enter or y confirms, else cancels
                    self.reloaded = True
                    process.stdout.write("\r\n\r\nReload Reason: Reload Command.\r\n")
                    process.exit(0)
                    return
                process.stdout.write(f"{key.strip()}\r\nsw{mode}#")
                continue
            process.stdout.write(line + "\r\n" + (out + "\r\n" if out else "") + f"sw{mode}#")


class _AnyLogin(asyncssh.SSHServer):
    def begin_auth(self, username):
        return True

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        return True


class FakeBackend:
    def __init__(self, state_dir, ports=("TenGigabitEthernet2/0/1", "TenGigabitEthernet2/0/2")):
        self.host, self.user, self.password = "127.0.0.1", "admin", "pw"
        self.ports = list(ports)
        self.applied_file = os.path.join(state_dir, "cisco-applied.json")
        self._rows = [{"port_idx": 1, "is_uplink": False, "enable": True},
                      {"port_idx": 2, "is_uplink": True, "enable": True}]
        self.rc = mock.Mock()
        self.uplink = None
        self.reloads = 0
        self.pins = pin.Pins(state_dir, repin=False)

    def reloaded(self):
        self.reloads += 1


class DeviceAuthTest(unittest.TestCase):
    def test_site_users_skips_disabled_and_no_login_accounts(self):
        users = devauth.site_users(site_cfg("users.3.name=old\nusers.3.password=$6$aa$bb\nusers.3.status=disabled\n"))
        self.assertEqual(list(users), [SITE_USER])

    def test_config_without_users_section_keeps_factory_login(self):
        self.assertIsNone(devauth.site_users("sshd.status=enabled\n"))
        auth = devauth.DeviceAuth()
        auth.configure("sshd.status=enabled\n")
        self.assertEqual(auth.check("ubnt", "ubnt"), "factory")

    def test_adoption_swaps_factory_for_site_credentials_and_setdefault_swaps_back(self):
        auth = devauth.DeviceAuth()
        self.assertEqual(auth.check("ubnt", "ubnt"), "factory")
        self.assertIsNone(auth.check(SITE_USER, SITE_PW))
        auth.configure(site_cfg())
        self.assertIsNone(auth.check("ubnt", "ubnt"))
        self.assertEqual(auth.check(SITE_USER, SITE_PW), "site")
        self.assertIsNone(auth.check(SITE_USER, "wrong"))
        self.assertIsNone(auth.check("nobody", "x"))
        auth.reset()
        self.assertEqual(auth.check("ubnt", "ubnt"), "factory")

    def test_an_unknown_name_takes_the_same_work(self):
        auth = devauth.DeviceAuth()
        auth.configure(site_cfg())
        for user, pw in ((SITE_USER, "wrong"), ("other", "wrong"), ("other", SITE_PW), ("", SITE_PW), ("nobody", "x")):
            with self.subTest(user, pw=pw), mock.patch.object(devauth, "CRYPT", mock.Mock(wraps=devauth.CRYPT)) as crypt:
                self.assertIsNone(auth.check(user, pw))
                self.assertEqual(crypt.mock_calls, [mock.call.verify(pw, auth.account(SITE_USER))])
        auth.configure("users.status=disabled\nusers.1.name=x\n")      # no account at all
        self.assertIsNone(auth.check("x", "x"))

    def test_site_turning_off_password_login(self):
        auth = devauth.DeviceAuth()
        auth.configure(site_cfg().replace("sshd.auth.passwd=enabled", "sshd.auth.passwd=disabled"))
        self.assertIsNone(auth.check(SITE_USER, SITE_PW))
        self.assertIsNone(auth.check("ubnt", "ubnt"))


class UpgradeTest(unittest.TestCase):
    def test_ignored_when_turned_off(self):
        dev, state = oneoff.Device("8.0.8.17876"), {}
        with mock.patch.object(oneoff, "ACCEPT_UPGRADE", False):
            self.assertEqual(dev.upgrade({"version": "7.6.11.17272"}, state), 10)
        self.assertEqual(dev.version(state), "8.0.8.17876")

    def test_accepted_upgrade_goes_quiet_resets_uptime_and_reports_the_version(self):
        dev, state = oneoff.Device("8.0.8.17876"), {}
        with mock.patch.object(oneoff, "UPGRADE_SILENCE", 60):
            self.assertEqual(dev.upgrade({"version": "7.6.11.17272", "url": "https://x/fw.bin"}, state), 60)
        self.assertEqual(dev.version(state), "7.6.11.17272")
        now = time.time()
        self.assertEqual(dev.uptime(86400, now + 65), 5)
        self.assertEqual(oneoff.Device("8.1.0.1").version(state), "8.1.0.1")   # a new DEVICE_VERSION wins

    def test_locate_flag(self):
        dev = oneoff.Device("1.0.0")
        dev.note_cmd({"cmd": "set-locate"})
        self.assertTrue(dev.locating)
        dev.note_cmd({"cmd": "unset-locate"})
        self.assertFalse(dev.locating)


class AgentSSHTest(unittest.TestCase):
    """The agent's SSH server as the controller and an admin see it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.loop = Loop()
        self.auth = devauth.DeviceAuth()
        self.adopted = []
        self.shells = []

        async def shell(process):
            self.shells.append(process.get_terminal_type())
            process.stdout.write("console\r\n")
            process.exit(0)
        self.shell = shell

        self.server = self.loop.run(sshd.create(lambda url, key, login: self.adopted.append((url, key, login)), self.tmp.name,
                                                0, self.auth, lambda process: self.shell(process)))
        self.port = ipv4_port(self.server)

    def tearDown(self):
        self.loop.stop(self.server)
        self.loop.close()
        self.tmp.cleanup()

    def connect(self, user, pw):
        return asyncssh.connect("127.0.0.1", self.port, username=user, password=pw, known_hosts=None,
                                client_keys=None)

    def test_factory_adoption_then_site_credentials_only(self):
        async def adopt():
            async with self.connect("ubnt", "ubnt") as c:
                r = await c.run("/usr/bin/syswrapper.sh set-adopt http://ctl:8080/inform " + "a" * 32)
                return r.exit_status
        self.assertEqual(asyncio.run(adopt()), 0)
        self.assertEqual(self.adopted, [("http://ctl:8080/inform", "a" * 32, "factory")])
        self.auth.configure(site_cfg())
        with self.assertRaises(asyncssh.PermissionDenied):
            asyncio.run(adopt())

        async def as_site():
            async with self.connect(SITE_USER, SITE_PW) as c:
                return (await c.run("echo hi")).exit_status
        self.assertEqual(asyncio.run(as_site()), 0)

    def test_a_session_ends_with_the_sites_login(self):
        changes = {"forgotten": self.auth.reset,
                   "another password": lambda: self.auth.configure(site_cfg()),     # another hash
                   "no such user": lambda: self.auth.configure(site_cfg().replace(SITE_USER, "other")),
                   "passwords off": lambda: self.auth.configure(site_cfg("sshd.auth.passwd=disabled\n"))}
        cfg = site_cfg()

        async def go(change):
            async with self.connect(SITE_USER, SITE_PW) as c:
                self.assertEqual((await c.run("echo hi")).exit_status, 0)
                self.auth.configure(cfg)            # the controller sends the same login with every config
                await asyncio.sleep(0.3)
                self.assertEqual((await c.run("echo hi")).exit_status, 0)
                change()
                await asyncio.wait_for(c.wait_closed(), 5)
        for name, change in changes.items():
            with self.subTest(name):
                self.auth.configure(cfg)
                asyncio.run(go(change))

    def test_a_command_right_after_the_change_is_refused(self):
        self.auth.configure(site_cfg())
        self.auth.on_change = lambda: None     # the session is not closed yet

        async def go():
            async with self.connect(SITE_USER, SITE_PW) as c:
                self.auth.reset()
                return await c.run("syswrapper.sh set-adopt http://ctl:8080/inform " + "a" * 32)
        r = asyncio.run(go())
        self.assertEqual((r.exit_status, self.adopted), (1, []))
        self.assertIn("log in again", r.stderr)

    def test_the_session_that_adopts_stays_open(self):
        async def go():
            async with self.connect("ubnt", "ubnt") as c:
                adopt = "syswrapper.sh set-adopt http://ctl:8080/inform " + "a" * 32
                first = (await c.run(adopt)).exit_status
                self.auth.configure(site_cfg())
                await asyncio.sleep(0.3)
                return first, (await c.run(adopt)).exit_status
        self.assertEqual(asyncio.run(go()), (0, 0))
        self.assertEqual([login for *_, login in self.adopted], ["factory"] * 2)    # dragoman.py refuses the second

    def test_open_sessions_are_limited(self):
        async def go():
            conns = [await self.connect("ubnt", "ubnt") for _ in range(sshd.MAX_OPEN_SOURCE + 3)]
            await asyncio.sleep(0.3)
            closed = [c.is_closed() for c in conns]
            last = (await conns[-1].run("true")).exit_status
            for c in conns:
                c.close()
            return closed, last
        self.assertEqual(asyncio.run(go()), ([True] * 3 + [False] * sshd.MAX_OPEN_SOURCE, 0))

    def test_the_oldest_of_all_goes_at_the_total(self):
        gate, conns = sshd.Gate(), [mock.Mock() for _ in range(sshd.MAX_OPEN + 1)]
        for i, c in enumerate(conns):
            gate.logged_in(c, str(i))
        self.assertEqual([c.abort.called for c in conns], [True] + [False] * sshd.MAX_OPEN)

    @unittest.skipUnless(sys.platform == "linux", "needs more than one loopback address")
    def test_waiting_connections_do_not_keep_a_login_out(self):
        # Left to itself asyncssh refuses a new connection at random once ten wait: about every second one here.
        idle = [socket.socket() for _ in range(sshd.MAX_PENDING)]
        for i, s in enumerate(idle):
            s.bind((f"127.0.0.{2 + i % 8}", 0))
            s.connect(("127.0.0.1", self.port))

        async def go():
            await asyncio.sleep(0.3)
            done = 0
            for _ in range(12):
                async with self.connect("ubnt", "ubnt") as c:
                    done += (await c.run("true")).exit_status == 0
            return done
        try:
            self.assertEqual(asyncio.run(go()), 12)
        finally:
            for s in idle:
                s.close()

    def test_at_the_total_the_address_with_the_most_loses_one(self):
        # Clients that keep reconnecting from a few addresses must not push out a login from another one while it is checked.
        gate, login = sshd.Gate(), mock.Mock()
        first = [mock.Mock() for _ in range(sshd.MAX_PENDING)]
        for i, c in enumerate(first):
            gate.add(c, f"192.0.2.{1 + i % 4}")
        gate.add(login, "192.0.2.9")
        for i in range(3 * sshd.MAX_PENDING):
            gate.add(mock.Mock(), f"192.0.2.{1 + i % 4}")
        self.assertTrue(all(c.abort.called for c in first))
        self.assertFalse(login.abort.called)
        self.assertEqual(len(gate.pending), sshd.MAX_PENDING)

    def test_an_open_console_ends_with_the_login(self):
        ended = threading.Event()

        async def waiting(process):
            try:
                await process.stdin.read()
            finally:
                ended.set()

        async def go():
            async with self.connect(SITE_USER, SITE_PW) as c:
                await c.create_process(term_type="xterm")
                await asyncio.sleep(0.3)
                self.assertFalse(ended.is_set())
                self.auth.reset()
                await asyncio.wait_for(c.wait_closed(), 5)
        self.auth.configure(site_cfg())
        self.shell = waiting
        asyncio.run(go())
        self.assertTrue(ended.wait(5))

    def test_console_only_for_site_credentials(self):
        async def shell(user, pw):
            async with self.connect(user, pw) as c:
                p = await c.create_process(term_type="xterm")
                out = await p.stdout.read()
                await p.wait()
                return out, p.exit_status
        out, status = asyncio.run(shell("ubnt", "ubnt"))
        self.assertEqual(status, 1)
        self.assertIn("site's device credentials", out)
        self.assertEqual(self.shells, [])
        self.auth.configure(site_cfg())
        out, status = asyncio.run(shell(SITE_USER, SITE_PW))
        self.assertEqual((out, status), ("console\r\n", 0))
        self.assertEqual(self.shells, ["xterm"])


class CiscoSnmpReloadTest(unittest.TestCase):
    def test_wait_for_a_fresh_poll_before_reapplying(self):
        backend = mock.Mock(rc=None)
        cmd = cisco_cmd.Commands(backend)
        backend.tel.interfaces.side_effect = [TimeoutError(), {"Gi1/0/1": {}}]
        cmd.reapply_at = time.time() - 1
        cmd.tick()
        backend.reloaded.assert_not_called()
        self.assertGreater(cmd.reapply_at, time.time())
        cmd.reapply_at = time.time() - 1
        cmd.tick()
        backend.reloaded.assert_called_once_with()
        self.assertIsNone(cmd.reapply_at)


class CiscoCommandsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.loop = Loop()
        self.ios = FakeIOS()
        self.loop.run(self.ios.start())
        self.backend = FakeBackend(self.tmp.name)
        self.cmd = cisco_cmd.Commands(self.backend)
        self.cmd.ssh_port = self.ios.port
        self.cmd.pause = 0.1

    def tearDown(self):
        self.loop.stop(self.ios.server)
        self.loop.close()
        self.tmp.cleanup()

    def test_parse_beacon_and_members(self):
        text = "Switch#   Beacon Status\n------\n*2        OFF\n 3        NOT SUPPORTED\n"
        self.assertEqual(cisco_cmd.parse_beacon(text), {2: "OFF", 3: "NOT SUPPORTED"})
        self.assertEqual(cisco_cmd.members(["GigabitEthernet1/0/1", "TenGigabitEthernet1/1/3"]), [1])

    def test_locate_lights_the_beacon_of_each_member(self):
        dispatch(self.cmd, {"cmd": "set-locate"})
        self.assertIn("hw-module beacon on switch 2", self.ios.lines)
        dispatch(self.cmd, {"cmd": "unset-locate"})
        self.assertIn("hw-module beacon off switch 2", self.ios.lines)

    def test_locate_on_a_switch_without_beacon_sends_no_config(self):
        self.ios.beacon = "*2        NOT SUPPORTED"
        with self.assertLogs("dragoman.cisco", "INFO") as logs:
            dispatch(self.cmd, {"cmd": "set-locate"})
        self.assertEqual(self.ios.lines, ["terminal length 0", "show beacon all"])
        self.assertIn("no beacon LED", "\n".join(logs.output))

    def test_power_cycle_only_logs_without_bounce(self):
        dispatch(self.cmd, {"cmd": "power-cycle", "port": 1})
        self.assertEqual(self.ios.lines, [])

    def test_power_cycle_bounces_the_link(self):
        self.cmd.bounce = True
        dispatch(self.cmd, {"cmd": "power-cycle", "port": 1})
        sent = [l for l in self.ios.lines if l not in ("terminal length 0", "configure terminal", "end")]
        self.assertEqual(sent, ["interface TenGigabitEthernet2/0/1", "shutdown",
                                "interface TenGigabitEthernet2/0/1", "no shutdown"])

    def test_power_cycle_never_bounces_the_uplink_or_a_shut_port(self):
        self.cmd.bounce = True
        dispatch(self.cmd, {"cmd": "power-cycle", "port": 2})
        self.backend._rows[0]["enable"] = False
        dispatch(self.cmd, {"cmd": "power-cycle", "port": 1})
        dispatch(self.cmd, {"cmd": "power-cycle", "port": 9})
        self.backend._rows = None   # no port table read yet: the uplink is unknown, so nothing is bounced
        dispatch(self.cmd, {"cmd": "power-cycle", "port": 1})
        self.assertEqual(self.ios.lines, [])

    def test_port_recovery_bounces_only_an_err_disabled_port(self):
        self.backend._stp_t = 1e12
        self.ios.errdisabled = {"Te2/0/1": "bpduguard"}
        with self.assertLogs("dragoman.cisco", "INFO") as logs:
            dispatch(self.cmd, {"cmd": "port-recovery", "port": 1})
        sent = [l for l in self.ios.lines if l.startswith(("interface", "shutdown", "no shutdown"))]
        self.assertEqual(sent, ["interface TenGigabitEthernet2/0/1", "shutdown", "no shutdown"])
        self.assertEqual(self.ios.errdisabled, {})
        self.assertIn("re-enabled (was err-disabled by bpduguard)", "\n".join(logs.output))
        self.assertEqual(self.backend._stp_t, 0)   # the port's state is read again at the next inform

    def test_port_recovery_leaves_a_working_port_alone(self):
        dispatch(self.cmd, {"cmd": "port-recovery", "port": 2})
        dispatch(self.cmd, {"cmd": "port-recovery", "port": 9})
        self.assertFalse([l for l in self.ios.lines if "shutdown" in l])

    def test_clear_counters_one_port_and_all(self):
        dispatch(self.cmd, {"cmd": "clear-counters", "port": 2})
        dispatch(self.cmd, {"cmd": "clear-all-counters"})
        dispatch(self.cmd, {"cmd": "clear-counters", "port": 7})   # not mapped: nothing sent
        self.assertEqual(self.ios.cleared, ["TenGigabitEthernet2/0/2", "all"])

    def test_restart_is_only_logged_by_default(self):
        self.assertFalse(self.cmd.reboot({"reboot_type": "soft"}))
        self.assertEqual(self.ios.lines, [])

    def test_restart_that_ios_does_not_take_is_not_reported_as_a_reload(self):
        # Seen on a 3850-24T: the agent closed the session right after its answer to [confirm], the switch kept
        # running, and the agent reported a reload and pushed everything. Now a prompt after [confirm] means no.
        with open(self.backend.applied_file, "w") as fh:
            json.dump({"global": []}, fh)
        self.cmd.allow_reload = True
        self.ios.refuse_reload = True
        self.assertFalse(self.cmd.reboot({"reboot_type": "soft"}))
        self.assertTrue(os.path.exists(self.backend.applied_file))
        self.assertIsNone(self.cmd.reapply_at)

    def test_restart_reloads_without_saving_and_reapplies_later(self):
        with open(self.backend.applied_file, "w") as fh:
            json.dump({"global": []}, fh)
        self.cmd.allow_reload = True
        self.assertTrue(self.cmd.reboot({"reboot_type": "soft"}))
        self.assertTrue(self.ios.reloaded)
        self.assertEqual(self.ios.lines[-3:], ["reload", "no", "\r"])
        self.assertTrue(os.path.exists(self.backend.applied_file))   # kept: the push compares with the switch
        self.cmd.tick()
        self.assertEqual(self.backend.reloads, 0)           # not before the switch had time to boot
        self.cmd.reapply_at = time.time() - 1
        self.backend.rc.get.side_effect = OSError("502")
        self.cmd.tick()
        self.assertEqual(self.backend.reloads, 0)           # RESTCONF not answering yet: try again later
        self.backend.rc.get.side_effect = None
        self.cmd.reapply_at = time.time() - 1
        self.cmd.tick()
        self.assertEqual(self.backend.reloads, 1)
        self.assertIsNone(self.cmd.reapply_at)

    def test_console_proxies_to_the_ios_cli(self):
        auth = devauth.DeviceAuth()
        auth.configure(site_cfg())
        server = self.loop.run(sshd.create(lambda *a: None, self.tmp.name, 0, auth, self.cmd.console))
        port = ipv4_port(server)

        async def session():
            async with asyncssh.connect("127.0.0.1", port, username=SITE_USER, password=SITE_PW,
                                        known_hosts=None, client_keys=None) as c:
                p = await c.create_process(term_type="xterm-256color", term_size=(132, 40))
                out = ""
                while not out.endswith("sw#"):
                    out += await asyncio.wait_for(p.stdout.read(4096), 10)
                p.change_terminal_size(100, 30)
                p.stdin.write("show clock\r")
                while "Dec 20 2026" not in out or not out.endswith("sw#"):
                    out += await asyncio.wait_for(p.stdout.read(4096), 10)
                p.stdin.write("exit\r")
                out += await asyncio.wait_for(p.stdout.read(), 10)
                await p.wait()
                return out, p.exit_status
        try:
            out, status = asyncio.run(session())
        finally:
            self.loop.stop(server)
        self.assertIn("dragoman", out)
        self.assertIn("Cisco Catalyst (127.0.0.1)", out)
        self.assertIn("*12:00:00.000 UTC", out)
        self.assertEqual(out.count("show clock"), 1)       # IOS echoes; the agent must not echo as well
        self.assertEqual(status, 0)
        self.assertEqual(self.ios.term, ("xterm-256color", (132, 40)))
        self.assertEqual(self.ios.sizes, [(100, 30)])
        self.assertEqual(self.ios.lines, ["show clock", "exit"])


class AgentLoopTest(unittest.TestCase):
    """dragoman.handle() wiring: credentials follow setparam/setdefault, locate and upgrade reach the inform."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patches = [mock.patch.object(dragoman, "STATE_DIR", self.tmp.name),
                   mock.patch.object(dragoman, "STATE_FILE", os.path.join(self.tmp.name, "state.json")),
                   mock.patch.object(dragoman, "AUTH", devauth.DeviceAuth()),
                   mock.patch.object(dragoman, "DEVICE", oneoff.Device("8.0.8.17876"))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.state = {"authkey": "0" * 32, "cfgversion": "?", "adopted": True, "inform_url": "http://ctl/inform"}
        self.ports = dragoman.Ports()

    def tearDown(self):
        self.tmp.cleanup()

    def inform(self):
        return dragoman.payload(self.state, self.ports, "192.0.2.10")

    def test_credentials_follow_setparam_and_setdefault(self):
        dragoman.handle({"_type": "setparam", "system_cfg": site_cfg()}, self.state, self.ports)
        self.assertEqual(dragoman.AUTH.check(SITE_USER, SITE_PW), "site")
        self.assertIsNone(dragoman.AUTH.check("ubnt", "ubnt"))
        dragoman.handle({"_type": "setdefault"}, self.state, self.ports)
        self.assertEqual(dragoman.AUTH.check("ubnt", "ubnt"), "factory")

    def test_locate_survives_a_refused_restart(self):
        backend = mock.Mock(wraps=self.ports, table_stale=False, **{"reboot.return_value": False})
        dragoman.handle({"_type": "cmd", "cmd": "set-locate"}, self.state, backend)
        self.assertTrue(dragoman.payload(self.state, backend, "192.0.2.10")["locating"])
        dragoman.handle({"_type": "reboot", "reboot_type": "soft"}, self.state, backend)
        self.assertTrue(dragoman.payload(self.state, backend, "192.0.2.10")["locating"])

    def test_upgrade(self):
        upgrade = {"_type": "upgrade", "version": "7.6.11.17272"}
        with mock.patch.object(oneoff, "ACCEPT_UPGRADE", False):
            self.assertEqual(dragoman.handle(upgrade, self.state, self.ports), 10)
        self.assertEqual(self.inform()["version"], "8.0.8.17876")
        with mock.patch.object(oneoff, "UPGRADE_SILENCE", 0):
            self.assertEqual(dragoman.handle(upgrade, self.state, self.ports), 0)
        msg = self.inform()
        self.assertEqual(msg["version"], "7.6.11.17272")
        self.assertLess(msg["uptime"], 5)
        self.assertEqual(dragoman.load_state()["firmware"]["version"], "7.6.11.17272")


if __name__ == "__main__":
    unittest.main()

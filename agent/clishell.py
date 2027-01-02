"""A switch read over its SSH command line: the session, and a polled backend on it, for FastIron, EdgeSwitch,
SG350 and Dell (docs/backends.md). It sends nothing but the commands a backend's Cli allows.
"""

import asyncio
import contextlib
import errno
import logging
import re
import time

import asyncssh

from pin import CLOSE_TIMEOUT
from polled import STALE_MAX, PolledBackend

log = logging.getLogger("dragoman.clishell")

SSH_TIMEOUT, TIMEOUT = 30, 60       # seconds; an ICX6450 takes several for the key exchange alone
# TIMEOUT is for each piece of an answer, so a long table from a slow switch is no failure. ANSWER_MAX is for a whole read, and for
# all that one command of a change says: a character now and then would otherwise hold the agent for ever. After that long without
# a good read the agent stops informing anyway.
ANSWER_MAX = STALE_MAX
MAX_OUTPUT = 8 * 1024 * 1024        # characters of one command
ENDLESS = "the switch did not come to the end of its answers in time"
# What old firmware offers and nothing newer (FastIron 08.0.30, say). Behind the current ones, so a newer release never
# uses them.
LEGACY = {"kex_algs": "+diffie-hellman-group14-sha1,diffie-hellman-group1-sha1",
          "encryption_algs": "+aes256-cbc,aes192-cbc,aes128-cbc,3des-cbc",
          "server_host_key_algs": "+ssh-rsa,ssh-dss"}
LINE_START = r"(?<![^\r\n])"       # for a pager's pattern: the same words in the middle of a line are a name, or an echo
CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x07\x0b\x0c\x0e-\x1f]")

# Output is only looked at as a whole when its end may be a prompt or a question: a long table comes in thousands of pieces.
MAY_END = re.compile(r"[>#:)?][ \t]*$")


class CliError(ValueError):
    """The switch refused a command or answered something that is not its output."""


# --- the session ----------------------------------------------------------------------------------------------------

def clean(text, pager):
    """Output as a terminal would show it: pager lines wiped, no control characters or padding at line ends."""
    out = []
    for line in CONTROL.sub("", pager.sub("\r", text)).replace("\r\n", "\n").split("\n"):
        if "\b" in line:
            kept = []
            for ch in line:
                if ch != "\b":
                    kept.append(ch)
                elif kept:
                    kept.pop()
            line = "".join(kept)
        out.append(line.rpartition("\r")[2].rstrip() if line.strip("\r ") else "")
    return "\n".join(out)


class Cli:
    """One login on an asyncssh process (anything with stdin.write and an async stdout.read). A subclass says how its
    switch talks; `prompt` has the host as its first group and ">" or "#" as its second."""
    allowed = prompt = pager = refused = None   # patterns; `allowed` must match a whole command, or it is not sent
    enters = None                               # commands that open a mode: after one the prompt has to be another one
    may_end = MAY_END                           # what the last line ends in when it may be a prompt or a question
    no_pager = ""                               # the command that turns paging off for this session
    login = None                                # (user, password), for a switch that asks for them inside the session
    enable_setting = docs = ""                  # for the message about an `enable` that asks for a password

    def __init__(self, proc, enable_password="", timeout=TIMEOUT):
        self.proc, self.enable_password, self.timeout = proc, enable_password, timeout
        self.buf, self.host, self.at = "", None, None       # `at`: the last prompt
        self.end = time.monotonic() + ANSWER_MAX            # of the greeting, then of what follows each command

    async def _until(self, found):
        """Read until found(clean text) is true; its value and the text."""
        paged = before = at = 0          # pager lines answered, those in the lines before `at`, and where the last line starts
        while True:
            if self.may_end.search(clean(self.buf[at:], self.pager)) and (hit := found(text := clean(self.buf, self.pager))):
                self.buf = ""
                return hit, text
            pages = before + len(self.pager.findall(self.buf, at))
            if pages > paged:            # no_pager was not taken
                paged = pages
                self.proc.stdin.write(" ")
            if (end := self.buf.rfind("\n") + 1) > at:
                before, at = before + len(self.pager.findall(self.buf, at, end)), end
            if (left := self.end - time.monotonic()) <= 0:
                raise ConnectionError(ENDLESS)
            try:
                chunk = await asyncio.wait_for(self.proc.stdout.read(65536), min(self.timeout, left))
            except asyncio.TimeoutError:
                raise ConnectionError("the switch stopped answering" if self.timeout < left else ENDLESS) from None
            if not chunk:
                raise ConnectionError("the switch closed the session")
            self.buf += chunk
            if len(self.buf) > MAX_OUTPUT:
                raise CliError("endless output")

    def _prompt(self, text):
        m = self.prompt.search(text)
        return m if m and (self.host is None or m[1].strip() == self.host) else None

    async def start(self):
        try:
            m, _ = await self._until(self._prompt)
        except ConnectionError as exc:
            # The last line is what this switch has for a prompt, or what it asks: without it nobody can tell what is wrong.
            last = clean(self.buf, self.pager).strip().rpartition("\n")[2].strip()
            raise ConnectionError(f"{exc} before its prompt; its last line was {last[-60:]!r}") from None
        self.host, self.at = m[1].strip(), m[0].strip()
        if m[2] == ">":                  # user level: the running config needs the privileged one
            await self._enable()
        try:
            await self.run(self.no_pager)
        except CliError:
            log.debug("%s refused; paging through the output", self.no_pager)

    def _enable_reply(self, text, sent):
        return self._prompt(text) or re.search(r"(user ?name|password):[ \t]*$", text, re.I)

    async def _enable(self):
        self._send("enable")
        sent = False
        while True:
            hit, _ = await self._until(lambda t: self._enable_reply(t, sent))
            if hit.re is self.prompt:
                if hit[2] == "#":
                    return
                raise CliError(f"enable refused ({self.enable_setting})")
            if hit[1].lower() != "password" or not self.enable_password:
                raise CliError("the login is not privileged, and `enable` asks for a "
                               f"{hit[1].lower()} ({self.enable_setting}, {self.docs})")
            if sent:                     # asked again: wrong, and a repeat could lock the login
                raise CliError(f"enable refused ({self.enable_setting})")
            sent = True
            self.proc.stdin.write(self.enable_password + "\n")

    def _send(self, command):
        if not self.allowed.fullmatch(command):
            raise CliError(f"not sent, not a command of this backend: {command[:60]!r}")
        self.end = time.monotonic() + ANSWER_MAX
        self.proc.stdin.write(command + "\n")

    async def run(self, command):
        """The command's output, without its echo and the prompt after it. Raises CliError when it is refused."""
        self._send(command)

        def done(text):
            at = text.find(command)
            return self._prompt(text[at + len(command):]) if at >= 0 else None
        m, text = await self._until(done)
        was, self.at = self.at, m[0].strip()
        out = text[text.find(command) + len(command):]
        out = out[:self.prompt.search(out).start()].strip("\n")
        if (no := self.refused.search(out[:400])):
            raise CliError(f"{command}: {out[no.start():].strip().splitlines()[0][:100]}")
        if self.enters and self.enters.fullmatch(command) and self.at == was:
            # What follows would be typed one level up, where it may mean the whole switch.
            raise CliError(f"{command}: the switch stayed where it was ({' '.join(out.split())[:100] or 'it said nothing'})")
        return out


# --- the backend ----------------------------------------------------------------------------------------------------

def expand(spec):
    """Ports of a list like "1/1/1-48,1/2/1-4" or "1-24", UniFi port 1 first. Raises ValueError."""
    out = []
    for part in spec.split(","):
        m = re.fullmatch(r"((?:\d{1,2}/){0,2})(\d{1,3})(?:-(\d{1,3}))?", part.strip())
        if not m or not int(m[2]) <= int(m[3] or m[2]):
            raise ValueError(f"{part.strip()!r} is not a port or a rising range such as 1/1/1-48")
        out += [f"{m[1]}{n}" for n in range(int(m[2]), int(m[3] or m[2]) + 1)]
    if len(set(out)) != len(out):
        raise ValueError("a port is named twice")
    return out


class CliBackend(PolledBackend):
    """A backend that logs in, runs `show` commands and logs out; read-only unless a subclass says otherwise and has a push().
    `login` is the SSH port, the user, the password and the `enable` password."""
    cli = Cli
    read_only, read_every = True, 10    # seconds: below the 15 between informs, or the rates read 0 (agent/rates.py)
    features = frozenset({"device-ssh"})

    def __init__(self, state_dir, mac, host, ports, uplink, repin, repin_var, login, apply=False):
        super().__init__(state_dir, mac, host, ports, int(uplink or 0), apply, repin == "1", repin_var)
        self.port, self.user, self.password, self.enable_password = login
        self._missing = set()

    @contextlib.asynccontextmanager
    async def _login(self, cli):
        """A session of the class `cli`, logged in and at the privileged level."""
        async with contextlib.AsyncExitStack() as stack:
            try:
                conn = await stack.enter_async_context(self.pins.ssh(
                    self.host, self.port, username=self.user, password=self.password, client_keys=[], agent_path=None,
                    connect_timeout=SSH_TIMEOUT, login_timeout=SSH_TIMEOUT, **LEGACY))
            except TimeoutError:         # with its number, so that discover.py knows it for silence and tries again
                raise ConnectionError(errno.ETIMEDOUT, "no answer to the connection") from None
            proc = await asyncio.wait_for(conn.create_process(term_type="vt100", term_size=(200, 0), errors="replace"), TIMEOUT)
            try:
                session = cli(proc, self.enable_password)
                session.login = self.user, self.password
                await session.start()
                yield session
            finally:                    # not `async with proc`: that waits without a limit for a switch that says nothing any more
                proc.close()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait_closed(), CLOSE_TIMEOUT)

    async def _ask(self, commands, needed, timeout):
        """{command: its answer} of one session. A command whose answer holds text from outside the switch (LLDP) goes last: a
        line of it may read as the prompt, and what the switch sends after that would be taken for the next command's answer."""
        out = {}
        async with asyncio.timeout(timeout), self._login(self.cli) as cli:
            for c in commands:
                try:
                    out[c] = await cli.run(c)
                except CliError as exc:
                    if c in needed:
                        raise
                    out[c] = ""
                    if c not in self._missing:   # LLDP not running, say
                        self._missing.add(c)
                        log.info("%s: %s: %s; left out", self.label, self.host, exc)
        return out

    def _get(self, commands, needed, *, timeout=None):
        limit = ANSWER_MAX if timeout is None else min(timeout, ANSWER_MAX)
        try:
            return asyncio.run(self._ask(commands, needed, limit))
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None
        except TimeoutError as exc:
            raise ConnectionError(str(exc) or ENDLESS) from None

    def push(self, want, live):
        raise NotImplementedError("read-only")   # never called: apply_enabled is False

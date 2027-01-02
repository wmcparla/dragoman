"""One CLI session to a Catalyst on classic IOS 12.2 (docs/cisco12.md, "Sessions").

The session is the same shape as the Catalyst backend's (agent/cisco_session.py), written for 12.2:
  * `terminal length 0` before anything else, so IOS never pages;
  * the echo of each command is awaited and the prompt after it ends the read, so every line of output belongs
    to the command that printed it;
  * a "?" in a line is refused: typed at a vty it calls up IOS's help and the echo never comes back;
  * in configuration mode the prompt carries the mode in brackets ("SW3750(config)#"), which tells the caller
    whether a sub-mode was entered.

The 3750G of this project speaks only the SSH algorithms of its age. They are added after the current ones
(the pattern of agent/fastiron.py), so a switch with better algorithms does not use them.
"""

import asyncio
import difflib
import hashlib
import re

# IOS 12.2 on the 3750G offers diffie-hellman-group1-sha1, ssh-rsa and the CBC ciphers. Behind the current
# ones, so a newer release never uses them.
LEGACY = {"kex_algs": "+diffie-hellman-group14-sha1,diffie-hellman-group1-sha1",
          "encryption_algs": "+aes256-cbc,aes192-cbc,aes128-cbc,3des-cbc",
          "server_host_key_algs": "+ssh-rsa,ssh-dss"}

# hostname, optional mode in brackets, then # or >. Matched only at the end of the buffer, after a line break.
PROMPT_RE = re.compile(r"(?:^|[\r\n])([\w.\-]+)(?:\(([\w\-/]+)\))?([#>])[ \t]*$")
CTRL_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x07\x0b\x0c\x0e-\x1f]")   # keeps \b and \r: render()
CONFIRM = re.compile(r"\[confirm\][ \t]*$")
YESNO = re.compile(r"\[[^\]]*yes/no[^\]]*\]:[ \t]*$", re.I)

# IOS 12.2 keeps the first 252 typed characters of a line and drops the rest without a word. Stay well below.
MAX_LINE = 240


class SessionError(Exception):
    """The session broke off: the switch did not answer, or said something the caller cannot read."""

    def __init__(self, msg, tail=""):
        super().__init__(msg)
        self.tail = tail   # the end of what the switch sent, for debugging; may hold config text, so not logged


class Result:
    """One command's answer."""

    def __init__(self, cmd, output, mode):
        self.cmd, self.output, self.mode = cmd, output, mode   # mode: None (exec) or "config", "config-if", ...

    def errors(self):
        """The lines that mean IOS refused the command."""
        return [l.strip() for l in self.output.splitlines() if l.strip().startswith("%")]

    def __repr__(self):
        return f"Result({self.cmd!r}, mode={self.mode!r}, {len(self.output)} chars)"


def render(text):
    """Text as a terminal would show it. IOS edits a line wider than the terminal in place (backspaces,
    rewrites), so the echo of a long command is only readable after this.

    A carriage return moves the cursor to the start of the line and nothing is written after it, so the line
    keeps the characters it had ("abc\\r" shows "abc"). A newline ends the line: it does not open a new empty
    one, so a text that ends with a newline does not gain a trailing blank line.
    """
    out = []
    for line in text.split("\n"):
        cells, pos = [], 0
        for ch in line:
            if ch == "\b":
                pos = max(0, pos - 1)
            elif ch == "\r":
                pos = 0
            else:
                if pos < len(cells):
                    cells[pos] = ch
                else:
                    cells.append(ch)
                pos += 1
        out.append("".join(cells))
    if out and out[-1] == "" and text.endswith("\n"):
        out.pop()   # the newline ended the last line; it did not start an empty one
    return "\n".join(out)


def clean(text):
    """Output without the control characters and the padding a terminal would drop."""
    return "\n".join(line.rstrip() for line in CTRL_RE.sub("", text.replace("\r\n", "\n")).split("\n"))


class Session:
    """Wraps an asyncssh process (or anything with stdin.write and an async stdout.read)."""

    def __init__(self, proc, timeout=20):
        self.proc, self.timeout = proc, timeout
        self.raw = self.buf = ""   # what arrived since the last prompt, and how a terminal would show it
        self.host = None

    async def _more(self, timeout):
        try:
            chunk = await asyncio.wait_for(self.proc.stdout.read(4096), timeout)
        except asyncio.TimeoutError:
            raise SessionError("no answer from the switch", self.buf[-300:])
        if not chunk:
            raise SessionError("session closed by the switch", self.buf[-300:])
        self.raw += CTRL_RE.sub("", chunk.replace("\r\n", "\n"))
        self.buf = render(self.raw)

    async def start(self):
        """Read the banner up to the first prompt and learn the hostname from it."""
        while True:
            m = PROMPT_RE.search(self.buf)
            if m:
                self.host = m.group(1)
                self.raw = self.buf = ""
                if m.group(3) != "#":
                    raise SessionError("logged in without privilege 15 (prompt ends in >)")
                return
            await self._more(self.timeout)

    async def run(self, cmd, timeout=None):
        """Send one line and return its Result once the prompt after its echo has arrived."""
        timeout = timeout or self.timeout
        if not re.fullmatch(r"[\x20-\x7e]*", cmd) or "?" in cmd:
            # Defence in depth: a control character would end the line early or leave configuration mode, and a
            # "?" calls up IOS's help instead of completing the line. Nothing the agent builds contains either.
            raise SessionError(f"refused to send a line with a control, non-ASCII or '?' character: {cmd[:60]!r}")
        if len(cmd) > MAX_LINE:
            raise SessionError(f"refused to send a line of {len(cmd)} characters; IOS keeps {MAX_LINE}")
        self.proc.stdin.write(cmd + "\n")
        try:
            return await self._result(cmd, timeout)
        except SessionError as exc:
            raise SessionError(f"{exc} after {cmd.strip()[:60]!r}", exc.tail) from None

    async def _result(self, cmd, timeout):
        # IOS echoes what was typed; a line wider than the terminal is scrolled and its start replaced by "$", so
        # wait for the end of the line. An empty line has no echo: wait for the newline.
        tail = cmd.strip()[-16:]
        while True:
            pos = self.buf.find(tail) if tail else self.buf.find("\n")
            if pos >= 0:
                after = self.buf[pos + len(tail):]
                m = PROMPT_RE.search(after)
                if m and "\n" in after and m.group(1) == self.host:
                    self.raw = self.buf = ""
                    return Result(cmd, after[:m.start()].strip("\n"), m.group(2))
            await self._more(timeout)

    async def expect(self, *patterns, timeout=None):
        """Read until the output ends in one of the patterns: (index, output). The output is consumed."""
        end = asyncio.get_running_loop().time() + (timeout or self.timeout)
        while True:
            for i, p in enumerate(patterns):
                if p.search(self.buf):
                    out, self.buf = self.buf, ""
                    return i, out
            left = end - asyncio.get_running_loop().time()
            if left <= 0:
                raise SessionError("no answer from the switch", self.buf[-300:])
            await self._more(left)


async def config_lines(sess, lines, timeout=None, stop_on_error=False):
    """Send config lines (already inside `configure terminal`) and attribute every error to its line.

    A line indented under a parent ("interface X") is sent only if the parent opened its sub-mode: otherwise it
    would run at the global level, where it could mean something else. Returns (results, failed): failed is a set
    of block keys, the interface name for an interface block and "top" for anything else; on a SessionError the
    caller must consider every line unconfirmed.

    With `stop_on_error` the sending stops at the first line IOS refused: a config that is half applied is one
    the agent cannot reason about, so the rest is not sent at all. The lines before the refusal are kept, and
    the caller undoes them.
    """
    results, failed = [], set()
    parent_ok, key = True, "top"
    for i, c in enumerate(lines):
        indented = c[:1] == " "
        if not indented:
            key = c.split(None, 1)[1] if c.startswith("interface ") else "top"
            if c.startswith("no interface "):
                key = c.split(None, 2)[2]
        if indented and not parent_ok:
            continue
        r = await sess.run(c, timeout)
        results.append(r)
        if r.mode is None:
            raise SessionError(f"left configuration mode after {c.strip()[:60]!r}")
        if r.errors():
            failed.add(key)
            if stop_on_error:
                break
        if not indented:
            # The lines under this one may only be sent when the line opened a sub-mode they belong in: an
            # "interface X" opens "config-if", and a line that stayed in "config" opens nothing.
            opens = i + 1 < len(lines) and lines[i + 1][:1] == " "
            parent_ok = not opens or r.mode in ("config", "config-if")
            if opens and not parent_ok:
                failed.add(key)
    return results, failed


async def enter_config(sess, timeout=None):
    """Enter configuration mode. Raises SessionError when IOS does not take it."""
    r = await sess.run("configure terminal", timeout)
    if r.mode != "config":
        raise SessionError("configure terminal refused", r.output[-200:])
    return r


async def leave_config(sess, timeout=None):
    """Leave configuration mode, back at the exec prompt."""
    return await sess.run("end", timeout)


async def schedule_reload(sess, minutes, timeout=None):
    """Schedule `reload in <minutes>` and answer the questions IOS 12.2 asks about it. Raises SessionError
    when the reload was not scheduled.

    IOS asks, in this order: "System configuration has been modified. Save? [yes/no]:" (when the running
    config differs from the startup config) and then "Proceed with reload? [confirm]". The first is answered
    **no**: a "yes" would write the running config to the startup config, and the startup config is the
    revert point. The second is answered with Enter, which is how IOS is told to go on. The second question and the
    "Reload scheduled for ... (in N minutes)" line were CAPTURED on the real switch (2026-12-30); the first did not
    appear on that run (the config was unchanged but for the switch's own certificate) and stays
    ASSUMED-FROM-DOCUMENTATION. A switch that asks something else makes this raise and the push is not sent.
    """
    sess.proc.stdin.write(f"reload in {minutes}\n")
    seen = ""
    for _ in range(4):
        i, out = await sess.expect(YESNO, CONFIRM, PROMPT_RE, timeout=timeout)
        seen += out
        if i == 0:
            sess.proc.stdin.write("no\n")
        elif i == 1:
            sess.proc.stdin.write("\n")
        else:
            break
    else:
        raise SessionError("the switch kept asking questions after `reload in`", seen[-300:])
    if "reload scheduled" not in seen.lower() and "reload requested" not in seen.lower():
        raise SessionError("the switch did not say the reload is scheduled", seen[-300:])
    sess.raw = sess.buf = ""
    return seen


# --- running config against startup config ----------------------------------------------------------------------
# The dead-man timer (`reload in N`) reloads the switch into its STARTUP config, and the rollback only takes back the
# lines a push wrote. A change made by hand and not saved would be thrown away by either, so a push starts only when
# the running config is the startup config. (The router backend makes the same rule: agent/edgeos_apply.py.)

# Lines that differ only because of when each text was made: the banner, the byte count, the change stamps, the clock.
HEADER = re.compile(r"^(Building configuration|Current configuration|Using \d+ out of|! Last configuration change|"
                    r"! NVRAM config last updated|! No configuration change since|ntp clock-period)", re.I)

# The switch makes its own HTTPS certificate on first use and shows it in the running config (21 lines) while the
# startup config holds only its first line (found on the real 3750G, 2026-12-30). A reload makes it again: it is not
# configuration a revert would lose, so it is left out of the comparison. Everything else still counts.
SELF_SIGNED = re.compile(r"^crypto pki certificate chain TP-self-signed-", re.I)


class NotSaved(Exception):
    """The running config is not the startup config, or the two could not be compared: nothing may be pushed.

    `lines` is the difference as ('+'|'-', line) pairs, and empty when the comparison could not be made; `reason`
    says which. The lines may hold secrets: only their number and first words are ever logged.
    """

    def __init__(self, reason, lines=()):
        super().__init__(reason)
        self.reason, self.lines = reason, list(lines)


def normalise(text):
    """A config as a list of lines, without what differs between two texts of the same config."""
    out, skipping = [], False
    for line in (line.rstrip() for line in clean(text).splitlines()):
        if SELF_SIGNED.match(line):
            skipping = True
            continue
        if skipping and line.startswith(" "):
            continue
        skipping = False
        if line and not HEADER.match(line) and line.strip() != "!":      # a bare "!" is a separator, not configuration
            out.append(line)
    return out


def fingerprint(text):
    """A fingerprint of a config as normalise() sees it: enough to tell whether it is the same config again. It is
    kept on disk, so it is a hash and not the config, which can hold secrets."""
    return hashlib.sha256("\n".join(normalise(text)).encode()).hexdigest()


def difference(running, startup):
    """The lines that are in one config and not in the other, as ('+'|'-', line): '+' only in the running config."""
    out = []
    for line in difflib.unified_diff(normalise(startup), normalise(running), lineterm="", n=0):
        if line[:1] in "+-" and not line.startswith(("+++", "---")):
            out.append((line[0], line[1:]))
    return out


async def unsaved_lines(sess, known=None):
    """What the running config has that the startup config does not, and the reverse. Read only.

    Returns (lines, own). `lines` is what blocks a push: the difference between the two configs. `own` is the number
    of differing lines that are NOT a block because the running config is exactly the one this agent left after its
    last confirmed push (`known`, a fingerprint): with CISCO12_SAVE=0 the agent's own pushes wait unsaved for a
    week of staged changes, and a hand change is what the check is for. A change made by hand after the agent's
    last push gives another fingerprint, and then every differing line blocks.

    Raises NotSaved when either config cannot be read: with nothing to compare, nothing is known about what a revert
    would throw away, so the caller must not push.
    """
    texts = []
    for command in ("show running-config", "show startup-config"):
        try:
            r = await sess.run(command)
        except (OSError, ValueError, TimeoutError, SessionError) as exc:
            raise NotSaved(f"`{command}` could not be read ({type(exc).__name__})") from None
        if r.errors():
            raise NotSaved(f"`{command}` was refused by the switch ({'; '.join(r.errors())[:80]})")
        texts.append(r.output)
    lines = difference(*texts)
    if lines and known and fingerprint(texts[0]) == known:
        return [], len(lines)
    return lines, 0


async def confirm(sess, timeout=None):
    """Answer a "[confirm]" or a "yes/no" question with "no" and read the rest.

    The agent never answers "yes": a change that needs a confirmation is a change the operator must make.
    """
    i, out = await sess.expect(CONFIRM, YESNO, timeout=timeout)
    sess.proc.stdin.write("no\n")
    _, rest = await sess.expect(PROMPT_RE, timeout=timeout)
    return out + rest

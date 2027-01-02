"""An interactive IOS CLI session over SSH that knows which output belongs to which command (docs/cisco.md,
"Sessions").

Each command is written, then its echo is awaited, then the prompt that follows the echo; the text between them is
that command's output. A prompt seen before the echo (the previous command's, or the login banner's) never ends a
read, so an IOS error line is attributed to the command that printed it. Anything unexpected (no echo, no prompt,
a prompt that left configuration mode) raises SessionError and the caller treats every unconfirmed line as not
applied.
"""

import asyncio
import re

import asyncssh

from cisco_num import ascii_int
from clishell import Cli, CliError

# hostname, optional mode in brackets, then # or >. Matched only at the end of the buffer, after a line break.
PROMPT_RE = re.compile(r"(?:^|[\r\n])([\w.\-]+)(?:\(([\w\-]+)\))?([#>])[ \t]*$")
CTRL_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x07\x0b\x0c\x0e-\x1f]")   # keeps \b and \r: render()


def render(text):
    """Text as a terminal would show it. IOS edits a line wider than the terminal in place (backspaces, rewrites,
    a "$" for the scrolled-off start), so the echo of a long command is only readable after this."""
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
    return "\n".join(out)


# IOS keeps the first 252 typed characters of a line and drops the rest without a word (proven on 16.12: a long
# "switchport trunk allowed vlan" list lost its end, and the cut "194" became VLAN 19). Stay well below.
MAX_LINE = 240
MAX_OUTPUT = 8 * 1024 * 1024   # characters of one answer, as in clishell.py: far above any running config
# Seconds for one answer from start to end. The other limits are for a silence, so a switch that sends a character now and
# then would hold the agent for good. An answer gets four times the silence it is allowed, at most twice the longest one
# (120 s, for `write memory`): a minute for a line of config, four minutes for a long `show`, still below the 300 s after
# which the health check calls the agent stuck.
PATIENCE, WHOLE = 4, 240
ALLOWED_RE = re.compile(r"(\s*)switchport trunk allowed vlan (\d[\d,\-]*)$")


def vlan_ids(text):
    out = set()
    for part in text.split(","):
        a, _, b = part.partition("-")
        lo, hi = ascii_int(a, 1, 4094), ascii_int(b or a, 1, 4094)
        if lo is None or hi is None:
            continue   # not a VLAN list element (a sign, an empty field): left out, not a crash
        out.update(range(lo, hi + 1))
    return out


def vlan_ranges(ids):
    """[2, 3, 4, 7] -> ['2-4', '7'], as IOS writes them."""
    out, ids = [], sorted(ids)
    for v in ids:
        if out and out[-1][1] == v - 1:
            out[-1][1] = v
        else:
            out.append([v, v])
    return [f"{a}-{b}" if b > a else f"{a}" for a, b in out]


def fit(line):
    """The line, or the lines to type instead when it is too long for IOS; None when it cannot be split.
    A long allowed-VLAN list becomes one "allowed vlan" line plus "allowed vlan add" lines, as IOS itself
    writes it in the running config."""
    if len(line) <= MAX_LINE:
        return [line]
    m = ALLOWED_RE.fullmatch(line)
    if not m:
        return None
    out, cur, ind = [], [], m.group(1)

    def head():
        return f"{ind}switchport trunk allowed vlan {'add ' if out else ''}"
    for r in vlan_ranges(vlan_ids(m.group(2))):
        if cur and len(head()) + len(",".join(cur + [r])) > MAX_LINE:
            out.append(head() + ",".join(cur))
            cur = []
        cur.append(r)
    out.append(head() + ",".join(cur))
    return out


# IOS shows at most this many characters of the hostname in a configuration-mode prompt (proven on 16.12: hostname
# "labswitch-access-0001xyz" gives "labswitch-access-000(config)#"); the exec prompt shows it whole.
PROMPT_HOST_MAX = 20


def same_host(seen, host):
    """True when a prompt's hostname `seen` is `host`, allowing for IOS's cut in configuration mode."""
    if not seen or not host:
        return False
    short, long_ = sorted((seen, host), key=len)
    return seen == host or (len(short) == PROMPT_HOST_MAX and long_.startswith(short))


class SessionError(Exception):
    def __init__(self, msg, tail=""):
        super().__init__(msg)
        self.tail = tail   # the end of what the switch sent, for debugging; may hold config text, so not logged


def is_error(line):
    """An IOS line saying a command was not taken. Warnings known to be harmless are left to the caller's own
    predicate (cisco.ios_error)."""
    line = line.strip()
    return line.startswith("%") or line.startswith("Command rejected")


def shown(cmd):
    """A command as an error may name it: cut, and without what follows `key`. The log filter (cisco_dot1x.mask) knows a
    secret only whole and as it is, so not after a cut or in repr()'s spelling."""
    cmd = cmd.strip()
    return "'key <secret>'" if cmd.startswith("key ") else repr(cmd[:60])


class Result:
    def __init__(self, cmd, output, mode):
        self.cmd, self.output, self.mode = cmd, output, mode   # mode: None (exec) or "config", "config-if", ...

    def errors(self, pred=is_error):
        return [l.strip() for l in self.output.splitlines() if pred(l)]

    def __repr__(self):
        return f"Result({self.cmd!r}, mode={self.mode!r}, {len(self.output)} chars)"


def valid_enable_password(value):
    return value == value.strip() and 0 < len(value) <= MAX_LINE and value.isascii() and value.isprintable()


class EnableRefused(SessionError):
    """Do not keep offering the password on later polls."""


class _Enable(Cli):
    """Use the shared enable exchange only between the two EXEC prompts. IOS echoes the command."""
    allowed = re.compile("enable")
    pager = re.compile(r"(?!)")
    prompt = re.compile(r"\A([\w.\-]+)([#>])\Z")
    enable_setting, docs = "CISCO_ENABLE_PW", "docs/cisco.md"

    def _enable_reply(self, text, sent):
        if not sent:
            echo, _, text = text.lstrip().partition("\n")
            if echo != "enable":
                raise CliError("missing enable echo")
        text = text.strip()
        hit = self._prompt(text) or re.fullmatch(r"(password):", text, re.I)
        if not hit:
            raise CliError("unexpected enable prompt")
        self.asked = hit.re is not self.prompt
        return hit

    async def enter(self, host):
        self.host, self.asked = host, False
        try:
            await self._enable()
        except CliError:
            raise EnableRefused("enable refused, check CISCO_ENABLE_PW and restart the agent") from None
        except (OSError, asyncssh.Error):
            if self.asked:   # a disconnect after the password may itself be a refusal
                raise EnableRefused("enable unconfirmed, check CISCO_ENABLE_PW and restart the agent") from None
            raise SessionError("connection lost during enable") from None


class Session:
    """Wraps an asyncssh process (or anything with stdin.write and an async stdout.read)."""

    def __init__(self, proc, timeout=15):
        self.proc, self.timeout = proc, timeout
        self.host = None
        self._clear()

    def _clear(self):
        self.lines, self.last, self.size = [], "", 0   # since the last prompt: finished lines as shown, the raw rest, all of it

    @property
    def buf(self):
        """What arrived since the last prompt, as a terminal would show it."""
        return "".join(self.lines) + self._last()

    def _last(self):
        return render(CTRL_RE.sub("", self.last))

    def _at_prompt(self):
        """The prompt when the last line is one. A long answer comes in thousands of pieces, so each piece is looked at
        alone, and all of them only when this says that the answer may be complete."""
        return PROMPT_RE.search(self._last()) if len(self.last) < 4096 else None   # no prompt is as long

    @staticmethod
    def _end(timeout):
        """When an answer must be complete whose silences may last `timeout`."""
        return asyncio.get_running_loop().time() + min(PATIENCE * timeout, WHOLE)

    async def _more(self, timeout, end):
        left = end - asyncio.get_running_loop().time()
        try:
            chunk = await asyncio.wait_for(self.proc.stdout.read(4096), max(0, min(timeout, left)))
        except asyncio.TimeoutError:
            raise SessionError("no answer from the switch" if timeout < left else "the switch did not finish its answer in time",
                               self.buf[-300:])
        if not chunk:
            raise SessionError("session closed by the switch", self.buf[-300:])
        self.size += len(chunk)
        if self.size > MAX_OUTPUT:
            raise SessionError("endless output from the switch", self.buf[-300:])
        head, end, rest = chunk.rpartition("\n")
        if end:
            self.lines.append(render(CTRL_RE.sub("", self.last + head)) + "\n")
            self.last = ""
        self.last += rest

    async def start(self, enable_password=""):
        """Read the banner up to the first prompt and learn the hostname from it."""
        end = self._end(self.timeout)
        while True:
            m = self._at_prompt()
            if m:
                self.host = m.group(1)
                self._clear()
                if m.group(2):
                    raise SessionError("expected an EXEC prompt at login")
                if m.group(3) == "#":
                    return
                if not enable_password:
                    raise SessionError("logged in without privilege 15 (prompt ends in >)")
                if not valid_enable_password(enable_password):
                    raise SessionError("invalid CISCO_ENABLE_PW")
                await _Enable(self.proc, enable_password, self.timeout).enter(self.host)
                return
            await self._more(self.timeout, end)

    async def run(self, cmd, timeout=None):
        """Send one line and return its Result once the prompt after its echo has arrived."""
        timeout = timeout or self.timeout
        if not re.fullmatch(r"[\x20-\x7e]*", cmd) or "?" in cmd:
            # Defence in depth: a control character would end the line early or leave configuration mode, and a
            # "?" calls up IOS's help instead of completing the line. Nothing the agent builds contains either.
            raise SessionError(f"refused to send a line with a control, non-ASCII or '?' character: {shown(cmd)}")
        self.proc.stdin.write(cmd + "\n")
        try:
            return await self._result(cmd, timeout)
        except SessionError as exc:
            raise SessionError(f"{exc} after {shown(cmd)}", exc.tail) from None

    async def _result(self, cmd, timeout):
        # IOS echoes what was typed; a line wider than the terminal is scrolled and its start replaced by "$", so
        # wait for the end of the line. An empty line has no echo: wait for the newline.
        tail = cmd.strip()[-16:]
        new_host = cmd.split()[1] if re.match(r"\s*hostname \S+$", cmd) else None
        end = self._end(timeout)
        while True:
            m = self._at_prompt()
            if m and (same_host(m.group(1), self.host) or same_host(m.group(1), new_host)):
                text = self.buf
                pos = text.find(tail) if tail else text.find("\n")
                after = text[pos + len(tail):] if pos >= 0 else ""
                m = PROMPT_RE.search(after)
                if m and "\n" in after:
                    if same_host(m.group(1), new_host):
                        self.host = new_host
                    elif len(m.group(1)) > len(self.host):
                        self.host = m.group(1)   # learned from a cut prompt; the exec prompt has it whole
                    self._clear()
                    return Result(cmd, after[:m.start()].strip("\n"), m.group(2))
            await self._more(timeout, end)


async def push(sess, cmds, pred=is_error):
    """Send config lines (already inside `configure terminal`) and attribute every error to its line.

    A line indented under a parent ("interface X", "spanning-tree mst configuration") is sent only if the parent
    opened its sub-mode: otherwise it would run at the global level, where it could mean something else. Returns
    (results, failed): failed is a set of block keys, the interface name for an interface block and "top" for
    anything else; on a SessionError the caller must consider every line unconfirmed."""
    results, failed = [], set()
    parent_ok, key = True, "top"
    for i, c in enumerate(cmds):
        indented = c[:1] == " "
        if not indented:
            key = c.split(None, 1)[1] if c.startswith("interface ") else "top"
            if c.startswith("no interface "):
                key = c.split(None, 2)[2]
        if indented and not parent_ok:
            continue
        lines = fit(c)
        if lines is None:
            results.append(Result(c, f"% not sent: longer than {MAX_LINE} characters", "config"))
            failed.add(key)
            parent_ok = indented   # a parent that was not sent opened nothing
            continue
        for part in lines:
            r = await sess.run(part)
            results.append(r)
            if r.mode is None:
                raise SessionError(f"left configuration mode after {shown(part)}")
            if r.errors(pred):
                failed.add(key)
        if not indented:
            opens = i + 1 < len(cmds) and cmds[i + 1][:1] == " "
            parent_ok = not opens or r.mode != "config"
            if opens and not parent_ok:
                failed.add(key)
    return results, failed

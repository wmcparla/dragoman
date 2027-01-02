"""A Cisco 300 series switch (SG300-10PP) behind the UniFi controller, over its SSH command line (docs/sg300.md).

  read     `show interfaces status`, `show interfaces counters`, `show mac address-table`, `show lldp neighbors`,
           `show vlan`, `show power inline`, `show power inline consumption`, `show system` and `show version`
  write    the ports' VLAN membership, mode, description and admin state, the VLANs, and each port's PoE
  safety   the SG300 has no config-replace and no commit-confirmed. So a change is made in the running config, read
           back over a new connection, and only then written to the startup config with `copy running-config
           startup-config`. A push that is not confirmed is undone with `copy startup-config running-config`, and a
           push that cut the agent off disappears at the next reload, because the startup config was never touched.

The read-only / dry-run default, the diff before every change and the management-VLAN guard are in docs/sg300.md.
The parsers and the command builders are in sg300_cli.py, where they are tested without a switch.
"""

import asyncio
import difflib
import hashlib
import json
import logging
import os
import re
import time

import asyncssh
import asyncssh.connection as _asyncssh_connection

import polled
import portcfg
import sg300_cli
import sg300_ctrl
import sg300_write
from backend import POE_8023AF, dispatch
from polled import PolledBackend

log = logging.getLogger("dragoman.sg300")

# The 300 series answers a channel open with a maximum packet size of 128 bytes, and asyncssh refuses anything under 1 KiB
# ("Invalid maximum packet size"), which OpenSSH accepts. Found on the real switch on 2026-12-28. The limit is a module
# constant of asyncssh and not a setting of a connection, so it is lowered here, when this backend is loaded: a
# switch of another kind never loads this module (backends.make), and keeps asyncssh's own limit.
if getattr(_asyncssh_connection, "_MIN_ACCEPTED_MAX_PKTSIZE", 0) > 128:
    _asyncssh_connection._MIN_ACCEPTED_MAX_PKTSIZE = 128

SSH_TIMEOUT, TIMEOUT = 30, 60       # seconds
READ_EVERY = 30
MAX_OUTPUT = 8 * 1024 * 1024        # characters of one command
# The 300 series firmware of 1.4.x offers only these key exchanges and this host key type. They are behind the
# current ones, so a newer firmware never uses them; they are added, not replaced.
PRODUCTION_SSH_GAP = 3.0
SSH_GAP = PRODUCTION_SSH_GAP   # seconds between two connections to the switch (docs/sg300.md); a test sets it to 0
SSH_RETRIES = 3       # more tries for a connect the switch answered with text
LEGACY = {"kex_algs": "+diffie-hellman-group-exchange-sha1,diffie-hellman-group1-sha1",
          "server_host_key_algs": "+ssh-rsa",
          "encryption_algs": "+aes256-cbc,aes192-cbc,aes128-cbc,3des-cbc"}
# The commands that read the switch. Nothing else is ever sent by a read.
# Every command here is one the switch was measured to answer (the capture of 2026-12-24, in
# tests/fixtures/sg300/). The commands that firmware does not have are not here:
# `show interfaces description` (not in the CLI), `show power inline consumption` (not in the CLI),
# `show lldp neighbors detail` (wrong parameters), `show memory statistics` (unrecognized).
SHOW = {
    "status": "show interfaces status",
    "config": "show interfaces configuration",
    "counters": "show interfaces counters",
    "macs": "show mac address-table",
    "lldp": "show lldp neighbors",
    "vlans": "show vlan",
    "poe": "show power inline",
    "system": "show system",
    "version": "show version",
    "cpu": "show cpu utilization",
    "running": "show running-config",
    "cdp": "show cdp neighbors",
    "storm": "show storm-control",
    "stp": "show spanning-tree detail",
}
# The prompt of a privileged session: the switch's hostname, then "#". A user-level session ends with ">".
# The configuration modes of the 300 series put their name between the host name and the "#":
# "switchxxxxxx(config)#", "switchxxxxxx(config-if)#", "switchxxxxxx(config-vlan)#" (Cisco's "300 Series
# Managed Switches Command Line Interface Guide", release 1.4). So the mode is a part of the prompt, and
# the host name is what stands in front of it.
PROMPT = re.compile(r"(?:^|\n)([^\n]{1,120}?)\s*([#>])[ \t]*$")
# The mode in a prompt: the "(config)", "(config-if)", "(config-vlan)" and "(config-vlan-db)" of the 300
# series. The host name of the switch stands in front of it.
MODE = re.compile(r"\((?:config(?:-[a-z]+)*)\)\s*$")
# The switch asks for the user name and the password when the session starts, and again when it wants the
# privileged level ("login", or "enable" with a level-15 password).
ASK = re.compile(r"(user\s*name|user name|login|password|enter password)[ \t]*:[ \t]*$", re.I)
REFUSED = re.compile(r"^\s*%?\s*(invalid input|error|invalid command|unknown command|incomplete command|"
                     r"ambiguous|permission denied|not allowed|no such|unrecognized|wrong number of parameters|"
                     r"invalid range)", re.I | re.M)
# The questions the 300 series asks before it does the thing. It waits for the answer, so the agent has to
# give one: "Do you want to continue? (y/n) [Y]" before a scheduled reload, "Overwrite file [startup-config]
# ?[Yes/press any key for no]" before it saves, "Destination filename [startup-config]?" before the copy.
QUESTION = re.compile(r"(do you want to continue|overwrite file|destination filename|are you sure|"
                       r"\(y/n\)|\[yes/press any key for no\])", re.I)
# What a read may send: a list of what is allowed, not of what is not. A configuring command, a restart of the
# switch, or a `show` command with a second command after it is refused before it reaches the switch.
READ = re.compile(r"show [a-z0-9][a-z0-9 .:/-]*|terminal datadump")
# The commands that change the switch, and the ones that go with them (leaving the configuration mode, the
# questions). Only a call that says allow_write=True may send one of these: a read never does.
WRITE = re.compile(r"^(vlan|interface|switchport|description|shutdown|no shutdown|spanning-tree|power inline|"
                   r"port-channel|channel-group|copy|no |exit|configure|end|terminal|show|name |reload|"
                   r"write |storm-control|speed |duplex |negotiation|port jumbo-frame|set interface|"
                   r"clear counters)\b")


class CliError(ValueError):
    """The switch refused a command or answered something that is not its output."""


# --- running config against startup config --------------------------------------------------------------------------
# The watchdog (`reload in`) reloads the switch into its STARTUP config, and the undo is `copy startup-config
# running-config`. A change made by hand and not saved would be thrown away by either, so a push starts only when the
# running config is the startup config. (The EdgeRouter backend makes the same rule: agent/edgeos_apply.py.)

# What differs between two texts of the same config: the header (its lines are the same in both, but the switch
# prints them in front of the config), the separators and the closing `end`.
HEADER = re.compile(r"^(config-file-header|end$|!|v\d+\.\d+)", re.I)


class NotSaved(Exception):
    """The running config and the startup config could not be compared: nothing may be pushed.

    (A difference is not an exception: `difference()` returns it.) `reason` says why the comparison could not be
    made. It never carries config text, which can hold secrets.
    """

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def normalise(text):
    """A config as a list of lines, without what differs between two texts of the same config."""
    return [line for line in (line.rstrip() for line in clean(text).splitlines())
            if line.strip() and not HEADER.match(line)]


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


# --- the session ----------------------------------------------------------------------------------------------------

def clean(text):
    """Output as a terminal would show it: no control characters, no padding at the ends of the lines."""
    control = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x07\x0b\x0c\x0e-\x1f]")
    out = []
    for line in control.sub("", text).replace("\r\n", "\n").split("\n"):
        while "\b" in line:
            line = re.sub(r"[^\b]\b|^\b", "", line)
        out.append(line.rstrip())
    return "\n".join(out)


class Cli:
    """One login on an asyncssh process (anything with stdin.write and an async stdout.read).

    The 300 series takes the SSH login as "none" and asks for the user name and the password inside the
    session: the session opens with "User Name:", then "Password:", and only then does the switch give its
    prompt. So the login is answered here, before any command is sent.

    `password` is the session's own password (SG300_PW). `enable` is the password of the privileged level,
    when the switch asks for one after the login (SG300_ENABLE_PW); it is empty when the login is already
    privileged, which is what the switch did in the capture.
    """

    def __init__(self, proc, password="", timeout=TIMEOUT, enable=""):
        self.proc, self.password, self.timeout = proc, password, timeout
        self.enable = enable
        self.buf, self.host, self.privileged = "", None, False
        self.user = ""

    async def _until(self, found):
        """Read until found(clean text) is true; its value and the text."""
        while True:
            text = clean(self.buf)
            if (hit := found(text)):
                self.buf = ""
                return hit, text
            try:
                chunk = await asyncio.wait_for(self.proc.stdout.read(65536), self.timeout)
            except asyncio.TimeoutError:
                raise ConnectionError("the switch stopped answering") from None
            if not chunk:
                raise ConnectionError("the switch closed the session")
            self.buf += chunk
            if len(self.buf) > MAX_OUTPUT:
                raise CliError("endless output")

    def _prompt(self, text):
        m = PROMPT.search(text)
        if not m:
            return None
        # A prompt whose host name is not the switch's is another line that ends in "#".
        #
        # The configuration modes put their name between the host name and the "#"
        # ("switchxxxxxx(config)#"), so the name is taken off before the host is compared: the host of the
        # switch is what stands in front of the mode, and it is the same in every mode.
        host = MODE.sub("", m[1]).strip()
        if self.host is not None and host and host != self.host:
            return None
        return m

    async def start(self):
        """Get to a privileged prompt, answering the switch's own prompts for the login.

        The switch asks "User Name:" and "Password:" inside the session. Some firmware versions give a
        prompt first and ask again for the privileged level ("login"); both are answered here.
        """
        asked_user = False
        while True:
            hit, _ = await self._until(lambda t: self._prompt(t) or ASK.search(t))
            if hit.re is PROMPT:
                self.host = hit[1].strip()
                if hit[2] == ">":
                    # A user-level session: the switch asks again for a privileged one.
                    await self._elevate()
                    continue
                self.privileged = True
                break
            if not self.password:
                raise CliError("the switch asks for a login; set SG300_PW (docs/sg300.md)")
            if hit[1].lower().startswith("user") and not asked_user:
                asked_user = True
                self.proc.stdin.write(self.user + "\n")
            else:
                self.proc.stdin.write(self.password + "\n")
        # `terminal datadump` sends the whole output at once instead of paging it, and is the 300 series' own way of
        # turning the pager off.
        try:
            await self.run("terminal datadump")
        except CliError:
            log.debug("sg300: terminal datadump refused; the output is paged")

    async def _elevate(self):
        """Answer the switch's prompt for a privileged login: `login` asks a user name and a password.

        The password it wants here is the one of the privileged level (SG300_ENABLE_PW). When that variable is
        not set the session's own password is tried: some firmware asks for the same password twice.
        """
        self.proc.stdin.write("login\n")
        asked_user = False
        password = self.enable or self.password
        while True:
            hit, text = await self._until(lambda t: self._prompt(t) or ASK.search(t))
            if hit.re is PROMPT:
                if hit[2] == "#":
                    return
                raise CliError("the switch did not give a privileged session (SG300_ENABLE_PW)")
            if not password:
                raise CliError("the switch asks for a privileged login; set SG300_ENABLE_PW (docs/sg300.md)")
            if hit[1].lower().startswith("user") and not asked_user:
                asked_user = True
                self.proc.stdin.write(self.user + "\n")
            else:
                self.proc.stdin.write(password + "\n")

    async def run(self, command, allow_write=False, ask=None):
        """The command's output, without its echo and the prompt after it. Raises CliError when it is refused.

        `ask` is the answer to give when the switch asks a question before it does the thing: the 300
        series asks "Do you want to continue? (y/n) [Y]" before a scheduled reload, and "Overwrite file
        [startup-config] ?[Yes/press any key for no]" before it saves. Without an answer the question is
        left unanswered and the switch waits, so the session times out.

        The answer is given once. The switch's question stays in the buffer until the prompt comes, so a
        reader that gave the answer on every read would give it over and over: the 300 series would be
        answered a thousand times a second, and the session would never end.
        """
        # One line, always: a line break inside a command would send a second command the check never saw.
        if "\n" in command or "\r" in command or \
                not (READ.fullmatch(command) or (allow_write and WRITE.match(command.strip()))):
            raise CliError(f"not sent, as a read sends only show commands: {command[:60]!r}")
        self.proc.stdin.write(command + "\n")
        answered = False

        def done(text):
            nonlocal answered
            at = text.find(command)
            if at < 0:
                return None
            tail = text[at + len(command):]
            # A question of the switch: it waits for the answer, so the prompt is not there yet.
            if ask and not answered and QUESTION.search(tail):
                answered = True
                self.proc.stdin.write(ask + "\n")
                return None
            return self._prompt(tail)
        m, text = await self._until(done)
        out = text[text.find(command) + len(command):]
        out = out[:PROMPT.search(out).start()].strip("\n")
        if REFUSED.search(out[:400]):
            raise CliError(f"{command}: {out.strip().splitlines()[0][:100]}")
        return out

    async def write(self, commands):
        """Send commands that change the switch; the output of each, joined."""
        out = []
        for command in commands:
            out.append(await self.run(command, allow_write=True))
        return "\n".join(out)


# --- what the switch says -------------------------------------------------------------------------------------------

def port_table(ports, status, descriptions, macs, counters, poe, stp=None):
    """The inform's port table: one row per UniFi port. `stp` is `show spanning-tree detail`, as sg300_cli reads it:
    the port's role and state, its cost and whether it runs as an edge port."""
    rows = []
    for idx in ports:
        number = idx
        s = status.get(number, {})
        t = (stp or {}).get(number) or {}
        row = polled.row(number, descriptions.get(number) or sg300_cli.port_name(number),
                         bool(s.get("up")), int(s.get("speed") or 0), False,
                         bool(s.get("full", True)), bool(s.get("enabled", True)),
                         macs.get(number, []), counters.get(number, {}),
                         **polled.stp_fields(t.get("role"), t.get("state"), t.get("cost", 0), bool(t.get("portfast")),
                                             bool(s.get("up"))))
        p = poe.get(number)
        if p:
            # This firmware does not say what a port draws: there is no `show power inline consumption`, and
            # `show power inline gigabitethernet N` gives the port's limit and its counters, not its draw.
            # So the watts are not made up: they stay at zero, and the port's own state is what is known.
            row.update({"poe_mode": "auto" if p["enabled"] else "off", "poe_enable": bool(p["powered"]),
                        "poe_good": bool(p["powered"]), "poe_class": p["class"] or "Unknown",
                        "poe_power": "0.00", "poe_voltage": "0.00", "poe_current": "0.00"})
        rows.append(row)
    return rows


def config(ports, running, vlan_table):
    """The switch's own configuration as a portcfg.Config.

    The portcfg.Port has no field for the switch's own port mode, so the modes are read from the running config
    again by the caller (`Sg300Backend.read_config`): what a trunk or a general port is here matters for the write
    side, and it is not in the compared fields.

    The untagged VLAN of a port is read from `show vlan`, not only from the running config: a 300 series switch
    writes `switchport trunk native vlan N` only when N is not the default, so the running config of a switch
    whose ports carry VLAN 1 untagged says nothing about their native VLAN at all. Without this the write path
    would believe every port's native VLAN had to change.
    """
    natives = sg300_cli.natives(vlan_table)
    out = {}
    for number in ports:
        entry = running.ports.get(number)
        if entry is None:
            out[number] = portcfg.Port(odd="not found on the switch")
            continue
        native = entry.get("native")
        if native is None and entry.get("mode") != "general":
            native = natives.get(number)
        tagged = set(entry.get("tagged") or ())
        untagged = set(entry.get("untagged") or ())
        if entry.get("mode") == "access":
            native = native if native is not None else 1
            tagged = set()
        else:
            # The native VLAN is untagged on the wire and is not listed as tagged.
            tagged -= {native} if native is not None else set()
        odd = ""
        if entry.get("mode") == "general":
            odd = "a general port (untagged in " + ",".join(map(str, sorted(untagged))) + ")"
        # The spanning-tree edge setting is what `show spanning-tree detail` says the port is set to (auto, enabled or
        # disabled); a word of it the agent does not know is "unknown", which no wish equals. Without the table, the
        # running config's own line is what there is.
        if "edge" in entry:
            edge = entry["edge"] or "unknown"
        else:
            edge = "enabled" if entry.get("portfast") else "disabled" if entry.get("portfast") is False else "auto"
        speed = (entry["speed"], bool(entry.get("duplex", True))) if entry.get("speed") else None
        storm = None if entry.get("storm") is None else sg300_ctrl.storm_words(entry["storm"])
        out[number] = portcfg.Port(enabled=not entry.get("shutdown", False),
                                   name=portcfg.clean_name(entry.get("name")),
                                   native=native, tagged=frozenset(tagged),
                                   edge=edge, guard=bool(entry.get("bpduguard", False)),
                                   stp=entry.get("stp", True), speed=speed, storm=storm, odd=odd)
    vlans = set(running.vlans) | {v for v in vlan_table}
    return portcfg.Config(out, frozenset(vlans),
                          running.stp in (None, "rstp", "stp", "mst", "pvst"),
                          running.priority, None)


def port_mode(entry):
    """The switch's own port mode of a port's block in the running config: "trunk", "general" or "access".

    A port that says nothing about its mode is a trunk: that is what a 300 series switch does with a port that is
    in no VLAN and has no mode line.
    """
    if entry is None:
        return None
    mode = entry.get("mode")
    return mode if mode in ("trunk", "general", "access") else "trunk"


# --- the backend ----------------------------------------------------------------------------------------------------

class Sg300Backend(PolledBackend):
    label, docs = "sg300", "docs/sg300.md"
    # What the switch really does. Each is undone when the controller sets it back to its default.
    # Each one is read back from the switch (`show interfaces configuration`, `show storm-control`, `show
    # spanning-tree detail`), so a push is confirmed against what the switch says and taken back when it is not.
    # Not claimed: "igmp-snooping" and "isolation" (neither is read back: nothing of them was recorded on the switch),
    # and the rest of the list in docs/sg300.md.
    features = frozenset({"device-ssh", "stp", "vlan-access", "vlan-tagging", "port-speed", "storm-control",
                          "stp-auto-edge", "stp-bpdu-guard"})
    # The UniFi model this switch poses as: (model code, display name, system id).
    #
    # USLP8P is the USW Pro 8 PoE. The controller's own device database (uidb.json, the file the controller
    # reads its models from) has it as:
    #
    #     "USLP8P": {"name": "USW Pro 8 PoE", "names": {"sku": "USW-Pro-8-PoE"},
    #                "type": "usw", "features": {"poe": true},
    #                "ports": {"standard": 8, "plus": [9, 10]}, "adoptability": "adoptable"}
    #
    # So the controller knows the code, draws a ten-port PoE switch (eight copper plus the two the
    # "plus" ports are), and accepts the adoption: "adoptable" is the controller's own word. Ten ports is
    # the shape of an SG300-10PP (ten gigabit copper ports, eight of them PoE), and PoE is what the
    # SG300-10PP has.
    #
    # The system id is carried over from the SwOS backend in this same repository, which adopts with
    # exactly this triple against a real controller (docs/swos.md); the public device database does not
    # carry system ids. It is therefore PROVEN-BY-PRECEDENT, not measured here.
    #
    # The two SFP+ cages are drawn where the switch has two more copper ports: the port table the agent
    # sends is what the controller reads the ports from, so the ports are the switch's own ten gigabit
    # copper ports whatever the model's faceplate says.
    DEFAULT_MODEL = ("USLP8P", "USW-Pro-8-PoE", 60762)

    @property
    def model(self):
        """The UniFi model this switch poses as: the smallest one with at least as many ports as the switch has, as
        `discover.model_for()` chooses for the other backends. The controller refuses the port settings of a switch that
        has more ports than its model, so a 28-port SG300 cannot pose as a ten-port one. DEVICE_MODEL,
        DEVICE_MODEL_DISPLAY and DEVICE_SYSID still win (dragoman.model_identity)."""
        if not self.ports:
            return self.DEFAULT_MODEL
        import discover
        try:
            return tuple(discover.model_for(len(self.ports)))
        except discover.Stop:       # more ports than any model has: the agent's own default, and DEVICE_MODEL decides
            return None


    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("SG300_PORTS", "auto")
        super().__init__(state_dir, mac, os.environ["SG300_HOST"], sg300_cli.expand_ports(spec),
                         int(os.environ.get("SG300_UPLINK", "0") or 0),
                         os.environ.get("SG300_APPLY", "0") == "1",
                         os.environ.get("SG300_REPIN", "0") == "1", "SG300_REPIN")
        self.port = int(os.environ.get("SG300_PORT", "22"))
        self.user = os.environ.get("SG300_USER", "")
        self.password = os.environ.get("SG300_PW", "")
        self.enable_password = os.environ.get("SG300_ENABLE_PW", "")
        # The ports the agent must not change the untagged VLAN of, and the ones it must not change the VLAN
        # membership of at all: the uplink to the switch above, and the port the access point is on.
        # An unset variable guards nothing.
        self.guard_native = set(sg300_cli.expand_ports(os.environ.get("SG300_GUARD_NATIVE", "") or "auto"))
        self.guard_membership = set(sg300_cli.expand_ports(os.environ.get("SG300_GUARD_PORTS", "") or "auto"))
        # The only ports a push may change; unset: any port the guard does not protect.
        self.write_ports = (frozenset(sg300_cli.expand_ports(os.environ["SG300_WRITE_PORTS"]))
                            if os.environ.get("SG300_WRITE_PORTS") else None)
        self.save = os.environ.get("SG300_SAVE", "0") == "1"
        # The switch answers a connection that follows the last one too closely with the text "Protocol mismatch." (one
        # in twenty; none in thirty connects 3 s apart): leave a gap between connections and try a failed one again.
        self.pins.ssh_gap, self.pins.ssh_retries = SSH_GAP, SSH_RETRIES
        # The minutes the switch has to reload itself if the push cuts the agent off. The watchdog is the
        # `reload in <minutes>` of the 300 series: the switch reboots and comes back with the startup
        # config, which was not written, so the old working config is back. 0 turns the watchdog off.
        # The unit is MINUTES, the unit `reload in` takes: `SG300_ROLLBACK=120` is two hours, not two
        # minutes (docs/sg300.md, "Applying").
        self.rollback = int(os.environ.get("SG300_ROLLBACK", "30") or 0)
        self.watchdog = self.rollback > 0
        # Whether a change made by hand on the switch is pushed over. It is not, unless the operator says so.
        self.override = os.environ.get("SG300_OVERRIDE", "0") == "1"
        # Whether the controller's Restart may reload the switch. It may not, unless the operator says so.
        self.allow_reload = os.environ.get("SG300_ALLOW_RELOAD", "0") == "1"
        # The PoE budget of the switch in watts, when the switch does not say it itself.
        self.poe_budget_watts = int(os.environ.get("SG300_POE_BUDGET", "0") or 0)
        # How long the agent waits for the switch to answer before it gives up on the session. The 300 series
        # asks a question before it does the thing ("Do you want to continue? (y/n) [Y]"), and a question
        # that is not answered waits forever, so the wait has to be bounded: the agent gives up rather than
        # hang. SG300_TIMEOUT is in seconds.
        self.timeout = int(os.environ.get("SG300_TIMEOUT", "") or TIMEOUT)
        # Where the agent writes what it applied, so a drift can be measured against it.
        self.applied_file = os.path.join(state_dir, "sg300-applied.json")
        # The fingerprint of the running config this agent left after its last confirmed push (the saved-config check).
        self.running_file = os.path.join(state_dir, "sg300-running.sha256")
        self._poe, self._nominal, self._consumed, self._missing, self._raw = {}, None, None, set(), None
        self._applied = {}
        # The switch's own port mode of each port ("trunk", "general" or "access"), which the compared fields do
        # not carry but the write side needs.
        self._modes = {}
        # The LLDP capabilities of each port's neighbour: how the access point's port is found.
        self._lldp_caps = {}
        self._lldp_readable, self._cdp_ports = False, set()
        # The switch's own config as the shared shape, as the last read found it.
        self._live = None
        # The controller's per-port settings the shared port shape does not carry.
        self._controller_extra = {}

    # --- the session ------------------------------------------------------------------------------------------------
    async def _ask(self, commands, needed=(), write=False):
        """The output of each command, over one session."""
        out = {}
        async with self.pins.ssh(self.host, self.port, username=self.user, password=self.password or None,
                                 client_keys=[], agent_path=None, connect_timeout=SSH_TIMEOUT,
                                 login_timeout=SSH_TIMEOUT, **LEGACY) as conn:
            async with conn.create_process(term_type="vt100", term_size=(200, 0), errors="replace") as proc:
                cli = Cli(proc, self.password, timeout=self.timeout, enable=self.enable_password)
                cli.user = self.user
                await cli.start()
                for command in commands:
                    try:
                        out[command] = await cli.run(command, allow_write=write)
                    except CliError as exc:
                        if command in needed:
                            raise
                        out[command] = ""
                        if command not in self._missing:
                            self._missing.add(command)
                            log.info("sg300: %s: %s; left out", self.host, exc)
        return out

    def _get(self, commands, needed=()):
        try:
            return asyncio.run(self._ask(commands, needed))
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None

    # --- read ------------------------------------------------------------------------------------------------------
    def read_state(self):
        # The descriptions come from the running config: this firmware has no `show interfaces description`
        # (the command is not in its CLI, and the capture of it is a "% Invalid input detected"). Sending
        # it and treating the refusal as fatal would fail the whole read on this switch.
        wanted = [SHOW["status"], SHOW["running"], SHOW["macs"], SHOW["lldp"], SHOW["poe"],
                  SHOW["system"], SHOW["version"], SHOW["counters"], SHOW["cpu"], SHOW["stp"]]
        # The error counters are not in the all-ports table: they are in the per-port form of the counters command. They
        # are asked in the same session as the rest, one login for the read and not one per port. The very first read
        # with SG300_PORTS=auto does not know the ports yet, and asks for them in a second session.
        per_port = self._per_port()
        a = self._get(wanted + per_port, wanted[:2])
        status = sg300_cli.interfaces_status(a[SHOW["status"]])
        self._map(status)
        ports = list(self.ports)
        if not per_port:
            per_port = self._per_port()
            if per_port:
                a.update(self._get(per_port))
        descriptions = sg300_cli.descriptions(a[SHOW["running"]])
        macs = sg300_cli.mac_table(a[SHOW["macs"]])
        # The traffic counters of every port come from one command: `show interfaces counters` prints the
        # table of all ten ports. The error counters are not in that table: they are in the per-port form,
        # `show interfaces counters gigabitethernet N`, which was captured for one port only.
        counters = sg300_cli.counters_all(a[SHOW["counters"]])
        counters = {number: counts for number, counts in counters.items() if number in ports}
        for number, command in zip(ports, per_port):
            try:
                got = sg300_cli.counters(a[command])
            except sg300_cli.SwitchError as exc:
                log.info("sg300: %s: %s; no error counters for port %d", self.host, exc, number)
                continue
            if number in got:
                counters.setdefault(number, {}).update(got[number])
        poe, nominal, consumed = sg300_cli.poe(a[SHOW["poe"]])
        self._poe, self._nominal, self._consumed = poe, nominal, consumed
        lldp = sg300_cli.lldp_neighbours(a[SHOW["lldp"]], ports)
        system = {}
        up = sg300_cli.uptime(a[SHOW["system"]]) or sg300_cli.uptime(a[SHOW["version"]])
        if up:
            system["uptime"] = up
        # The MAC the switch gives its neighbours goes out as service_mac (backend.py, `chassis`). Without it the
        # controller knows the switch only by DEVICE_MAC, and a neighbour that names the real MAC (the access
        # point's uplink, the Catalyst's LLDP entry for the port toward this switch) matches another device: the
        # access point is drawn under the Catalyst. A read that does not have the MAC keeps the last one.
        self.chassis = sg300_cli.chassis_mac(a[SHOW["system"]]) or self.chassis
        # The CPU load of `show cpu utilization`: the "five seconds" figure, in percent. The command is not
        # in the `needed` list, so a firmware that refuses it costs the figure and nothing else.
        cpu = sg300_cli.cpu_utilization(a[SHOW["cpu"]])
        if cpu is not None:
            system["cpu"] = str(cpu)
        # The spanning tree of each port is not needed: a firmware that refuses it costs the state of the ports.
        stp = sg300_cli.spanning_tree_detail(a.get(SHOW["stp"], ""))
        rows = port_table(ports, status, descriptions, macs, counters, poe, stp)
        return rows, system, lldp, {}

    def _per_port(self):
        """The per-port counters commands of the mapped ports, in the order of self.ports."""
        return [f"show interfaces counters {sg300_cli.port_name(number, long=True)}" for number in self.ports]

    def _map(self, status):
        """The port map of "auto", made once and logged so it can be checked."""
        if not self.ports:
            self.ports = sorted(status)
            log.info("sg300: UniFi ports 1 to %d are %s", len(self.ports),
                     ", ".join(sg300_cli.port_name(p) for p in self.ports))

    def read_config(self):
        wanted = [SHOW["running"], SHOW["vlans"], SHOW["status"], SHOW["lldp"], SHOW["poe"]]
        # The CDP table is not needed: the switch above speaks CDP, not LLDP, and it is how the uplink's
        # port is found. A firmware that refuses it costs the discovery of the uplink, and the guard says so.
        # The other three are not needed either: a firmware that refuses one costs the setting that is read from it, and
        # the agent then neither compares that setting nor writes it (`self._unread`).
        a = self._get(wanted + [SHOW["cdp"], SHOW["config"], SHOW["storm"], SHOW["stp"]], wanted)
        running = sg300_cli.running_config(a[SHOW["running"]])
        vlan_table = sg300_cli.vlans(a[SHOW["vlans"]])
        status = sg300_cli.interfaces_status(a[SHOW["status"]])
        self._map(status)
        self._raw = running
        self._modes = {number: port_mode(entry) for number, entry in running.ports.items()}
        # The PoE mode of each port: the running config writes `power inline auto` only when it is not the
        # default, so the config says nothing about the PoE of a port that supplies power. `show power inline`
        # says it of every port: the State column is "Auto" (the port may supply power) or "Never" (it may not).
        # The write path and the guard both need it, so it is read with the config.
        try:
            poe, _, _ = sg300_cli.poe(a[SHOW["poe"]])
        except sg300_cli.SwitchError as exc:
            log.info("sg300: %s: %s; the PoE mode of the ports is not known", self.host, exc)
            poe = {}
        self._poe_mode = {number: entry.get("enabled") for number, entry in poe.items()}
        self._read_more(a, running)
        # The PoE mode of a port goes into its own block of the running config, so the write path and the
        # guard read it from one place: the switch's own state.
        for number, entry in running.ports.items():
            if number in self._poe_mode:
                entry["poe"] = self._poe_mode[number]
        # The LLDP capabilities of each port's neighbour: the write path finds the access point's port from
        # them, so the guard follows the switch instead of naming a port number.
        self._lldp_caps = sg300_cli.lldp_capabilities(a[SHOW["lldp"]])
        # Whether the LLDP answer was an answer at all: a table (even an empty one) carries the capability
        # legend. A garbled or cut answer has none, and no neighbour found then means nothing.
        self._lldp_readable = bool(self._lldp_caps) or "legend" in a[SHOW["lldp"]].lower()
        # The ports the CDP neighbours are on: the switch above, which is the uplink. No access point speaks CDP.
        self._cdp_ports = set()
        for _dev, interface, _platform, _port_id in sg300_cli.cdp_rows(a.get(SHOW["cdp"], "")):
            number = sg300_cli.port_number(interface)
            if number is not None:
                self._cdp_ports.add(number)
        live = config(self.ports, running, vlan_table)
        self._live = live
        return live

    def _read_more(self, a, running):
        """The forced speed, the storm control and the spanning-tree settings of each port, from the switch's own tables,
        into the port's entry of the running config (where the write path and the comparison look for them).

        `self._unread` says which of the three the switch did not answer, in words: what cannot be read cannot be
        confirmed, so the agent leaves it alone (`fit`).
        """
        self._unread = set()
        link = sg300_cli.interfaces_configuration(a.get(SHOW["config"], ""))
        storm = sg300_cli.storm_control(a.get(SHOW["storm"], ""))
        stp = sg300_cli.spanning_tree_detail(a.get(SHOW["stp"], ""))
        for name, got in (("link", link), ("storm", storm), ("stp", stp)):
            if not got:
                self._unread.add(name)
        self._stp = stp
        for number, entry in running.ports.items():
            if number in link:
                forced = not link[number]["autoneg"]
                entry["autoneg"] = link[number]["autoneg"]
                entry["speed"] = link[number]["speed"] if forced else None
                entry["duplex"] = link[number]["duplex"] if forced else None
            s_ = storm.get(number)
            if s_ is not None:
                # None: the switch said something the agent does not know how to read
                entry["storm"] = (tuple((k, s_["admin_rate"]) for k in sorted(s_["kinds"]))
                                  if s_["enabled"] and s_["kinds"] else () if not s_["enabled"] else None)
            t = stp.get(number)
            if t is not None:
                entry["edge"] = t.get("configured")
                if t.get("bpduguard") is not None:
                    entry["bpduguard"] = t["bpduguard"]

    # --- write ------------------------------------------------------------------------------------------------------
    def fit(self, want, notes):
        """What the switch cannot do, replaced by what it does instead, each with a note.

        And what the controller says nothing about: the agent translates only the ports and the VLANs the
        controller names. A port the controller's config does not mention keeps the VLANs it carries, the mode
        it has and its name: a port that is not in the controller's config is not the agent's to change. This
        matters most on a switch that is in service: the controller's config of a switch it only partly manages
        would otherwise strip every port it does not name.
        """
        if want.igmp is not None:
            notes.append("IGMP snooping is not read on this switch; it is not compared")
        # The controller's own per-port settings the shared port shape does not carry: the forced speed and
        # duplex, the storm control, the port isolation and the PoE mode. They are read from the controller's
        # config here, because this is the first place the config is known (the plan is made from it).
        self._controller_extra = sg300_ctrl.parse(self._cfg or "", notes)
        named = self._named_ports()
        if named is not None:
            ports = {i: p for i, p in want.ports.items() if i in named}
            if len(ports) != len(want.ports):
                notes.append(f"the controller's config names {len(ports)} port(s) of {len(want.ports)}; "
                             f"the other ports are left as the switch runs them")
            want = want._replace(ports=ports)
        # A port the controller's config names, but gives no VLAN membership for, is a port that carries every
        # VLAN: that is what a UniFi port on the "All VLANs" profile means (the controller's own default
        # config says "every port a trunk of every network", docs/seed.md). The switch's own list of the VLANs
        # it carries is kept, so the port is not turned into an access port that carries one VLAN.
        named_membership = self._membership_ports()
        ports = {}
        for i, p in want.ports.items():
            have = (self._live.ports.get(i) if self._live is not None else None)
            if named_membership is None or i not in named_membership:
                if have is not None and not p.tagged:
                    p = p._replace(tagged=frozenset(have.tagged))
            ports[i] = p
        want = want._replace(ports=ports)
        vlans = self._named_vlans()
        if vlans is None:
            # The controller's config names no VLAN at all: the switch's VLANs are left alone, and none is made
            # or deleted. The switch's own list is what the config then holds, so the comparison says nothing
            # about the VLANs and the plan proposes no change to them.
            own = set(self._live.vlans) if self._live is not None else set()
            want = want._replace(vlans=frozenset(own))
        elif vlans != set(want.vlans or ()):
            notes.append(f"the controller's config names VLAN(s) {', '.join(str(v) for v in sorted(vlans))}; "
                         f"the other VLANs are left as the switch has them")
            want = want._replace(vlans=frozenset(vlans))
        return self._with_extra(want, notes)._replace(igmp=None)

    def _with_extra(self, want, notes):
        """The forced speed and the storm control of each port in the shared shape, so the comparison, the dry run
        and the read-back after a push see them; and what the switch could not be read for left out of all three.

        The controller's own keys (sg300_ctrl) are what is translated: one storm-control rate for the whole port in
        kbit/s, a forced speed of 10, 100 or 1000. A setting whose table the switch did not answer is neither
        compared nor written: the port keeps what it runs. Port isolation and IGMP snooping are not claimed (nothing
        of them was recorded on the switch to read back), so they are not translated either.
        """
        unread = getattr(self, "_unread", set())
        extra = {n: dict(more) for n, more in self._extra().items()}
        ports = {}
        for number, p in want.ports.items():
            more = extra.setdefault(number, {})
            have = self._live.ports.get(number) if self._live is not None else None
            if "link" in unread or have is None:
                p = p._replace(speed=have.speed if have else None)
                for key in ("speed", "duplex", "autoneg"):
                    more.pop(key, None)
            else:
                if more.get("autoneg") is False and more.get("speed") is not None:
                    held = have.speed[1] if have.speed else True
                    p = p._replace(speed=(more["speed"], more.get("duplex", held)))
                else:
                    p = p._replace(speed=None)
            if "storm" in unread or have is None or have.storm is None:
                p = p._replace(storm=have.storm if have else None)
                more.pop("storm", None)
            else:
                more["storm"] = more.get("storm", ())
                p = p._replace(storm=sg300_ctrl.storm_words(more["storm"]))
            if "stp" in unread and have is not None:
                p = p._replace(edge=have.edge, guard=have.guard)
            if more.pop("protected", False) or p.isolated:
                notes.append(f"port {number}: port isolation is not translated on this switch (nothing of it is read "
                             f"back); the port keeps the switch's setting")
            p = p._replace(isolated=False)
            ports[number] = p
        self._controller_extra = extra
        return want._replace(ports=ports)

    def _named_ports(self):
        """The ports the controller's config names, or None when it names no port at all."""
        numbers = set()
        for m in re.finditer(r"^\s*switch\.port\.(\d+)\.", self._cfg or "", re.M):
            numbers.add(int(m[1]))
        return numbers or None

    def _named_vlans(self):
        """The VLANs the controller's config names, or None when it names no VLAN at all."""
        # `switch.vlan.<N>.id=<VLAN>`: N is the controller's own index of the entry, the value is the VLAN id. This
        # used to add N (found on the real switch, 2026-12-28: VLANs 20/30/40 read as 2/3/4 and the plan proposed
        # deleting 20, 30 and 40 and creating 2, 3 and 4; the guard refused it).
        cfg = self._cfg or ""
        numbers = set()
        for m in re.finditer(r"^\s*switch\.vlan\.(\d+)\.id\s*=\s*(\d+)\s*$", cfg, re.M):
            if re.search(rf"^\s*switch\.vlan\.{m[1]}\.status\s*=\s*disabled\s*$", cfg, re.M):
                continue
            if 1 <= int(m[2]) <= 4094:
                numbers.add(int(m[2]))
        return numbers or None

    def _membership_ports(self):
        """The ports the controller's config gives a VLAN membership of its own, or None when it gives none.

        A port the controller names for a VLAN (`switch.vlan.N.port.M.mode=tagged`) is translated as the
        controller says it. A port it names no VLAN for is on the "All VLANs" profile: it carries every VLAN,
        and the switch's own list is kept. None means the controller's config names no VLAN membership at all,
        so every port it names carries every VLAN.
        """
        numbers = set()
        for m in re.finditer(r"^\s*switch\.vlan\.\d+\.port\.(\d+)\.mode\s*=", self._cfg or "", re.M):
            numbers.add(int(m[1]))
        if numbers:
            return numbers
        return None if self._named_vlans() is None else set()

    # --- the guard -------------------------------------------------------------------------------------------------
    def guard(self):
        """The guard of this switch: what a push must never touch.

        The management VLAN is the VLAN the switch's own address is on, read from the running config. The
        access point's port is the port whose LLDP neighbour says it is a wireless access point ("W" in the
        switch's own capability legend), read from `show lldp neighbors`. The uplink's port is the one the
        operator names (SG300_GUARD_PORTS) or the one whose LLDP neighbour is a switch.

        Nothing here is written down as a port number: the guard is read from the switch, so it follows the
        switch when the access point is moved to another port.
        """
        running = self._raw
        ap_ports, uplink_ports = set(), set(self.guard_membership)
        if running is not None:
            caps = self._lldp_caps
            ap_ports = {n for n, c in caps.items() if sg300_cli.is_access_point(c)}
            uplink_ports |= {n for n, c in caps.items()
                             if not sg300_cli.is_access_point(c) and ("B" in c or "R" in c)}
        uplink_ports |= set(self.guard_native)
        uplink_ports |= set(getattr(self, "_cdp_ports", ()))
        # A guard that cannot tell the access point's port from any other is not a guard. The operator's
        # SG300_GUARD_PORTS / SG300_GUARD_NATIVE answer for it; so does an LLDP table that was read.
        blind = ""
        if not (self.guard_membership or self.guard_native):
            if running is None or not getattr(self, "_lldp_readable", False):
                blind = ("the neighbours of the switch could not be read, so the access point's port and the "
                         "uplink are not known (read the LLDP table, or name the ports in SG300_GUARD_PORTS)")
            elif not uplink_ports:
                blind = ("no uplink was found (no CDP neighbour, and SG300_GUARD_PORTS and SG300_GUARD_NATIVE "
                         "are unset): name the uplink's port in SG300_GUARD_PORTS")
        guard = sg300_write.guard_from(running or sg300_cli.RunningConfig(), ap_ports, uplink_ports, blind)
        return guard._replace(write_ports=self.write_ports)

    def _reasons(self, plan):
        """What the plan would do that must not be done, in words."""
        return sg300_write.guard_reasons(self.guard(), plan.changes)

    def refused(self, want, live):
        """Why the push would not be sent, in words: the management path and the access point must stay.

        This is the hook the shared code calls on the dry run, and the only place the plan is made outside a
        push. So the plan is shown here too: the dry run tells the operator not only what would change, but
        the 300 series' own commands that would make it so. Nothing is sent.
        """
        plan = self._plan(want, live)
        for line in plan.preview():
            log.info("translator: %s", line)
        return self._reasons(plan)

    # --- the plan -------------------------------------------------------------------------------------------------
    def _plan(self, want, live):
        """What a push of `want` would change, and the commands that make it so. Nothing is sent."""
        return sg300_write.translate(want, live, self._raw, self._modes, self._extra())

    def _extra(self):
        """The per-port settings the shared port shape does not carry: speed, duplex, storm control, port
        isolation and PoE. They come from the controller's own config, which the backend reads."""
        return getattr(self, "_controller_extra", None) or {}

    # --- the push -------------------------------------------------------------------------------------------------
    def push(self, want, live):
        """Make the switch run `want`, and only save it when the change was confirmed.

        The order matters, and it is the whole safety design of this backend:

          1. the plan is made and shown: what changes, and the commands that make it so;
          2. the guard is asked: a plan that would touch the management VLAN, the agent's VLAN or the
             access point's port is refused whole, and nothing is sent;
          3. the watchdog is armed (`reload in <minutes>`): if the switch cuts the agent off and the agent
             cannot log back in, the switch reboots itself and comes back with the startup config, which
             was not touched, so the old working config is back;
          4. the commands are sent in ONE config session, and the first refusal stops everything: the
             session leaves config mode and the startup config is not written;
          5. the change is read back over a NEW connection;
          6. only then is the startup config written (`copy running-config startup-config`), and the
             watchdog is disarmed.

        A push that is not confirmed is undone with `copy startup-config running-config`, so the running
        config is the startup config again: the last state the switch booted from.
        """
        plan = self._plan(want, live)
        if not plan:
            log.info("translator: nothing to change on %s", self.host)
            return True
        for line in plan.preview():
            log.info("translator: %s", line)
        no = self._reasons(plan)
        if no:
            log.info("translator: REFUSED on %s: %s", self.host, "; ".join(no))
            return False
        # The drift: a change made by hand since the last push is not pushed over without the operator
        # saying so.
        drift = self._drift(live)
        if drift and not self.override:
            log.info("translator: DRIFT on %s: %s; nothing is sent (SG300_OVERRIDE=1 to push over it)",
                     self.host, "; ".join(d.words() for d in drift))
            return False
        if drift:
            log.info("translator: drift on %s is pushed over (SG300_OVERRIDE=1): %s", self.host,
                     "; ".join(d.words() for d in drift))
        log.info("translator: %s on %s, not saved until they are confirmed", plan.summary(), self.host)
        if not self.watchdog:
            # Every change this agent makes is undone by the switch itself unless the agent confirms it. With the
            # watchdog off nothing undoes a change that cuts the agent off, so nothing is sent.
            log.info("translator: REFUSED on %s: the rollback watchdog is off (SG300_ROLLBACK=0), so nothing is "
                     "sent; set SG300_ROLLBACK to a number of minutes", self.host)
            return False
        # The watchdog and the undo both go back to the STARTUP config: a hand change that was not saved would be
        # thrown away with them. Read both configs before anything is armed or sent.
        try:
            unsaved, own = self._unsaved()
        except NotSaved as exc:
            log.info("translator: REFUSED on %s: the running config and the startup config could not be compared "
                     "(%s), so nothing is sent", self.host, exc.reason)
            return False
        if own:
            log.info("translator: the running config of %s differs from the startup config in %d lines, all left by "
                     "this agent's own earlier pushes (SG300_SAVE=0): the push goes ahead", self.host, own)
        if unsaved:
            first = sorted({line.split()[0] for _, line in unsaved if line.split()})[:8]
            log.info("translator: REFUSED on %s: the running config is not saved: %d lines differ from the startup "
                     "config (first words: %s). A reload, which the watchdog and the undo both come down to, would "
                     "throw them away. Nothing was sent. Save it on the console (`write memory`) or undo it, and the "
                     "next push goes ahead", self.host, len(unsaved), ", ".join(first))
            return False
        armed = self._arm()
        if not armed:
            # The rollback is the only way back from a lock-out without a console, and `reload in` is
            # ASSUMED-SYNTAX on this firmware. A push without it is a push the operator did not agree to.
            log.info("translator: REFUSED on %s: the rollback watchdog could not be armed, so nothing is sent",
                     self.host)
            return False
        try:
            asyncio.run(self._send(plan.commands))
        except polled.ERRORS as exc:
            log.info("translator: %s did not take the change (%s); nothing was saved", self.host, exc)
            self._undo()
            self._disarm(armed)
            return None
        # Read the change back over a new connection.
        left = self._left(want)
        if left:
            log.info("translator: NOT CONFIRMED on %s (%s); the startup config was not written", self.host,
                     "; ".join(left))
            self._undo()
            self._disarm(armed)
            return False
        if self.save:
            self._save()
        self._disarm(armed)
        # What the switch runs now is what this agent left: the next push's saved-config check lets the agent's own
        # unsaved pushes through (SG300_SAVE=0) and stops at anything else that changed since.
        self._remember_running()
        self._record(plan, want, live)
        return True

    def _unsaved(self):
        """What blocks a push because the running config is not the startup config, as (lines, own).

        `lines` is the difference between the two configs as ('+'|'-', line) pairs. `own` is the number of differing
        lines that do NOT block because the running config is exactly the one this agent left after its last
        confirmed push: with SG300_SAVE=0 the agent's own pushes wait unsaved through the staged rollout, and a hand
        change is what the check is for. A change made by hand after the agent's last push gives another
        fingerprint, and then every differing line blocks.

        Read only, in one session. Raises NotSaved when either config cannot be read: with nothing to compare,
        nothing is known about what the watchdog or the undo would throw away, so the caller must not push.
        """
        seen = {}

        async def work(cli):
            seen["running"] = await cli.run("show running-config")
            seen["startup"] = await cli.run("show startup-config")

        try:
            asyncio.run(self._session(work))
        except polled.ERRORS as exc:
            raise NotSaved(f"the switch's configs could not be read ({type(exc).__name__})") from None
        lines = difference(seen["running"], seen["startup"])
        known = self._known_running()
        if lines and known and fingerprint(seen["running"]) == known:
            return [], len(lines)
        return lines, 0

    # --- the running config this agent left ----------------------------------------------------------------------
    def _running_file(self):
        return self.running_file

    def _known_running(self):
        """The fingerprint of the running config the agent left after its last confirmed push, or None."""
        try:
            with open(self._running_file()) as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    def _remember_running(self):
        """Write the fingerprint of what the switch runs now. When the switch cannot be read the old one is removed:
        the next push then needs a running config that is the saved one, which is the safe way round."""
        seen = {}

        async def work(cli):
            seen["running"] = await cli.run("show running-config")

        path = self._running_file()
        try:
            asyncio.run(self._session(work))
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                fh.write(fingerprint(seen["running"]) + "\n")
        except (OSError, ValueError, TimeoutError) as exc:      # CliError is a ValueError
            log.info("translator: the running config of %s could not be fingerprinted after the push (%s); the "
                     "next push needs a saved config", self.host, type(exc).__name__)
            try:
                os.remove(path)
            except OSError:
                pass

    def _left(self, want):
        """What the switch still does not do, read back over a new connection."""
        try:
            live = self.read_config()
        except polled.ERRORS as exc:
            return [f"the switch could not be read back ({exc})"]
        return [t for _, t, _ in portcfg.diff(want, live)]

    def _undo(self):
        """Put the startup config back into the running config.

        This is the revert point: the startup config is what the switch boots from, and it was not written,
        so it holds the settings the switch had before this push.
        """
        log.info("translator: putting the startup config back on %s", self.host)
        try:
            asyncio.run(self._exec(sg300_cli.config_undo()))
        except polled.ERRORS as exc:
            log.info("translator: %s did not take the undo (%s); the startup config is still the old one", self.host, exc)

    def _save(self):
        """Write the running config to the startup config, and answer the switch's own question."""
        log.info("translator: saving the startup config of %s", self.host)
        try:
            asyncio.run(self._save_session())
        except polled.ERRORS as exc:
            log.info("translator: %s did not save the startup config (%s); the change is in the running "                     "config only and disappears at the next reload", self.host, exc)

    async def _save_session(self):
        """`copy running-config startup-config`, with the switch's question answered.

        The 300 series asks "Destination filename [startup-config]?" and then "Overwrite file [startup-config]
        ?[Yes/press any key for no]". Both are answered: the name, then "y".
        """
        async with self.pins.ssh(self.host, self.port, username=self.user, password=self.password or None,
                                 client_keys=[], agent_path=None, connect_timeout=SSH_TIMEOUT,
                                 login_timeout=SSH_TIMEOUT, **LEGACY) as conn:
            async with conn.create_process(term_type="vt100", term_size=(200, 0), errors="replace") as proc:
                cli = Cli(proc, self.password, timeout=self.timeout, enable=self.enable_password)
                cli.user = self.user
                await cli.start()
                await cli.run("copy running-config startup-config", allow_write=True, ask="y")

    # --- the watchdog ----------------------------------------------------------------------------------------------
    def _arm(self):
        """Arm the watchdog: the switch reloads itself in `SG300_ROLLBACK` minutes if nothing disarms it.

        This is what makes a lock-out recoverable without a console: the startup config was not written, so
        a reload brings back the settings the switch had before the push, with the management address on it.

        `reload in <minutes>` is PROVEN-IN-LAB on firmware 1.4.11.4 (armed and cancelled on the real switch,
        2026-12-30; the reload itself was not run). When the switch refuses it, the push goes on
        without the watchdog and says so: the revert point is then the startup config alone, and a lock-out
        needs a console.
        """
        if not self.watchdog:
            return False
        try:
            asyncio.run(self._exec(sg300_cli.config_reload(self.rollback), ask="y"))
        except polled.ERRORS as exc:
            log.info("translator: %s did not take the watchdog (%s); a lock-out would need a console",
                     self.host, exc)
            return False
        log.info("translator: watchdog armed on %s: it reloads itself in %d minutes if nothing disarms it",
                 self.host, self.rollback)
        return True

    def _disarm(self, armed):
        """Take the watchdog back, when it was armed."""
        if not armed:
            return
        try:
            asyncio.run(self._exec(sg300_cli.config_reload_cancel(), ask="y"))
        except polled.ERRORS as exc:
            log.info("translator: %s did not take the watchdog off (%s); the switch will reload itself and "\
                     "come back with the startup config, which was not written", self.host, exc)
            return
        log.info("translator: watchdog off on %s", self.host)

    # --- the drift -------------------------------------------------------------------------------------------------
    def _drift(self, live):
        """What the switch runs that the agent's last applied state does not say."""
        applied = self._applied_config()
        if applied is None:
            return []
        return sg300_write.drift(live, applied)

    def _applied_config(self):
        """What the agent last applied, read from the state directory. None when it never applied anything."""
        try:
            with open(self.applied_file) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        ports = {}
        for key, value in (data.get("ports") or {}).items():
            ports[int(key)] = portcfg.Port(enabled=value.get("enabled", True), name=value.get("name"),
                                           native=value.get("native"), tagged=frozenset(value.get("tagged") or ()),
                                           edge=value.get("edge", "auto"), guard=value.get("guard", False),
                                           stp=value.get("stp", True), lag=value.get("lag"),
                                           loop=value.get("loop", False), odd="")
        return portcfg.Config(ports, frozenset(data.get("vlans") or ()), data.get("stp", True),
                               data.get("priority"), None)

    def _record(self, plan, want, live):
        """What the agent applied, written to the state directory: the drift is measured against it."""
        ports = {}
        for number, port in live.ports.items():
            ports[number] = {"enabled": port.enabled, "name": port.name, "native": port.native,
                             "tagged": sorted(port.tagged), "edge": port.edge, "guard": port.guard,
                             "stp": port.stp, "lag": port.lag, "loop": port.loop}
        # The ports the plan changed: what they are to be, not what the switch ran before the push.
        for change in plan.changes:
            if not change.where.startswith("port "):
                continue
            number = int(change.where.split()[1])
            entry = ports.setdefault(number, {"enabled": True, "name": None, "native": None,
                                              "tagged": [], "edge": "auto", "guard": False,
                                              "stp": True, "lag": None, "loop": False})
            if change.field == "shutdown":
                entry["enabled"] = not change.wanted
            elif change.field == "name":
                entry["name"] = change.wanted
            elif change.field == "native":
                entry["native"] = change.wanted
            elif change.field == "tagged":
                entry["tagged"] = sorted(change.wanted or ())
        data = {"ports": ports, "vlans": sorted(want.vlans or ()),
                "stp": want.stp, "priority": want.priority, "applied": int(time.time())}
        try:
            with open(os.open(self.applied_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                json.dump(data, fh)
        except OSError as exc:
            log.info("translator: cannot write the applied record of %s (%s); the drift cannot be measured",
                     self.host, exc)

    # --- the session -----------------------------------------------------------------------------------------------
    async def _send(self, commands, ask=None):
        """Send the commands in ONE config session, and stop at the first refusal.

        The 300 series refuses a command it does not know with a "%" line. The refusal is the signal to
        stop: the session leaves config mode (`exit`), the startup config is not written, and the push is
        reported as not taken. The commands after the refusal are not sent.

        `ask` is the answer to give when the switch asks a question.
        """
        await self._session(lambda cli: self._in_config(cli, commands, ask))

    async def _exec(self, commands, ask=None):
        """Send the commands at the EXEC prompt, outside the configuration mode.

        `reload`, `copy` and `write` are EXEC commands of the 300 series: in the configuration mode the
        switch refuses them with "% Invalid input detected". The watchdog (`reload in <minutes>`) and the
        revert point (`copy startup-config running-config`) are among them, so they are sent here.
        """
        await self._session(lambda cli: self._at_exec(cli, commands, ask))

    async def _session(self, work):
        """One session on the switch: the login, then what `work` does with it."""
        async with self.pins.ssh(self.host, self.port, username=self.user, password=self.password or None,
                                 client_keys=[], agent_path=None, connect_timeout=SSH_TIMEOUT,
                                 login_timeout=SSH_TIMEOUT, **LEGACY) as conn:
            async with conn.create_process(term_type="vt100", term_size=(200, 0), errors="replace") as proc:
                cli = Cli(proc, self.password, timeout=self.timeout, enable=self.enable_password)
                cli.user = self.user
                await cli.start()
                await work(cli)

    async def _in_config(self, cli, commands, ask):
        """The commands in the configuration mode, and the mode left again."""
        await cli.run("configure terminal", allow_write=True)
        try:
            for command in commands:
                await cli.run(command, allow_write=True, ask=ask)
        except CliError:
            # The switch refused a command: leave config mode and let it be.
            await cli.run("exit", allow_write=True)
            raise
        await cli.run("exit", allow_write=True)

    async def _at_exec(self, cli, commands, ask):
        """The commands at the EXEC prompt, where the switch's own questions are asked."""
        for command in commands:
            await cli.run(command, allow_write=True, ask=ask)

    # --- PoE -------------------------------------------------------------------------------------------------------
    def poe_ports(self):
        return {number: POE_8023AF for number in self._poe}

    def poe_budget(self):
        if self._nominal:
            return int(self._nominal)
        return self.poe_budget_watts

    def poe_status(self):
        """{port: what the switch says of the port's PoE}.

        The switch does not say what each port draws, only what the whole unit draws (`Consumed Power` of `show power
        inline`). The agent adds up the ports' watts into the controller's total, so that figure is shared among the
        ports that are powered, and the total is the switch's own. With one powered port the figure is exact; with
        more, each port's share is an estimate, which docs/sg300.md says.
        """
        powered = [number for number, state in self._poe.items() if state.get("powered")]
        share = self._consumed / len(powered) if self._consumed is not None and powered else None
        out = {}
        for number, state in self._poe.items():
            entry = dict(state)
            if share is not None and state.get("powered"):
                entry["poe_power"] = f"{share:.2f}"
            out[number] = entry
        return out

    def set_poe_mode(self, port, mode):
        """Set one PoE port's mode: "auto" lets the port supply power, "off" does not."""
        if not self.apply_enabled:
            log.info("PoE mode %s on port %d: not done (dry run)", mode, port)
            return False
        number = self._poe_port(port)
        if number is None:
            log.info("PoE mode %s on port %d: no PoE on that port", mode, port)
            return False
        commands = sg300_cli.config_poe(number, enabled=(mode != "off"))
        try:
            asyncio.run(self._send(commands))
        except polled.ERRORS as exc:
            log.info("PoE mode %s on port %d: the switch did not take it (%s)", mode, port, exc)
            return False
        self._poe[number]["enabled"] = mode != "off"
        log.info("PoE mode %s on port %d", mode, port)
        return True

    def _poe_port(self, port):
        """The switch's port number of a UniFi port number."""
        if self.ports and 1 <= port <= len(self.ports):
            return self.ports[port - 1]
        return None

    def power_cycle(self, port):
        """Cut a port's power for a moment and restore it.

        The 300 series has no command to power-cycle a port: PoE is turned off and on again with `power inline`.
        """
        number = self._poe_port(port)
        if number is None or not self.apply_enabled:
            log.info("power-cycle port %d: not done (dry run, or no such port)", port)
            return
        try:
            asyncio.run(self._send(sg300_cli.config_poe(number, enabled=False)))
            time.sleep(5)
            asyncio.run(self._send(sg300_cli.config_poe(number, enabled=True)))
        except polled.ERRORS as exc:
            log.info("power-cycle port %d: the switch did not take it (%s)", port, exc)
            return
        log.info("power-cycle port %d: the power was off for 5 s", port)

    # --- the controller's own messages -------------------------------------------------------------------------
    def cut_off(self):
        """Why the switch has no way to reach the controller although the agent reaches it, or None.

        This switch is managed IN BAND: the agent reaches it over the network, through the trunk to the
        switch above. So when that trunk's port is down, the agent cannot reach the switch either, and the
        controller would show the device as connected when the switch is in fact cut off. The agent then
        stops informing, as a real switch with its uplink unplugged would go silent.

        The uplink is the port `SG300_UPLINK` names; without it, the switch counts as cut off only when no
        port is up. Judged from the last port table, so a freshly started agent informs once.
        """
        rows = self._rows
        if not rows:
            return None
        if self.uplink:
            row = next((r for r in rows if r["port_idx"] == self.uplink), None)
            if row is not None and not row["up"]:
                return f"uplink port {self.uplink} (gi{self.uplink}) is down"
            return None
        if not any(r["up"] for r in rows):
            return "no port is up"
        return None

    def clear_counters(self, port):
        """Zero one port's counters, or every port's when port is None (the UI's Reset Stats).

        The 300 series' own `clear counters`, with its confirmation answered. The command is
        ASSUMED-SYNTAX on firmware 1.4.11.4 (Cisco's "300 Series Command Line Interface Guide", section
        "clear counters"): it was not measured on the switch.
        """
        number = None
        if port is not None:
            number = self._poe_port(port)
            if number is None:
                log.info("clear counters %s: no such port", port)
                return
        try:
            asyncio.run(self._exec(sg300_cli.config_clear_counters(number), ask="\r"))
        except polled.ERRORS as exc:
            log.info("clear counters %s: the switch did not take it (%s)",
                     number if number is not None else "(all)", exc)
            return
        log.info("clear counters: the counters of %s are zeroed", f"port {number}" if number else "every port")

    def port_recovery(self, port):
        """Re-enable a port the switch disabled itself (BPDU guard, loop protection).

        The 300 series holds a port in errdisable, and its own recovery is a TIMER over the whole switch
        (`errdisable recovery cause` / `errdisable recovery interval`), not a per-port command: there is no
        per-port re-enable to send. A `no shutdown` on an err-disabled port does not clear the errdisable
        state on this family of switches. So the agent does not pretend it can re-enable the port, and says
        so: the operator recovers the switch with its own recovery interval, or from the console.
        """
        number = self._poe_port(port)
        log.info("port-recovery port %d: this switch recovers an err-disabled port with its own timer "
                 "(errdisable recovery), not with a per-port command; nothing sent", number if number else port)

    def reboot(self, reply):
        """The controller's Restart. True when the switch is reloading.

        The 300 series' own `reload`, which asks "Do you want to continue? (y/n) [Y]" and then reloads. It is
        off unless `SG300_ALLOW_RELOAD=1`, and the running config is NOT saved first: the switch comes back
        with the startup config, and the drift check then pushes the controller's config again.
        """
        if not self.allow_reload:
            log.info("restart (%s) requested: not reloading %s; SG300_ALLOW_RELOAD=1 allows it",
                     reply.get("reboot_type"), self.host)
            return False
        try:
            asyncio.run(self._exec(["reload"], ask="y"))
        except polled.ERRORS as exc:
            log.info("restart: the switch did not take the reload (%s)", exc)
            return False
        log.info("restart: %s is reloading (the running config was not saved)", self.host)
        return True


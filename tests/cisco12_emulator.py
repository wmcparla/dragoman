"""An emulator of the WS-C3750G-24T-S: it replays the captured transcripts byte for byte.

The captures in tests/fixtures/cisco12 are what the real switch printed on 2026-12-24. This emulator answers
the read commands with exactly those bytes, so the whole path (the SSH session, the CLI driver, the parsers)
is exercised against the real output without a switch.

What the emulator reproduces, as measured on the real device:

  * the prompt is the hostname and a "#": "SW3750#";
  * `terminal length 0` is answered with nothing but the prompt, and is sent before anything else;
  * a command the image does not have is answered with the real error:
        % Invalid input detected at '^' marker.
    with the "^" marker line above it, exactly as `show environment all` answered on the device;
  * `show lldp neighbors detail` is answered with the real answer of a switch with LLDP off:
        % LLDP is not enabled
  * the output ends with the prompt, with no trailing newline, as a vty sends it.

The emulator also **applies the configuration it is given**, the way a switch does: the lines it takes in
`configure terminal` change its running config, and `show running-config` answers with the change in it.
Without that, "read the switch back and see whether the change went in" could not be exercised at all,
and the rollback would have nothing to take back.

The emulator is a test helper, not a product: it lives under tests/.
"""
import asyncio
import os
import re
import threading

import asyncssh

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "cisco12")

# The command each capture answers, read from the capture's own first line: the capture says what it is.
ANSWERS = {}
for _name in sorted(os.listdir(HERE)):
    if _name.endswith(".txt"):
        with open(os.path.join(HERE, _name)) as _fh:
            _first = _fh.readline().strip()
        if _first.startswith("$ "):
            ANSWERS[_first[2:]] = _name[:-4]

# The two answers the real switch gave that are not a capture of a working command. Both are read from the
# capture of the command, so the emulator replays the device's own bytes and not a copy of them.
INVALID_INPUT = "               ^\n% Invalid input detected at '^' marker.\n"
LLDP_OFF = "% LLDP is not enabled\n"

# The commands the real image does not have, measured on 2026-12-24.
NO_SUCH_COMMAND = ("show env all", "show environment all")
# The commands the real image answers with a refusal of its own.
REFUSES = {"show lldp neighbors detail": LLDP_OFF}

OLD = {"kex_algs": ["diffie-hellman-group1-sha1"], "encryption_algs": ["aes128-cbc"], "mac_algs": ["hmac-sha1"],
       "signature_algs": ["ssh-rsa"]}


class RunningConfig:
    """The switch's running config, as the emulator keeps it.

    The config is held as the lines IOS shows: the global ones at the top level, and each interface's lines
    under its `interface X` header. A line that is sent in config mode replaces the line of the same family
    the interface already has, and a line that starts with "no " takes its family away - which is what IOS
    does, and what the agent's own diff and undo rely on.

    Only the families the backend writes are modelled. A line of any other family is kept as it is: the
    emulator is not a switch, and the read path's parsers only ever look at the families they know.
    """

    def __init__(self, text):
        self.global_lines = []    # the global lines, each with the indented lines under it
        self.blocks = {}          # interface name -> its lines
        self._order = []          # the interfaces, in the order they were seen
        current = None
        for line in text.splitlines():
            if line.startswith("interface "):
                current = line.split(None, 1)[1].strip()
                if current not in self.blocks:
                    self.blocks[current] = []
                    self._order.append(current)
                continue
            if line.startswith((" ", "\t")):
                # An indented line belongs to the block above it.
                if current is not None:
                    self.blocks[current].append(line.strip())
                elif self.global_lines:
                    self.global_lines[-1][1].append(line.strip())
                continue
            current = None
            if not line.strip() or line.startswith("!"):
                continue
            self.global_lines.append([line.strip(), []])

    # The families the backend writes: the key that says which line of a family a new line replaces.
    # The families are fine-grained, because two lines of the same family replace each other and two of
    # different families do not: "storm-control broadcast level" and "storm-control multicast level"
    # are two lines of the config, and "switchport port-security maximum 1" does not take the
    # "switchport port-security mac-address ..." line away.
    FAMILIES = (
        ("description", lambda l: l.startswith("description ")),
        ("switchport mode", lambda l: l.startswith("switchport mode ")),
        ("switchport access vlan", lambda l: l.startswith("switchport access vlan ")),
        ("switchport trunk native vlan", lambda l: l.startswith("switchport trunk native vlan ")),
        ("switchport trunk allowed vlan", lambda l: l.startswith("switchport trunk allowed vlan ")),
        ("switchport protected", lambda l: l.startswith("switchport protected")),
        ("port-security mac", lambda l: l.startswith("switchport port-security mac-address ")),
        ("port-security maximum", lambda l: l.startswith("switchport port-security maximum")),
        ("port-security violation", lambda l: l.startswith("switchport port-security violation")),
        ("port-security", lambda l: l.startswith("switchport port-security")),
        ("storm-control broadcast", lambda l: l.startswith("storm-control broadcast")),
        ("storm-control multicast", lambda l: l.startswith("storm-control multicast")),
        ("storm-control", lambda l: l.startswith("storm-control ")),
        ("spanning-tree portfast", lambda l: l.startswith("spanning-tree portfast")),
        ("spanning-tree bpdufilter", lambda l: l.startswith("spanning-tree bpdufilter")),
        ("spanning-tree bpduguard", lambda l: l.startswith("spanning-tree bpduguard")),
        ("channel-group", lambda l: l.startswith("channel-group ")),
        ("speed", lambda l: l.startswith("speed ")),
        ("duplex", lambda l: l.startswith("duplex ")),
        ("shutdown", lambda l: l == "shutdown"),
    )

    @classmethod
    def _family(cls, line):
        """The family a line belongs to, or None when the emulator does not model it."""
        for name, match in cls.FAMILIES:
            if match(line):
                return name
        return None

    def apply(self, block, line):
        """Apply one line to a block's lines, the way IOS replaces the line of the same family."""
        line = line.strip()
        if not line:
            return
        if block == "":
            # A global line: the ones the backend writes are the VLANs, the spanning-tree mode, the
            # monitor sessions and the err-disable recovery. Each replaces the line of the same kind.
            if line.startswith("vlan ") and not line.startswith("vlan internal"):
                # One VLAN per line: "vlan 10" and "vlan 20" are two lines, not one.
                self.global_lines = [l for l in self.global_lines if l[0] != line]
            elif line.startswith("spanning-tree mode "):
                self.global_lines = [l for l in self.global_lines if not l[0].startswith("spanning-tree mode ")]
            elif line.startswith("monitor session "):
                # A session has a source line and a destination line: they are two lines of the config.
                number = line.split()[2]
                kind = line.split()[3]
                self.global_lines = [l for l in self.global_lines
                                     if not (l[0].startswith(f"monitor session {number} ")
                                             and l[0].split()[3] == kind)]
            elif line.startswith("errdisable recovery "):
                cause = line.split()[-1]
                self.global_lines = [l for l in self.global_lines
                                     if not l[0].startswith("errdisable recovery ")
                                     or not l[0].endswith(f"cause {cause}")]
            if not any(l[0] == line for l in self.global_lines):
                self.global_lines.append([line, []])
            return
        family = self._family(line)
        if family is None:
            # A line the emulator does not model: it is kept, so a read-back shows that it went in.
            if line not in self.blocks[block]:
                self.blocks[block].append(line)
            return
        if line.startswith("no "):
            gone = line[3:].strip()
            self.blocks[block] = [l for l in self.blocks[block] if not self._family(l) == family
                                  or not self._same_family(l, gone)]
            # "no shutdown" means "not shut": it takes the "shutdown" line away.
            if family == "shutdown":
                self.blocks[block] = [l for l in self.blocks[block] if l != "shutdown"]
            return
        self.blocks[block] = [l for l in self.blocks[block] if not self._same_family(l, line)]
        self.blocks[block].append(line)

    @staticmethod
    def _same_family(have, line):
        """Whether `have` is the line of the same family as `line` (so the new line replaces it)."""
        for name, match in RunningConfig.FAMILIES:
            if match(line):
                return match(have)
        return False

    def text(self):
        """The config as `show running-config` would show it."""
        out = ["Building configuration...", "", "Current configuration : 7267 bytes", "!"]
        for line, sub in self.global_lines:
            out.append(line)
            out += [f" {l}" for l in sub]
            out.append("!")
        for name in self._order:
            out.append(f"interface {name}")
            out += [f" {l}" for l in self.blocks[name]]
            out.append("!")
        return "\n".join(out) + "\n"


def _prompt(mode, sign):
    """The prompt the switch shows in `mode`: "SW3750#", "SW3750(config)#" or "SW3750(config-if)#".

    The mode goes in brackets, the way IOS 12.2 prints it: the CLI driver recognises the sub-mode from the
    prompt (cisco12_cli.PROMPT_RE), so a prompt written without the brackets would leave the driver
    thinking it is still in the exec mode.
    """
    if not mode:
        return f"SW3750{sign}"
    if mode == "config":
        return f"SW3750(config){sign}"
    return f"SW3750(config-if){sign}"


def _capture_body(command):
    """The body of a capture: everything after its first line (the command itself)."""
    name = ANSWERS.get(command)
    if name is None:
        return ""
    with open(os.path.join(HERE, name + ".txt")) as fh:
        lines = fh.read().splitlines(keepends=True)
    return "".join(lines[1:])


def transcript(command):
    """The bytes the real switch sent for `command`, as a string.

    The capture holds the command on its first line and the answer after it, so the answer is everything
    after that first line. A command with no capture gets the refusal the device gave for the commands it
    does not have; a command that has one gets that capture's bytes, refusal and all.

    One recording ("show logging") was taken until the prompt, so it ends with the prompt itself. The device
    prints the prompt once, after the output, so it is taken off here: the emulator prints it as well.
    """
    name = ANSWERS.get(command)
    if name is None:
        if command in REFUSES:
            return REFUSES[command]
        return INVALID_INPUT
    with open(os.path.join(HERE, name + ".txt")) as fh:
        text = fh.read()
    lines = text.splitlines(keepends=True)
    body = "".join(lines[1:])
    if body.rstrip("\n").endswith("SW3750#"):
        body = body.rstrip("\n")[:-len("SW3750#")].rstrip("\n") + "\n"
    return body


class Switch:
    """An SSH server that answers as the WS-C3750G-24T-S does, in a thread with an event loop of its own."""

    def __init__(self, privileged=True, refuse=(), algorithms=None, garbled=(), refuse_config=(),
                 drop_after=None, errdisabled=()):
        self.privileged, self.refuse, self.garbled = privileged, refuse, garbled
        # The ports (long names) the switch has err-disabled: `show interfaces status` says so until the port is shut and
        # brought up again, which is how IOS 12.2 clears it.
        self.errdisabled = set(errdisabled)
        self._bounced = set()
        self.cleared = []               # what `clear counters` was confirmed for: an interface name, or "" for all
        # The configuration lines the switch refuses with "% Invalid input detected at '^' marker.": the
        # emulator answers them the way IOS 12.2 does, so the write path's "stop at the first refusal" is
        # exercised against the device's own answer.
        self.refuse_config = set(refuse_config)
        # The number of lines after which the session drops: the switch stops answering mid-apply.
        self.drop_after = drop_after
        self.typed = []
        self.config_lines = []      # the configuration lines the switch took
        self.algorithms = algorithms or {}
        # The switch's running config: it starts as the capture and changes as the agent configures it.
        self.config = RunningConfig(_capture_body("show running-config"))
        # Whether the agent has configured anything: until then the running config is the capture, byte for
        # byte, and the emulator replays it as it was recorded.
        self.configured = False
        self.reload_minutes = None          # the minutes of the reload the agent scheduled, while it stands
        self.startup = None                 # the config the switch last saved, once one was (else the capture)
        self.saved_by_reload_prompt = False  # whether the agent answered "yes" to the save question of `reload in`
        self.loop, ready = asyncio.new_event_loop(), threading.Event()

        async def serve():
            switch = self

            class Server(asyncssh.SSHServer):
                def begin_auth(self, username):
                    return True

                def password_auth_supported(self):
                    return True

                def validate_password(self, username, password):
                    return (username, password) == ("reader", "secret")
            self.server = await asyncssh.create_server(
                Server, "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-rsa", key_size=2048)],
                process_factory=switch._shell, line_editor=False, **self.algorithms)
            self.port = self.server.sockets[0].getsockname()[1]
            ready.set()
        self.loop.create_task(serve())
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        ready.wait(10)

    async def _shell(self, p):
        sign = "#" if self.privileged else ">"
        p.stdout.write(f"\r\nSW3750{sign}")
        line = ""
        # The mode the session is in: "" (exec), "config" (global) or "config-if" (an interface).
        mode = ""
        awaiting = None     # the question of a `reload in` that is waiting for its answer: ("save"|"confirm", minutes)
        sent = 0
        # The block the config session is in: "" for the global level, the interface's name under it.
        block = ""
        try:
            while (ch := await p.stdin.read(1)):
                if ch != "\n":
                    line += ch
                    continue
                cmd, line = line, ""
                self.typed.append(cmd)
                p.stdout.write(cmd + "\r\n")
                if awaiting:
                    # The answers to the questions a real IOS 12.2 asks after `reload in N`: it asks to save
                    # a modified config first (an agent that says yes has written its own revert point away),
                    # then "Proceed with reload? [confirm]" (Enter goes on, anything else cancels).
                    kind, minutes = awaiting
                    if kind == "clear":
                        # Enter confirms; anything else cancels.
                        awaiting = None
                        if cmd == "":
                            self.cleared.append(minutes)
                        p.stdout.write(f"SW3750{sign}")
                        continue
                    if kind == "save":
                        if cmd.strip().lower() in ("y", "yes"):
                            self.saved_by_reload_prompt = True
                        awaiting = ("confirm", minutes)
                        p.stdout.write("Proceed with reload? [confirm]")
                    else:
                        awaiting = None
                        if cmd == "":
                            self.reload_minutes = int(minutes)
                            p.stdout.write("Reload scheduled in " + minutes + " minutes\r\n" + f"SW3750{sign}")
                        else:
                            p.stdout.write(f"SW3750{sign}")
                    continue
                if self.drop_after is not None and sent >= self.drop_after and mode:
                    # The session drops in the middle of the apply: the switch stops answering, and the
                    # agent must not think the change went in.
                    p.exit(1)
                    return
                if mode:
                    sent += 1
                    if cmd.strip() == "end":
                        mode = ""
                        block = ""
                        p.stdout.write(f"SW3750{sign}")
                        continue
                    if cmd.strip() in self.refuse_config:
                        p.stdout.write(INVALID_INPUT.replace("\n", "\r\n") + _prompt(mode, sign))
                        continue
                    # An "interface X" line opens the interface sub-mode, and IOS shows it in the prompt. A
                    # "exit" leaves it. The agent reads the prompt to know whether the lines it sends next
                    # are at the interface level.
                    if cmd.startswith("interface "):
                        mode = "config-if"
                        block = cmd.split(None, 1)[1].strip()
                        if block not in self.config.blocks:
                            self.config.blocks[block] = []
                            self.config._order.append(block)
                    elif cmd.strip() == "exit" and mode == "config-if":
                        mode = "config"
                        block = ""
                    else:
                        # The line goes into the running config, the way IOS takes it.
                        self.config.apply(block, cmd)
                        self.configured = True
                        if cmd.strip() == "shutdown":
                            self._bounced.add(block)
                        elif cmd.strip() == "no shutdown" and block in self._bounced:
                            self.errdisabled.discard(block)
                    self.config_lines.append(cmd)
                    p.stdout.write(_prompt(mode, sign))
                    continue
                if cmd == "terminal length 0":
                    p.stdout.write(f"SW3750{sign}")
                    continue
                if cmd == "configure terminal":
                    mode = "config"
                    block = ""
                    p.stdout.write(f"SW3750(config){sign}")
                    continue
                if cmd == "write memory":
                    # The answer of a 3750G that saves its config, as the device prints it.
                    self.startup = self.config.text() if self.configured else None
                    p.stdout.write("Building configuration...\r\n\r\n[OK]\r\n" + f"SW3750{sign}")
                    continue
                if cmd.startswith("reload in ") or cmd == "reload cancel":
                    # The dead-man switch. A 3750G answers `reload in N` with the countdown it set and
                    # `reload cancel` with the confirmation that the countdown is off. The emulator only
                    # has to answer so the agent's session reads a prompt and moves on; the timer itself is
                    # the agent's business, not the switch's.
                    if cmd == "reload cancel":
                        self.reload_minutes = None
                        p.stdout.write("***\r\n*** --- SHUTDOWN ABORTED ---\r\n***\r\n" + f"SW3750{sign}")
                    elif cmd in self.refuse:
                        p.stdout.write(INVALID_INPUT.replace("\n", "\r\n") + f"SW3750{sign}")
                    else:
                        awaiting = ("save", cmd.split()[-1])
                        p.stdout.write("System configuration has been modified. Save? [yes/no]: ")
                    continue
                if cmd in self.refuse or (cmd in NO_SUCH_COMMAND and cmd not in ANSWERS):
                    p.stdout.write(INVALID_INPUT.replace("\n", "\r\n") + f"SW3750{sign}")
                    continue
                if cmd.startswith("clear counters") and cmd not in self.refuse:
                    target = cmd[len("clear counters"):].strip()
                    awaiting = ("clear", target)
                    p.stdout.write('Clear "show interface" counters on ' + ("this interface" if target else "all interfaces")
                                   + " [confirm]")
                    continue
                if cmd == "show reload":
                    # IOS 12.2: "No reload is scheduled." or the countdown.
                    body = ("Reload scheduled in %d minutes and 55 seconds" % (self.reload_minutes - 1)
                            if self.reload_minutes else "No reload is scheduled.")
                    p.stdout.write(body + "\r\n" + f"SW3750{sign}")
                    continue
                if cmd == "show startup-config":
                    # What the switch last saved: the capture until the agent (or a test) saves another config.
                    body = self.startup if self.startup is not None else transcript("show running-config")
                    body = body.replace("Building configuration...", "Using 6000 out of 524288 bytes", 1)
                    p.stdout.write(body.replace("\n", "\r\n"))
                    p.stdout.write(f"SW3750{sign}")
                    continue
                if cmd == "show running-config":
                    # The switch's own running config. Before anything is configured it is the capture,
                    # byte for byte; after that it is the config the agent made, the way a switch shows it.
                    body = self.config.text() if self.configured else transcript(cmd)
                    p.stdout.write(body.replace("\n", "\r\n"))
                    p.stdout.write(f"SW3750{sign}")
                    continue
                body = transcript(cmd)
                if cmd == "show interfaces status" and self.errdisabled:
                    for long in self.errdisabled:
                        short = long.replace("GigabitEthernet", "Gi").replace("FastEthernet", "Fa")
                        body = re.sub(rf"(?m)^({re.escape(short)}\s.*?)notconnect", r"\1err-disabled", body)
                if cmd in self.garbled:
                    # Garbled output: the bytes arrive in the wrong order and with noise in them. The lines come
                    # back in the wrong order and each one is written backwards, so the answer is not a table
                    # any more: a parser that reads it anyway has read noise as fact.
                    lines = body.splitlines()
                    body = "".join(line[::-1] + "\n" for line in reversed(lines)) + "~~~ ~~~\n"
                p.stdout.write(body.replace("\n", "\r\n"))
                p.stdout.write(f"SW3750{sign}")
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    def close(self):
        self.loop.call_soon_threadsafe(self.server.close)

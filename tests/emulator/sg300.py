"""An SG300 that answers as Cisco's 300 series does, so the backend can be tested with no switch (docs/testing.md).

The emulator is a small SSH server whose answers come from the recorded files in tests/fixtures/sg300/. Those
files are the real output of a Cisco SG300-10PP on firmware 1.4.11.4, taken on 2026-12-24 and redacted
(tools/sg300-captures.py masks the client MAC addresses). It behaves like the switch in the ways that matter
to the backend:

  * it asks for the user name and the password inside the session (the SSH login itself is "none"), and only
    then gives a "#" prompt
  * it prints the recorded transcript of a `show` command byte for byte, and refuses the commands it does not
    know with the switch's own "% Invalid input detected at '^' marker."
  * it prints syslog lines into the session at any moment, the way the real switch does
  * it writes a change into its running config when the backend sends a configuring command, so the read-back
    after a push sees the change (or, when `broken` is set, does not)
  * it answers `copy running-config startup-config` and `copy startup-config running-config`

It is used by tests/test_sg300.py; the same file can be run by hand:

    python3 -m tests.emulator.sg300          # starts a server and prints its port

The write path needs more of the switch than the read path does, and the emulator has it:

  * a config mode with its own prompts: `(config)`, `(config-if)`, `(config-vlan)`, `(config-vlan-db)`
  * the switch's own refusal: "% Invalid input detected at '^' marker." for a command it does not know,
    and the measured "% Wrong number of parameters..." and "% Unrecognized command"
  * `write memory` and `copy running-config startup-config`, which ask "Overwrite file [startup-config] ?"
    and wait for the answer
  * a session that drops in the middle of a push (`drop_after=`), which is what a switch that cut the
    agent off looks like
"""

import asyncio
import os
import re
import threading

import asyncssh

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "..", "fixtures", "sg300")

# The answers of the switch, by the command that asks for them. Every read command the backend sends is here.
ANSWERS = {
    "show interfaces status": "interfaces-status.txt",
    "show interfaces configuration": "interfaces-configuration.txt",
    "show interfaces counters": "interfaces-counters.txt",
    "show interfaces counters gigabitethernet 2": "interfaces-counters-gi2.txt",
    "show interfaces switchport gi1": "interfaces-switchport-gi1.txt",
    "show interfaces switchport gi2": "interfaces-switchport-gi2.txt",
    "show interfaces switchport gi10": "interfaces-switchport-gi10.txt",
    "show interfaces port-channel": "interfaces-port-channel.txt",
    "show vlan": "vlan.txt",
    "show power inline": "power-inline.txt",
    "show power inline gigabitethernet 2": "power-inline-gi2.txt",
    "show mac address-table": "mac-address-table.txt",
    "show cdp neighbors": "cdp-neighbors.txt",
    "show lldp neighbors": "lldp-neighbors.txt",
    "show system": "system.txt",
    "show version": "version.txt",
    "show inventory": "inventory.txt",
    "show cpu utilization": "cpu-utilization.txt",
    "show clock": "clock.txt",
    "show spanning-tree": "spanning-tree.txt",
    "show spanning-tree detail": "spanning-tree-detail.txt",
    "show errdisable interfaces": "errdisable-interfaces.txt",
    "show storm-control": "storm-control.txt",
    "show port security": "port-security.txt",
    "show ip interface": "ip-interface.txt",
    "show ip route": "ip-route.txt",
    "show snmp": "snmp.txt",
    "show bridge multicast-address-table": "bridge-multicast-address-table.txt",
    "show logging": "logging.txt",
    "show running-config": "running-config.txt",
    "terminal datadump": None,
    "copy running-config startup-config": None,
    "copy startup-config running-config": None,
}

# The commands the firmware refuses, with the answer the real switch gives. These are the measured gaps:
# `show lldp neighbors detail` takes no parameters on this firmware and `show memory statistics` does not
# exist at all.
REFUSED = {
    "show lldp neighbors detail": "% Wrong number of parameters or invalid range, size or characters entered",
    "show memory statistics": "% Unrecognized command",
}

# The refusal of a command the switch does not know. The emulator answers it the way the firmware does.
INVALID = "% Invalid input detected at '^' marker."

# The commands the switch refuses when it is asked something it cannot do. The value is the answer it
# gives. `write memory` is here because its own answer is a question, not a refusal.
ASKED = {
    "write memory": "Overwrite file [startup-config] ?[Yes/press any key for no]....",
    "copy running-config startup-config": "Destination filename [startup-config]?",
}

# The question the switch asks about a reload: read off the real SG300-10PP (firmware 1.4.11.4, 2026-12-30). It asks
# it before it arms the watchdog, the default is N, and the agent answers "Y".
RELOAD_ASKED = ("This command will reset the whole system and disconnect your current session. Reload is scheduled "
                "for 00:41:04 EST(UTC-5) Wed Dec 30 2026 (in {minutes} minutes). Do you want to continue ?  (Y/N)[N]")

# The prompt of the switch: its host name and the sign of the level.
PROMPT = "switch000007"

# The syslog lines the real switch prints into the session, taken from the capture of `show logging`: the
# switch prints them behind the prompt at any moment, without redrawing the prompt.
SYSLOG = [
    "24-Dec-2026 10:48:44 :%AAA-I-CONNECT: User CLI session for user dragoman over ssh , "
    "source 192.0.2.6 destination  192.0.2.10 ACCEPTED",
    "24-Dec-2026 08:11:18 :%SECURITYSUITE-I-SECSYNBLOCKED: 08:11:18 24-Dec-2026:",
]


def fixture(name):
    """The recorded transcript of a command, without the `$ command` line the capture starts with."""
    with open(os.path.join(FIXTURES, name)) as fh:
        text = fh.read()
    if text.startswith("$ "):
        text = text.split("\n", 1)[1] if "\n" in text else ""
    return text


def _port_counters(table, number):
    """One port's rows of the recorded table of all the ports, as the switch's own per-port answer.

    The table of `show interfaces counters` has four blocks: the ports' in and out counters, then the PoE
    channels' in and out counters. The wanted port's row is taken out of the first two blocks, and the
    heading of each of them is kept, so the answer has the shape the switch's own per-port answer has
    (see the capture of `show interfaces counters gigabitethernet 2`). The PoE channels' tables are left
    out: they are the switch's own internal power ports.
    """
    wanted = f"gi{number}"
    out = []
    for direction in ("In", "Out"):
        head = re.search(rf"^\s*Port\s+{direction}UcastPkts.*$", table, re.M)
        if not head:
            continue
        lines = table[head.end():].split("\n")
        out.append(head.group(0))
        # The dashed rule under the heading: the switch prints it, and the parser steps over it. It is the
        # line that follows the heading in the recorded table.
        rule = next((line for line in lines if line.strip()), "")
        if re.fullmatch(r"[\s-]+", rule):
            out.append(rule)
        for index, line in enumerate(lines):
            if re.match(r"^\s*Ch\s+(In|Out)UcastPkts", line):     # the PoE channels' tables
                break
            if not re.match(rf"^\s*{wanted}\s", line):
                continue
            out.append(line)
            # The octets may be wrapped onto the next line: that line holds the rest of the number.
            if index + 1 < len(lines) and re.fullmatch(r"\s+\d+\s*", lines[index + 1]):
                out.append(lines[index + 1])
            break
    # The switch ends its answer with a newline, so the prompt that follows is on a line of its own.
    return "\n".join(out) + "\n"


class Sg300:
    """The emulator. `broken` makes the switch ignore the changes the backend sends, so the read-back after a
    push fails and the agent must put the old settings back."""

    def __init__(self, privileged=True, enable=None, broken=False, algorithms=None, syslog=False,
                 user="reader", password="***", garble=None, drop_after=None, refuse=(), silent=()):
        self.privileged, self.enable, self.broken = privileged, enable, broken
        self.algorithms = algorithms or {}
        self.syslog = syslog            # whether the switch prints syslog lines into the session
        self.user, self.password = user, password
        # The commands whose answer is broken: {command: the text the switch sends instead}. A garbled answer
        # is how a switch that is busy, or a link that breaks mid-output, looks to the agent.
        self.garble = garble or {}
        # The commands the switch refuses with its own "%" answer, whatever the switch would otherwise do:
        # {command: the refusal}. This is how a firmware without a command behaves.
        self.refuse = dict(refuse or {})
        # The commands the switch takes and never answers: the agent waits for a prompt that does not come.
        # This is how a switch that has stopped answering looks to the agent, and the agent has to give up
        # rather than wait forever.
        self.silent = set(silent or ())
        # The command after which the session drops, as the switch that cut the agent off behaves. None: the
        # session never drops.
        self.drop_after = drop_after
        self.typed = []                 # every command the backend sent, in order
        self.sessions = 0               # how many times it logged in
        # The mode of the session at the moment each command was sent, in the same order as `typed`.
        # The 300 series refuses its EXEC commands (`copy`, `reload`) in the configuration mode, so a test
        # has to know in which mode a command was sent: this is where the switch looked when it took it.
        self.modes = []
        self.saved = False              # whether the startup config was written
        self.running = fixture("running-config.txt")
        self.startup = fixture("running-config.txt")
        self.reloads = []               # every `reload in <minutes>` the backend armed
        # The port the session is in: the block of the running config the configuring commands change.
        self._interface = None
        self.loop, ready = asyncio.new_event_loop(), threading.Event()

        async def serve():
            switch = self

            class Server(asyncssh.SSHServer):
                def begin_auth(self, username):
                    # The real switch takes the SSH login as "none" and asks for the user name and the
                    # password inside the session, so the SSH layer takes anything: False means no
                    # authentication is required and the session opens straight away.
                    return False

                def password_auth_supported(self):
                    return False

                def validate_password(self, username, password):
                    return False

            self.server = await asyncssh.create_server(
                Server, "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-rsa", key_size=2048)],
                process_factory=switch._shell, line_editor=False, **self.algorithms)
            self.port = self.server.sockets[0].getsockname()[1]
            ready.set()

        self.loop.create_task(serve())
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        ready.wait(10)

    async def _shell(self, p):
        # The prompt of the session, the way the 300 series writes it: the host name, then the sign of the
        # level. In the configuration modes the name of the mode stands between the host name and the "#":
        # "switchxxxxxx(config)#", "switchxxxxxx(config-if)#", "switchxxxxxx(config-vlan)#" (Cisco's "300
        # Series Managed Switches Command Line Interface Guide", release 1.4). The "#" is there in every
        # mode: the sign says that the session is privileged, not that it is in the configuration mode.
        sign = "#" if self.privileged else ">"
        self.sessions += 1
        # The prompt of the config mode and of its sub-modes, the way the 300 series writes them.
        CONFIG = {"(config)": "(config)#", "(config-if)": "(config-if)#", "(config-vlan)": "(config-vlan)#",
                  "(config-vlan-db)": "(config-vlan-db)#"}
        # The switch asks for the user name and the password inside the session: the SSH login itself is
        # "none" and gives nothing.
        p.stdout.write("User Name:")
        line, asking = "", "user"
        try:
            while (ch := await p.stdin.read(1)):
                if ch != "\n":
                    line += ch
                    continue
                cmd, line = line, ""
                if asking is not None:
                    if asking == "user":
                        if cmd == self.user:
                            asking = "password"
                            p.stdout.write("Password:")
                        else:
                            p.stdout.write("\r\nError - incorrect username or password.\r\n")
                            p.stdout.write("User Name:")
                        continue
                    if asking == "answer":
                        # The answer to the switch's question: "y" goes ahead, anything else does not. The
                        # answer is what the agent sent, so it is in `typed` with the commands.
                        asking = None
                        self.typed.append(cmd)
                        self.modes.append(sign)
                        if cmd.strip().lower() in ("y", "yes"):
                            self._answered(cmd)
                        p.stdout.write(f"{PROMPT}{sign}")
                        continue
                    asking = None
                    if cmd == self.password:
                        sign = "#"
                    else:
                        p.stdout.write("\r\nError - incorrect username or password.\r\n")
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                self.typed.append(cmd)
                self.modes.append(sign)
                p.stdout.write(cmd + "\r\n")
                # The switch takes the command and says nothing: the agent waits for a prompt that does not
                # come, and has to give up rather than wait forever.
                if cmd in self.silent:
                    continue
                # The session drops: the switch cut the agent off. Nothing else is answered.
                if self.drop_after is not None and cmd == self.drop_after:
                    p.exit(0)
                    return
                # A command this firmware does not have: its own refusal, whatever it would otherwise do.
                if cmd in self.refuse:
                    p.stdout.write(f"{self.refuse[cmd]}\r\n{PROMPT}{sign}")
                    continue
                # The switch asks a question and waits for the answer: the save, the copy, the reload.
                if cmd in ASKED or cmd.startswith("reload in"):
                    self._question = cmd
                    p.stdout.write((ASKED[cmd] if cmd in ASKED else RELOAD_ASKED.format(minutes=cmd.split()[-1])) + "\r\n")
                    asking = "answer"
                    continue
                if cmd == "login":
                    asking = "user"
                    p.stdout.write("User Name:")
                    continue
                if cmd in ("configure", "configure terminal"):
                    sign = CONFIG["(config)"]
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd == "exit" and sign in CONFIG.values():
                    sign = "#"
                    self._interface = None
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd == "end" and sign.startswith("(config"):
                    sign = "#"
                    self._interface = None
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd.startswith("interface "):
                    sign = CONFIG["(config-if)"]
                    # The port the session is in: the number in the interface command. The 300 series takes
                    # the short name ("interface gi3") and the long one ("interface gigabitethernet 3").
                    m = re.search(r"(?:gi|gigabitethernet)\s*(\d+)\s*$", cmd)
                    self._interface = int(m[1]) if m else None
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd == "vlan database":
                    sign = CONFIG["(config-vlan-db)"]
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd.startswith("vlan "):
                    sign = CONFIG["(config-vlan)"]
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd.startswith("copy "):
                    if sign in CONFIG.values():
                        # `copy` is an EXEC command of the 300 series: in the configuration mode the switch
                        # refuses it. The agent sends it outside the configuration mode.
                        p.stdout.write(f"{INVALID}\r\n{PROMPT}{sign}")
                        continue
                    self._copy(cmd)
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd.startswith("reload"):
                    if sign in CONFIG.values():
                        # `reload` is an EXEC command of the 300 series: in the configuration mode the
                        # switch refuses it. The agent sends it outside the configuration mode.
                        p.stdout.write(f"{INVALID}\r\n{PROMPT}{sign}")
                        continue
                    self._reload(cmd)
                    if "cancel" in cmd:
                        p.stdout.write("Reload cancelled.\r\n")
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd.startswith("show "):
                    p.stdout.write(self._show(cmd))
                    p.stdout.write(f"{PROMPT}{sign}")
                    if self.syslog:
                        # The real switch prints syslog lines into the session, behind the prompt.
                        for line_of_log in SYSLOG:
                            p.stdout.write("\r\n" + line_of_log + "\r\n")
                        p.stdout.write(f"{PROMPT}{sign}")
                    continue
                if cmd.startswith(("description", "switchport", "shutdown", "no shutdown", "spanning-tree",
                                   "power inline", "name ", "channel-group", "storm-control", "port-channel",
                                   "clear counters", "set interface", "speed ", "duplex ", "negotiation",
                                   "port jumbo-frame", "exit", "end", "no ")):
                    self._configure(cmd, sign)
                    p.stdout.write(f"{PROMPT}{sign}")
                    continue
                # A command the switch does not know: its own refusal.
                p.stdout.write(f"{INVALID}\r\n{PROMPT}{sign}")
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    def mode_of(self, cmd):
        """The mode of the session when `cmd` was sent: "#" at the EXEC prompt, "(config)#" and the rest
        in the configuration mode. None when the command was never sent.

        The 300 series refuses its EXEC commands (`copy`, `reload`) in the configuration mode, so this is
        how a test says "the command was sent from the EXEC prompt".
        """
        if cmd not in self.typed:
            return None
        return self.modes[self.typed.index(cmd)]

    def _show(self, cmd):
        """The switch's answer to a show command: the recorded transcript, byte for byte."""
        if cmd in self.garble:
            # A broken answer: what the switch sends when it is busy or the link breaks mid-output. The
            # answer ends with a newline, the way every other answer does, so the prompt that follows it
            # stands on a line of its own.
            text = self.garble[cmd].replace("\n", "\r\n")
            return text if text.endswith("\r\n") else text + "\r\n"
        if cmd in REFUSED:
            return f"{REFUSED[cmd]}\r\n"
        # The running config is the switch's own, with the changes the backend made in it: a read-back after a
        # push has to see them, or the agent thinks the switch took nothing and undoes the change.
        if cmd == "show running-config":
            return self.running.replace("\n", "\r\n")
        if cmd == "show startup-config":
            return self.startup.replace("\n", "\r\n")
        if cmd == "show reload":
            # Read off the real SG300-10PP (firmware 1.4.11.4, 2026-12-30), both when nothing is scheduled and when
            # a reload is.
            if self.reloads:
                return (f"Reload is scheduled for 00:41:04 EST(UTC-5) Wed Dec 30 2026 "
                        f"(in {self.reloads[-1]} minutes).\r\n")
            return "Scheduled-reload is not configured.\r\n"
        name = ANSWERS.get(cmd)
        if name is None:
            for key, value in ANSWERS.items():
                if key.startswith(cmd) and value:
                    name = value
                    break
        if name is None:
            # The per-port form of the counters: `show interfaces counters gigabitethernet N`.
            per_port = re.fullmatch(r"show interfaces counters gigabitethernet (\d+)", cmd)
            if per_port:
                return self._counters_of_port(int(per_port[1]))
            return "% Invalid input detected at '^' marker.\r\n"
        text = fixture(name)
        if cmd in ("show interfaces configuration", "show storm-control", "show spanning-tree detail"):
            text = self._tables(cmd, text)
        return text.replace("\n", "\r\n")

    def _port_blocks(self):
        """{port number: the lines of its block in the running config}."""
        out = {}
        for block in self.running.split("interface gigabitethernet")[1:]:
            head, _, body = block.partition("\n")
            if head.strip().isdigit():
                out[int(head.strip())] = [line.strip() for line in body.split("\n")
                                          if line.strip() and not line.startswith("!")]
        return out

    def _tables(self, cmd, text):
        """The three tables that show what the running config says of a port, with the changes the backend made.

        What the switch printed for the ports nobody changed stays as it was recorded; a port with a line in its
        block is printed the way the table prints it. The words of a setting the recording does not show (a
        forced speed, the storm control on, the spanning-tree edge set by hand) are written the way the recorded
        columns are, and are not read off the switch.
        """
        for number, lines in self._port_blocks().items():
            name = f"gi{number}"
            if cmd == "show interfaces configuration":
                speed = next((l.split()[1] for l in lines if re.fullmatch(r"speed \d+", l)), None)
                duplex = next((l.split()[1] for l in lines if re.fullmatch(r"duplex \w+", l)), None)
                neg = "no negotiation" not in lines
                if speed or duplex or not neg:
                    def row(m, speed=speed, duplex=duplex, neg=neg):
                        return (f"{m[1]}{(duplex or m[2]).capitalize()}{m[3]}{speed or m[4]}{m[5]}"
                                f"{'Enabled' if neg else 'Disabled'}")
                    text = re.sub(rf"(?m)^({name}\s+\S+\s+)(Full|Half)(\s+)(\d+)(\s+)(?:Enabled|Disabled)", row, text, count=1)
            elif cmd == "show storm-control":
                on = "storm-control broadcast enable" in lines
                rate = next((l.rsplit(" ", 1)[1] for l in lines if l.startswith("storm-control broadcast level kbps ")),
                            None)
                multicast = "storm-control include-multicast" in lines
                if on or rate:
                    def row(m, on=on, rate=rate, multicast=multicast):
                        r = rate or m[3]
                        return f"{m[1]}{'Enabled ' if on else 'Disabled'} {r:<10} {r:<21} {'BC,MC' if multicast else 'BC'}"
                    text = re.sub(rf"(?m)^({name}\s+)(\w+)\s+(\d+)\s+(\d+)\s+\S+.*$", row, text, count=1)
            else:
                edge = next((l for l in lines if re.fullmatch(r"(no )?spanning-tree portfast( auto)?", l)), None)
                guard = next((l.rsplit(" ", 1)[1] for l in lines if l.startswith("spanning-tree bpduguard ")), None)
                if edge or guard:
                    at = text.index(f"Port {name} ")
                    end = text.find("\nPort gi", at + 1)
                    block = text[at:] if end < 0 else text[at:end]
                    if edge:
                        word, fast = (("Disabled", "No") if edge.startswith("no ") else
                                      ("Auto", "No") if edge.endswith("auto") else ("Enabled", "Yes"))
                        block = re.sub(r"Port Fast: \w+ \(configured:\w+\)",
                                       f"Port Fast: {fast} (configured:{word})", block)
                    if guard:
                        block = re.sub(r"BPDU guard: \w+", f"BPDU guard: {'Enabled' if guard == 'enable' else 'Disabled'}", block)
                    text = text[:at] + block + ("" if end < 0 else text[end:])
        return text

    def _counters_of_port(self, number):
        """The answer of `show interfaces counters gigabitethernet N`.

        The capture of that command holds one port only (gi2), and it is played back byte for byte. For the
        other ports the emulator builds the answer from the recorded table of all the ports: that table has
        the traffic counters of every port, but not the error counters, so the answer of a port that was
        not captured has no error counters in it. Nothing is made up.
        """
        recorded = ANSWERS.get(f"show interfaces counters gigabitethernet {number}")
        if recorded:
            return fixture(recorded).replace("\n", "\r\n")
        return _port_counters(fixture("interfaces-counters.txt"), number).replace("\n", "\r\n")

    def _copy(self, cmd):
        """`copy running-config startup-config` saves; the other way round puts the old config back."""
        if "startup-config running-config" in cmd:
            self.running = self.startup
        elif "running-config startup-config" in cmd:
            self.saved = True

    def _answered(self, cmd):
        """The switch got the answer to its question, and does the thing it asked about.

        The question is asked by the command the agent sent, and the answer comes as the next line, so the
        switch has to remember what it was asked. That is what `self._question` is for.
        """
        asked = getattr(self, "_question", None)
        self._question = None
        if asked is None:
            return
        if asked == "write memory":
            self.saved = True
            self.startup = self.running
        elif asked == "copy running-config startup-config":
            self.saved = True
            self.startup = self.running
        elif asked.startswith("reload in"):
            # The switch asks "Do you want to continue? (y/n) [Y]" before it arms the watchdog, so the
            # watchdog is armed when the answer comes, not when the command was sent.
            self._reload(asked)

    def _reload(self, cmd):
        """`reload in <minutes>` arms the watchdog; `reload cancel` takes it off."""
        if cmd.startswith("reload in"):
            minutes = cmd[len("reload in"):].strip()
            self.reloads.append(minutes)
        elif "cancel" in cmd:
            self.reloads = []

    def _configure(self, cmd, sign):
        """A change the backend sends: the running config keeps it, unless the switch is broken."""
        if self.broken:
            return
        self.running = self._apply(cmd, self.running)

    def _apply(self, cmd, running):
        """The change in the running config, as the switch would write it.

        Only what the backend sends is understood: a port's description, its VLAN list, its native VLAN,
        whether it is shut, its mode and its PoE. Anything else is left alone, as a switch that does not
        know the command would.
        """
        if cmd.startswith("description "):
            name = cmd[len("description "):].strip().strip('"')
            # The switch writes a description with quotes when it has spaces and without them when it has
            # none: the capture shows "description "AP A"" and "description SBC". So
            # either form of the line is the one that is replaced.
            return self._port_line(running, r'description "[^"]*"|description \S+',
                                   f'description "{name}"')
        if cmd.startswith("switchport trunk allowed vlan "):
            m = re.match(r"switchport trunk allowed vlan (add|remove) ([\d,-]+)$", cmd)
            if m:
                return self._port_line(running, r"switchport trunk allowed vlan (add|remove) [\d,-]+", cmd)
            return running
        if cmd.startswith("switchport trunk native vlan "):
            return self._port_line(running, r"switchport trunk native vlan \d+", cmd)
        if cmd.startswith("switchport access vlan "):
            return self._port_line(running, r"switchport access vlan \d+", cmd)
        if cmd.startswith("switchport mode "):
            return self._port_line(running, r"switchport mode \w+", cmd)
        if cmd.startswith("switchport general allowed vlan "):
            m = re.match(r"switchport general allowed vlan (add|remove) ([\d,-]+)( tagged| untagged)?$", cmd)
            if m:
                return self._port_line(running, r"switchport general allowed vlan (add|remove) [\d,-]+"
                                             r"( tagged| untagged)?", cmd)
            return running
        if cmd.startswith("switchport general pvid "):
            return self._port_line(running, r"switchport general pvid \d+", cmd)
        if cmd.startswith("switchport protected-port"):
            return self._port_line(running, r"switchport protected-port", cmd)
        if cmd.startswith("power inline "):
            return self._port_line(running, r"power inline \w+( \w+)?", cmd)
        if cmd.startswith("power inline"):
            return self._port_line(running, r"power inline \w+( \w+)?", cmd)
        if cmd.startswith("channel-group "):
            return self._port_line(running, r"channel-group \d+ mode \w+", cmd)
        # The link, the storm control and the spanning tree, each as a line of the port's own block, the way the
        # switch keeps them in its running config. The tables that show them (`show interfaces configuration`,
        # `show storm-control`, `show spanning-tree detail`) are made from those lines (`_tables`).
        if cmd.startswith("speed "):
            return self._port_line(running, r"speed \d+", cmd)
        if cmd.startswith("duplex "):
            return self._port_line(running, r"duplex \w+", cmd)
        if cmd in ("negotiation", "no negotiation"):
            return self._port_line(running, r"(no )?negotiation", cmd)
        if cmd == "storm-control broadcast enable":
            return self._port_line(running, r"storm-control broadcast enable", cmd)
        if cmd == "no storm-control broadcast enable":
            running = self._port_line(running, r"storm-control broadcast enable", "")
            return self._port_line(running, r"storm-control broadcast level kbps \d+", "")
        if cmd.startswith("storm-control broadcast level kbps "):
            return self._port_line(running, r"storm-control broadcast level kbps \d+", cmd)
        if cmd == "storm-control include-multicast":
            return self._port_line(running, r"storm-control include-multicast", cmd)
        if cmd == "no storm-control include-multicast":
            return self._port_line(running, r"storm-control include-multicast", "")
        if cmd in ("spanning-tree portfast", "no spanning-tree portfast", "spanning-tree portfast auto"):
            return self._port_line(running, r"(no )?spanning-tree portfast( auto)?", cmd)
        if cmd.startswith("spanning-tree bpduguard "):
            return self._port_line(running, r"spanning-tree bpduguard \w+", cmd)
        if cmd == "spanning-tree disable":
            return self._port_line(running, r"spanning-tree disable", cmd)
        if cmd == "no spanning-tree disable":
            return self._port_line(running, r"spanning-tree disable", "")
        if cmd.startswith("spanning-tree "):
            return self._port_line(running, r"spanning-tree \w+( \w+)*", cmd)
        if cmd == "shutdown":
            return self._port_line(running, r"^ shutdown$", " shutdown")
        if cmd == "no shutdown":
            return self._port_line(running, r"^ shutdown$", "")
        return running

    def _port_line(self, running, pattern, replacement):
        """The change in the block of the port the session is in.

        The session is in the block of the port the last "interface gigabitethernet N" named, and the change
        goes there: the running config holds the blocks of every port, so the block of the port the session is
        in is the one that is found and changed.

        The block is changed line by line, the way the switch writes it: the line that matches is replaced by
        the command's own line, and a line the command takes away is dropped. A command whose line is not in
        the block goes in at the top of it, indented like the rest.

        Nothing is left blank. A blank line would end the block for the reader of the config, so a port would
        lose the settings that come after it: the read-back after a push has to see the whole block.
        """
        number = self._interface
        if number is None:
            return running
        blocks = running.split("interface gigabitethernet")
        if len(blocks) < 2:
            return running
        # The block of the port the session is in: the one whose first line names it.
        for index, block in enumerate(blocks):
            head = block.split("\n", 1)[0].strip()
            if head == str(number):
                body = block.split("\n", 1)[1] if "\n" in block else ""
                lines, hit = [], False
                for line in body.split("\n"):
                    if not hit:
                        new, count = re.subn(pattern, replacement, line, count=1, flags=re.M)
                        if count:
                            hit = True
                            if new.strip():
                                lines.append(new)
                            continue
                    lines.append(line)
                if not hit and replacement.strip():
                    # A line that is not there yet goes in, at the top of the block.
                    lines.insert(0, " " + replacement.lstrip())
                blocks[index] = head + "\n" + "\n".join(lines)
                return "interface gigabitethernet".join(blocks)
        return running

    def close(self):
        self.loop.call_soon_threadsafe(self.server.close)


def main():   # started by hand: prints the port and waits
    switch = Sg300()
    print(f"the emulator is on 127.0.0.1:{switch.port} (reader/secret)")
    try:
        switch.loop.run_forever()
    except KeyboardInterrupt:
        switch.close()


if __name__ == "__main__":
    main()

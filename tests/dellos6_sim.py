"""A Dell N2048P that can be changed: an SSH server with the command line, the modes and the tables of one on 6.7.1.28. What it
runs and what it has saved are two things, so a restart goes back to the saved one."""
import asyncio
import copy
import re
import threading

import asyncssh

import portcfg

KEY = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
PORTS = [f"Gi1/0/{n}" for n in range(1, 49)] + ["Te1/0/1", "Te1/0/2"]
GROUPS = [f"Po{n}" for n in range(1, 9)]
KINDS = ("broadcast", "multicast", "unicast")
BAD = "                     ^\n% Invalid input detected at '^' marker.\n"
HOST = "lab-n2048p"


TABLES = {
    "show mac address-table": """
Aging time is 300 Sec

Vlan     Mac Address           Type        Port
-------- --------------------- ----------- ---------------------
1        0200.0000.0A01        Dynamic     Gi1/0/17
10       0200.0000.0A02        Dynamic     Gi1/0/1
1        0200.0000.0A03        Management  Vl1

Total MAC Addresses in use: 3
""",
    "show spanning-tree": """
Name      State    Prio.Nbr  Cost      Sts  Role  Restricted
--------- -------- --------- --------- ---- ----- ----------
Gi1/0/1   Enabled  128.1     200000    FWD  Desg  No
Gi1/0/2   Enabled  128.2     0         DIS  Disb  No
Gi1/0/17  Enabled  128.17    20000     FWD  Root  No
""",
    "show lldp remote-device all": """
LLDP Remote Device Summary

Local
Interface RemID   Chassis ID          Port ID           System Name
--------- ------- ------------------- ----------------- ------------------
Gi1/0/17  13      02:00:00:00:00:11   Port 3            gateway
""",
    "show interfaces counters": """
  Port      InTotalPkts      InUcastPkts      InMcastPkts      InBcastPkts
--------- ---------------- ---------------- ---------------- ----------------
Gi1/0/1               1000              900               60               40

  Port      OutTotalPkts     OutUcastPkts     OutMcastPkts     OutBcastPkts
--------- ---------------- ---------------- ---------------- ----------------
Gi1/0/1                500              400               70               30

  Ch           InOctets      InUcastPkts      InMcastPkts      InBcastPkts
--------- ---------------- ---------------- ---------------- ----------------
Gi1/0/1             999999                9                9                9
""",
    "show system": "\nSystem Description: Dell EMC Networking Switch\nSystem Up Time: 1 days, 01h:01m:01s\n",
    "show version": "\nSystem Model ID................................ N2048P\n"}


def fresh():
    """A port's "lines" are what its other settings add to the running config; storm control of broadcasts is on, as on the real one."""
    return {"vlans": {1, 10, 20}, "mirror": [], "whole": [], "lists": {}, "blocks": {},
            "ports": {p: {"on": True, "name": "", "mode": "access", "access": 1, "native": 1, "allowed": "all", "poe": "auto",
                          "lines": [] if p.startswith("Po") else ["storm-control broadcast"]} for p in (*PORTS, *GROUPS)}}


# What a line of an interface replaces, and what its `no` takes away: (command, `no` command) -> the lines that go
def listed(line):
    """As the running config has it."""
    return line.replace(" kbps", " Kbps")


MAC = r"(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}"
WHOLE = [r"keepalive", r"switchport port-security", r"ip dhcp snooping(?: vlan [\d,\-]+)?", r"switchport voice vlan", r"authentication enable",
         r"dot1x system-auth-control", r"aaa authentication dot1x default radius", r"aaa authorization network default radius",
         r"mab request format attribute 1 groupsize 12 separator - uppercase", r"spanning-tree bpdu-protection"]
SETTINGS = [(r"authentication port-control (?:auto|force-(?:un)?authorized)", r"-", r"authentication port-control .*"),
            (r"authentication host-mode (?:multi-(?:host|auth|domain|domain-multi-host)|single-host)", r"no authentication host-mode", r"authentication host-mode .*"),
            (r"mab", r"no mab", r"mab"), (r"no lldp med", r"lldp med", r"no lldp med"),
            (r"spanning-tree disable", r"no spanning-tree disable", r"spanning-tree disable"),
            (r"spanning-tree portfast", r"no spanning-tree portfast", r"spanning-tree portfast"),
            (r"no spanning-tree auto-portfast", r"spanning-tree auto-portfast", r"no spanning-tree auto-portfast"),
            (r"keepalive", r"no keepalive", r"keepalive"), (r"switchport port-security", r"no switchport port-security", r"switchport port-security"),
            (r"switchport port-security dynamic 0", r"no switchport port-security dynamic", r"switchport port-security dynamic .*"),
            (r"ip dhcp snooping trust", r"no ip dhcp snooping trust", r"ip dhcp snooping trust"),
            (r"speed (?:auto|(?:auto )?(?:10|100|1000|10000)(?: 1000)?)", r"no speed", r"speed .*"),
            (r"switchport protected [0-2]", r"no switchport protected", r"switchport protected .*"),
            (r"traffic-shape \d+ kbps", r"no traffic-shape", r"traffic-shape .*"),
            (r"channel-group [1-8] mode (?:active|on)", r"no channel-group", r"channel-group .*"),
            *((rf"storm-control {k} (?:level|rate) \d+", rf"no storm-control {k} (?:level|rate)", rf"storm-control {k} .*") for k in KINDS),
            *((f"storm-control {k}", f"no storm-control {k}", f"storm-control {k}") for k in KINDS)]


class Dell:
    """`strike` {command: what happens to it}: "refuse", "ignore" (no answer, no effect), "drop" (it takes effect, and then nothing
    can log in until restart()), "cut" (the session ends before it takes effect), or a function called instead."""

    def __init__(self, up=("Gi1/0/1", "Gi1/0/17", "Te1/0/2")):
        self.run, self.up = fresh(), set(up)
        self.run["ports"]["Gi1/0/17"].update(mode="trunk", allowed="1,10,20", name="Uplink", poe="never")
        self.run["ports"]["Gi1/0/1"].update(access=10, name="Cam (front)")
        self.flash = copy.deepcopy(self.run)
        self.shut_out, self.asking = [], None
        self.strike, self.dead, self.typed, self.saves, self.lag, self.fold = {}, False, [], 0, {}, None        # `lag`: groups made by hand
        self.fixed = False                  # SFP+ ports are at 10000 without negotiation by default, as on an N1124T-ON
        self.hidden = ""                    # a pattern of settings that the switch has and does not list
        self.enter = self.full = False      # whether saving wants Enter too, and whether the flash takes no more
        self.loop, ready, me = asyncio.new_event_loop(), threading.Event(), self

        class Server(asyncssh.SSHServer):
            def begin_auth(self, username):
                return True

            def password_auth_supported(self):
                return True

            def validate_password(self, username, password):
                return not me.dead and (username, password) == ("agent", "secret")

        async def serve():
            self.server = await asyncssh.create_server(Server, "127.0.0.1", 0, server_host_keys=[KEY], process_factory=self._shell,
                                                       line_editor=False)
            self.port = self.server.sockets[0].getsockname()[1]
            ready.set()
        self.loop.create_task(serve())
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        ready.wait(10)

    def close(self):
        self.loop.call_soon_threadsafe(self.server.close)

    def restart(self):
        self.run, self.dead = copy.deepcopy(self.flash), False

    async def _shell(self, p):
        mode, line = [">"], ""

        def prompt():
            p.stdout.write("\r\n" + HOST + (mode[-1] if mode[-1] in ">#" else f"({mode[-1]})#"))
        prompt()
        try:
            while ch := await p.stdin.read(1):
                if ch != "\n":
                    line += ch
                    continue
                cmd, line = line, ""
                p.stdout.write(cmd + "\r\n")
                strike = self.strike.get(cmd)
                if mode[-1] != ">" and not cmd.startswith(("show ", "terminal ")):
                    self.typed.append(cmd)
                if strike == "cut":
                    break
                if callable(strike):
                    out = strike() or ""
                elif strike in ("ignore", "refuse"):
                    out = BAD if strike == "refuse" else ""
                elif cmd == "reload" and mode[-1] == "#":
                    keys = ""
                    for question in ["Management switch has unsaved changes.\r\nWould you like to save them now? (y/n) "] * (self.run != self.flash) \
                            + ["Are you sure you want to reload the switch? (y/n) "]:
                        p.stdout.write("\r\n" + question)
                        keys += await p.stdin.read(1)
                    self.keys = keys
                    if keys[-1] == "y":
                        self.restart()
                        break
                    out = "\nnot reloaded\n"
                elif cmd == "copy running-config startup-config" and mode[-1] == "#":
                    p.stdout.write("\r\nThis operation may take a few minutes.\r\nManagement interfaces will not be available during this "
                                   "time.\r\n\r\nAre you sure you want to save? (y/n) ")
                    key = await p.stdin.read(1)
                    if self.enter:
                        await p.stdin.read(1)
                    if key == "y" and not self.full:
                        self.flash, self.saves = copy.deepcopy(self.run), self.saves + 1
                        out = "y\n\nConfiguration Saved!\n"
                    else:
                        out = "n\n\nConfiguration Not Saved!\n"
                else:
                    out = self._do(cmd, mode)
                if strike == "drop":
                    self.dead = True
                    break
                p.stdout.write(out.replace("\n", "\r\n"))
                prompt()
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    def _do(self, cmd, mode):
        at = mode[-1]
        if at == ">":
            if cmd == "enable":
                mode[:] = ["#"]
                return ""
            return BAD
        if cmd == "terminal length 0":
            return ""
        if cmd.startswith("show "):
            out = self._show(cmd)
            return BAD if out is None else out
        if cmd == "exit":
            mode.pop()
            return ""
        if at == "#":
            if cmd == "configure":
                mode.append("config")
                return ""
            if re.fullmatch(r"clear counters( \S+)?", cmd):
                return ""
            return BAD
        if at.startswith("config-block-"):
            block = self.run["blocks"][at.removeprefix("config-block-")]
            if "vlan" in at or "pool" in at:
                if not re.fullmatch(r"ip address [\d.]+ [\d.]+|(?:no )?ip helper-address [\d.]+|no ip address" if "vlan" in at else
                                    r"network [\d.]+ [\d.]+|(?:default-router|dns-server) [\d.]+|lease \d+(?: \d+){0,2}", cmd):
                    return BAD
                one = cmd.removeprefix("no ") if "helper" in cmd else " ".join(cmd.removeprefix("no ").split()[:2 if cmd.startswith(("ip", "no")) else 1])
                block[:] = [x for x in block if not x.startswith(one)] + [cmd] * (not cmd.startswith("no "))
                return ""
            if m := re.fullmatch(r"class (\S+)", cmd):
                if f"class-map {m[1]}" not in self.run["blocks"]:
                    return "ERROR: no such class\n"
                self.run["blocks"][cmd] = []
                block.append(cmd)
                mode.append(f"config-block-{cmd}")
                return ""
            if not re.fullmatch(r"match (?:ip dscp|cos|protocol|dstl4port) \S+|assign-queue [0-6]|mark ip-dscp \d+|auth-port \d+|key 0 \".+\"", cmd):
                return BAD
            block.append(cmd)
            return ""
        if at.startswith("config-list-"):
            if not re.fullmatch(rf"permit any any|(?:deny|permit) (?:{MAC} {MAC} any(?: vlan eq \d+)?|(?:ip|tcp|udp) [a-z0-9. ]+)", cmd):
                return BAD
            self.run["lists"][at.removeprefix("config-list-")].append(cmd)
            return ""
        if at == "config" or at.startswith("config-vlan"):
            if m := re.fullmatch(r"(no )?(?:mac access-list extended|ip access-list) (\S+)", cmd):
                if m[1]:
                    if m[2] not in self.run["lists"] or any(f" {m[2]} " in x for s in self.run["ports"].values() for x in s["lines"]):
                        return "ERROR: not there, or still on a port\n"
                    self.run["lists"].pop(m[2])
                else:
                    self.run["lists"].setdefault(m[2], [])
                    mode.append(f"config-list-{m[2]}")
                return ""
            if m := re.fullmatch(r"(class-map) match-all (\S+)|(policy-map) (\S+) in|(radius server auth) (\S+)", cmd):
                name = " ".join(filter(None, m.groups()))
                self.run["blocks"][name] = []
                mode.append(f"config-block-{name}")
                return ""
            if m := re.fullmatch(r"no (class-map|policy-map|radius server) (\S+)", cmd):
                name = f"{m[1]}{' auth' * (m[1] == 'radius server')} {m[2]}"
                used = [x for b in self.run["blocks"].values() for x in b if x == f"class {m[2]}"] + \
                    [x for s in self.run["ports"].values() for x in s["lines"] if x == f"service-policy in {m[2]}"]
                if name not in self.run["blocks"] or used:
                    return f"ERROR: {name} is not there, or in use\n"
                for c in self.run["blocks"].pop(name):
                    if c.startswith("class "):
                        self.run["blocks"].pop(c)
                return ""
            if m := re.fullmatch(r"(no )?ip igmp snooping (vlan \d+|querier(?: vlan \d+)?(?: address(?: [\d.]+)?)?|vlan \d+ (?:immediate-leave|mrouter interface \S+))", cmd):
                if m[2].endswith("address") and not m[1]:
                    return BAD
                base, off = cmd.removeprefix("no "), bool(m[1])
                if re.fullmatch(r"vlan \d+", m[2]):          # on is how it is without a line
                    self.run["whole"] = [x for x in self.run["whole"] if x != "no " + base] + ["no " + base] * off
                else:
                    gone = base if " address" not in base else base.partition(" address")[0] + " address"
                    self.run["whole"] = [x for x in self.run["whole"] if not (x == base or " address" in base and x.startswith(gone))] + [cmd] * (not off)
                return ""
            if m := re.fullmatch(r"(no )?(ip routing|service dhcp|ip route [\d.]+ [\d.]+ (?:Null0|[\d.]+|vlan \d+)|ip dhcp excluded-address [\d.]+(?: [\d.]+)?)", cmd):
                if re.search(r"excluded-address (\S+) \1$", cmd):      # the second has to be greater
                    return BAD
                if m[1] and m[2] not in self.run["whole"]:
                    return "ERROR: not there\n"
                self.run["whole"] = [x for x in self.run["whole"] if x != m[2]] + [cmd] * (not m[1])
                return ""
            if m := re.fullmatch(r"(no )?(interface vlan (\d+)|ip dhcp pool \S+)", cmd):
                if m[3] and int(m[3]) not in self.run["vlans"] or m[1] and m[2] not in self.run["blocks"]:
                    return "ERROR: not there\n"
                if m[1]:
                    self.run["blocks"].pop(m[2])
                else:
                    self.run["blocks"].setdefault(m[2], [])
                    mode.append(f"config-block-{m[2]}")
                return ""
            if m := re.fullmatch(r"spanning-tree(?: priority (\d+))?", cmd):
                gone = "spanning-tree priority" if m[1] else "no spanning-tree"
                self.run["whole"] = [x for x in self.run["whole"] if not x.startswith(gone)] + [cmd] * (m[1] not in (None, "32768"))
                return ""
            if m := re.fullmatch(r"(?:no )?system jumbo mtu(?: (\d+))?", cmd):
                self.run["whole"] = [x for x in self.run["whole"] if "jumbo" not in x] + [cmd] * bool(m[1])
                return ""
            if cmd == "dot1x system-auth-control":      # a port asks unless it is told not to
                self.asking = {p for p, s in self.run["ports"].items() if not p.startswith("Po") and "authentication port-control force-authorized" not in s["lines"]}
            if short := {"no aaa authentication dot1x default": WHOLE[6], "no mab request format attribute 1": WHOLE[8]}.get(cmd):
                self.run["whole"] = [x for x in self.run["whole"] if x != short]
                return ""
            if re.fullmatch(r"no (?:aaa authentication dot1x default|mab request format attribute 1) .+", cmd):
                return BAD
            if any(re.fullmatch(f"(?:no )?{x}", cmd) for x in WHOLE):
                kept = [x for x in self.run["whole"] if x != cmd.removeprefix("no ")]
                self.run["whole"] = kept + [cmd] * (not cmd.startswith("no "))
                return ""
            if m := re.fullmatch(r"(no )?vlan (\d+)", cmd):
                v = int(m[2])
                if m[1]:
                    self.run["vlans"].discard(v)
                    for s in self.run["ports"].values():
                        s["access"] = 1 if s["access"] == v else s["access"]
                    return ""
                if v > 4093:
                    return BAD
                self.run["vlans"].add(v)
                mode.append(f"config-vlan{v}")
                return ""
            if cmd == "no monitor session 1 destination interface":
                self.run["mirror"] = [x for x in self.run["mirror"] if " destination " not in x]
                return ""
            if m := re.fullmatch(r"(no )?monitor session (1 (?:mode|(?:source|destination) interface \S+))", cmd):
                if m[1] and " destination " in m[2]:       # it does not take the port here
                    return BAD
                if m[1] and m[2] not in self.run["mirror"]:
                    return BAD
                self.run["mirror"] = [x for x in self.run["mirror"] if x != m[2]] + [m[2]] * (not m[1])
                return ""
            if (m := re.fullmatch(r"interface (port-channel )?(\S+)", cmd)) and (name := "Po" * bool(m[1]) + m[2]) in self.run["ports"]:
                mode.append(f"config-if-{name}")
                return ""
            return BAD
        s = self.run["ports"][at.removeprefix("config-if-")]
        if m := re.fullmatch(r"(no )?switchport voice vlan(?: (\d+))?", cmd):
            if not m[1] and (s["mode"] != "access" or m[2] in {str(x["access"]) for x in self.run["ports"].values() if x["mode"] == "access"}):
                return "ERROR: not an access port, or the VLAN of one\n"
            s["lines"] = [x for x in s["lines"] if "voice" not in x] + [cmd] * (not m[1])
            return ""
        if m := re.fullmatch(r"(no )?service-policy in (\S+)", cmd):
            if f"policy-map {m[2]}" not in self.run["blocks"]:
                return "ERROR: no such policy\n"
            s["lines"] = [x for x in s["lines"] if not x.startswith("service-policy")] + [cmd] * (not m[1])
            return ""
        if cmd == "keepalive" and "keepalive" not in self.run["whole"]:
            return "ERROR: loop protection is not on\n"
        if cmd in ("shutdown", "no shutdown"):
            s["on"] = cmd != "shutdown"
        elif m := re.fullmatch(r'description "([^"]{1,64})"|no description', cmd):
            s["name"] = m[1] or ""
        elif m := re.fullmatch(r"switchport mode (access|trunk|general)", cmd):
            s["mode"] = m[1]
        elif m := re.fullmatch(r"switchport (access|trunk native) vlan (\d+)", cmd):
            if int(m[2]) not in self.run["vlans"]:
                return "ERROR: VLAN ID not found.\n"
            if any(f"switchport voice vlan {m[2]}" in x["lines"] for x in self.run["ports"].values()):
                return "ERROR: a voice VLAN\n"
            s["access" if m[1] == "access" else "native"] = int(m[2])
        elif m := re.fullmatch(r"switchport trunk allowed vlan (all|[\d,\-]+)", cmd):
            s["allowed"] = m[1]
        elif (m := re.fullmatch(r"power inline (auto|never)", cmd)) and at.startswith("config-if-Gi"):
            s["poe"] = m[1]
        elif m := re.fullmatch(rf"(no )?(switchport port-security mac-address {MAC} vlan \d+)", cmd):
            s["lines"] = [x for x in s["lines"] if x != m[2]] + [m[2]] * (not m[1])
        elif m := re.fullmatch(r"(no )?((?:mac|ip) access-group (\S+) in)( \d+)?", cmd):
            if m[3] not in self.run["lists"]:
                return "ERROR: no such access list\n"
            s["lines"] = [x for x in s["lines"] if not x.startswith(m[2])] + [cmd] * (not m[1])
            on = [x.split()[2] for x in s["lines"] if "access-group" in x]
            if on and "UNIFI-REST" not in on:       # the switch drops what no list allows
                self.shut_out.append((at, cmd))
        else:
            for does, undoes, gone in SETTINGS:
                if re.fullmatch(f"{does}|{undoes}", cmd):
                    s["lines"] = [x for x in s["lines"] if not re.fullmatch(gone, x)] + [cmd] * (not re.match(r"no (?!lldp|spanning-tree auto)|lldp med$|spanning-tree auto-portfast$|authentication port-control auto$|storm-control \w+ level 5$", cmd))   # 5 is the default, so not listed
                    if re.fullmatch(r"storm-control broadcast (level|rate) .*", cmd) and "storm-control broadcast" not in s["lines"]:
                        s["lines"].append("storm-control broadcast")
                    return ""
            return BAD
        return ""

    def _inside(self, n):
        mine = [p for p, s in self.run["ports"].items() if any(x.startswith(f"channel-group {n} ") for x in s["lines"])]
        return "Active: " + ", ".join(mine) if mine else ""

    def _show(self, cmd):
        every, vlans = self.run["ports"], self.run["vlans"]
        ports = {p: s for p, s in every.items() if not p.startswith("Po")}
        def up(p):
            return p in self.up and ports[p]["on"]
        def runs(p):
            """Its duplex, speed and negotiation."""
            line = next((x for x in ports[p]["lines"] if x.startswith("speed ")), "speed 10000" if self.fixed and p.startswith("Te") else "")
            if self.fixed and p.startswith("Te") and "auto" not in line:
                return f"{'Full':<6} {line.split()[1]:<7} Off "
            return f"{'Full' if up(p) else 'N/A':<6} {'1000' if up(p) else 'Unknown':<7} Auto"
        if cmd == "show interfaces status":
            head = ("Port      Description     Duplex Speed   Neg  Link    Flow  M  VLAN\n"
                    "                                              State   Ctrl\n"
                    "--------- --------------- ------ ------- ---- ------- ----- -- -------------------\n")
            return "\n" + head + "".join(f"{p:<9} {s['name'][:15]:<15} {runs(p)} "
                                         f"{'Up' if up(p) else 'Down':<7} On    {s['mode'][0].upper():<2} {s['access']}\n" for p, s in ports.items())
        if cmd == "show interfaces configuration":
            head = ("Port      Description                    Duplex Speed   Neg  MTU   Admin\n"
                    "                                                                   State\n"
                    "--------- ------------------------------ ------ ------- ---- ----- -----\n")
            return "\n" + head + "".join(f"{p:<9} {s['name'][:30]:<30} {runs(p)} 1518  "
                                         f"{'Up' if s['on'] else 'Down'}\n" for p, s in ports.items())
        if cmd == "show interfaces description":
            return "\nPort       Description\n---------  ----------\n" + "".join(f"{p:<10} {s['name']}".rstrip() + "\n" for p, s in ports.items())
        if cmd == "show interfaces switchport":
            out = ""
            for p, s in every.items():
                wide = s["allowed"] if self.fold is None else s["allowed"].replace(",20", "," + self.fold + "20")
                out += (f"\nPort: {p}\nVLAN Membership Mode: {s['mode'].title()} Mode\nAccess Mode VLAN: {s['access']}{' (default)' * (s['access'] == 1)}\n"
                        f"General Mode PVID: 1 (default)\nTrunking Mode Native VLAN: {s['native']}{' (default)' * (s['native'] == 1)}\n"
                        f"Trunking Mode Native VLAN Tagging: Disabled\nTrunking Mode VLANs Enabled: {'All' if wide == 'all' else wide}\nProtected: Disabled\n")
            return out
        if cmd == "show vlan":
            return "\nVLAN   Name                             Ports          Type\n-----  ---------------                  -------------  --------------\n" + \
                "".join(f"{v:<6} VLAN{v:04}                         Gi1/0/17,      Static\n{'':40}Gi1/0/1\n" for v in sorted(vlans))
        if cmd == "show interfaces port-channel":
            return "\nChannel   Ports                         Ch-Type  Hash\n-------   ----------------------------- -------- ----\n" + \
                "".join(f"Po{n:<7} {self.lag.get(n) or self._inside(n) or 'No Configured Ports':<29} Static   7\n" for n in range(1, 9))
        if cmd == "show running-config":
            out = "!Current Configuration:\nconfigure\nvlan 10,20\nexit\nusername \"admin\" password 0123456789abcdef privilege 15 encrypted\n"
            for p, s in every.items():
                mine = ["shutdown"] * (not s["on"]) + [listed(x) for x in s["lines"] if not (self.hidden and re.match(self.hidden, x)) and not (self.fixed and x == "speed 10000")] + ["lldp tlv-select system-description"]
                out += "!\ninterface " + p.replace("Po", "port-channel ") + "\n" + "\n".join(mine) + "\nexit\n"
            for name, mine in self.run["blocks"].items():
                if name.startswith(("interface", "ip dhcp")):
                    out += re.sub(r"pool (\S+)", r'pool "\1"', name) + "\n" + "".join(f"{x} 0 0\n" if re.fullmatch(r"lease \d+", x) else f"{x}\n" for x in mine) + "exit\n"
                elif not name.startswith("class "):
                    out += name.replace("class-map", "class-map match-all") + " in" * name.startswith("policy") + "\n"
                    for x in mine:
                        inner = [x, *self.run["blocks"][x], "exit"] if x.startswith("class ") else ['key 7 "0f1e2d"'] if x.startswith("key") else ["!" + x + "(ef)"] * (x == "match ip dscp 46") + [x]
                        out += "".join(f"{y}\n" for y in inner)
                    out += "exit\n"
            for name, rules in self.run["lists"].items():
                out += f"{'ip access-list' if name == 'UNIFI-IP' else 'mac access-list extended'} {name}\n"
                out += "".join(f"{1000 + 10 * n} {x.replace(' eq 80', ' eq http')}\n" for n, x in enumerate(rules)) + "exit\n"
            out += "interface vlan 1\nip address dhcp\nexit\n"
            return out + "".join(re.sub(r"^(ip route \S+ \S+ )vlan ", r"\1Vl", x) + "\n" for x in self.run["whole"]) + "".join(f"monitor session {x}\n" for x in self.run["mirror"]) + "exit\n"
        if cmd == "show storm-control all":
            def cell(s, k):
                level = next((x.split()[-1] for x in s["lines"] if x.startswith(f"storm-control {k} level")), "5")
                return f"{'Enable' if f'storm-control {k}' in s['lines'] else 'Disable':<8} {level:<9}"
            return ("\n           Bcast    Bcast     Mcast    Mcast     Ucast    Ucast     Flow\nPort       Mode     Level     Mode     Level     Mode     "
                    "Level     Ctrl\n---------- -------- --------- -------- --------- -------- --------- ----------\n") + "".join(
                f"{p:<10} {' '.join(cell(s, k) for k in KINDS)} Enabled\n" for p, s in ports.items())
        if cmd == "show power inline":
            return ("\nTotal Power.................................... 850 Watts\n\nPort      Powered Device           State Priority Status     Class                Power[mW]\n"
                    "                                                             (Measured/Assigned)\n"
                    "--------- ------------------------ ----- -------- ---------- -------------------- ---------\n") + "".join(
                f"{p:<9} {'':<24} {s['poe']:<5} Low      {'On' if p == 'Gi1/0/1' and s['poe'] == 'auto' else 'Off':<10} Class0/Class0        3600\n"
                for p, s in ports.items() if p.startswith("Gi"))
        if m := re.fullmatch(r"show authentication interface (ten)?gigabitethernet (\S+)", cmd):
            lines = ports[("Te" if m[1] else "Gi") + m[2]]["lines"]
            said = next((x.split()[-1] for x in lines if x.startswith("authentication port-control")), "auto")
            return f"\nAuthentication Manager Status.................. Disabled\n\nPort Control Mode.............................. {said}\n"
        return TABLES.get(cmd)


assert portcfg.ALL == "all"

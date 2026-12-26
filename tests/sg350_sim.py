"""An SG350 that can be changed: an SSH server with the command line and the output that Cisco's reference for firmware 2.1 describes.
No recording of a real one was at hand, so this shows that the agent does what the reference says, not that a switch does. A port
keeps the settings of access and trunk mode side by side; what the switch runs and what it has saved are two things. Run it alone to
try the agent on it:

    python -m tests.sg350_sim --listen 0.0.0.0 --port 2022        # reader / secret
"""
import argparse
import asyncio
import copy
import re
import threading
import time

import asyncssh

KEY = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
PORTS = [f"gi{n}" for n in range(1, 11)]
EVERY = set(range(1, 4095))


def port():
    """The settings after a factory reset."""
    return {"on": True, "name": "", "mode": "access", "access": 1, "native": 1, "allowed": set(EVERY), "fast": "no", "guard": False,
            "stp": True, "isolated": False}


def ids(spec):
    return {v for a, b in re.findall(r"(\d+)(?:-(\d+))?", spec) for v in range(int(a), int(b or a) + 1)}


def listed(vlans):
    out = []
    for v in sorted(vlans):
        if out and out[-1][1] == v - 1:
            out[-1][1] = v
        else:
            out.append([v, v])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


class SG350:
    """`strike` {command: what happens to it}: "refuse", "ignore" (no answer, no effect), "drop" (it takes effect, and then nothing can
    log in until restart()), "cut" (the session ends before it takes effect), or a function called instead. `asks`: it takes anybody's
    session and asks for the login in it."""

    def __init__(self, host="127.0.0.1", listen=0, up=("gi1", "gi9"), asks=False):
        self.run = {"vlans": {1}, "stp": True, "priority": 32768, "ports": {p: port() for p in PORTS}}
        self.flash, self.up, self.asks = copy.deepcopy(self.run), set(up), asks
        self.release, self.mode, self.lag, self.address, self.closed = "2.5.9.54", "RSTP", {}, 1, {}
        self.strike, self.dead, self.typed, self.saves, self.logins, self.t0 = {}, False, [], 0, 0, time.time()
        self.loop, ready = asyncio.new_event_loop(), threading.Event()
        me = self

        class Server(asyncssh.SSHServer):
            def begin_auth(self, username):
                return not me.asks

            def password_auth_supported(self):
                return True

            def validate_password(self, username, password):
                return not me.dead and (username, password) == ("reader", "secret")

        async def serve():
            self.server = await asyncssh.create_server(Server, host, listen, server_host_keys=[KEY], process_factory=self._shell,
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

    # --- the command line ----------------------------------------------------------------------------------------
    async def _line(self, p, echo=True):
        line = ""
        while (ch := await p.stdin.read(1)):
            if ch == "\n":
                p.stdout.write((line if echo else "*" * len(line)) + "\r\n")
                return line
            line += ch
        return None

    async def _shell(self, p):
        mode = [""]
        try:
            if self.asks:
                self.logins += 1
                p.stdout.write("\r\n\r\nUser Name:")
                user = await self._line(p)
                p.stdout.write("Password:")
                if (user, await self._line(p, False)) != ("reader", "secret"):
                    p.stdout.write("\r\nauthentication failed\r\n\r\nUser Name:")
                    await self._line(p)
                    p.exit(1)
                    return
            while True:
                p.stdout.write(f"\r\nlab-sw{mode[-1]}#" if mode == [""] else f"lab-sw({mode[-1]})#")
                if (cmd := await self._line(p)) is None:
                    break
                if not cmd:
                    continue
                strike = self.strike.get(cmd)
                if not cmd.startswith(("show ", "terminal ")):
                    self.typed.append(cmd)
                if strike == "cut":
                    break
                if cmd == "write memory" and strike is None:
                    p.stdout.write("Overwrite file [startup-config].... (Y/N)[N] ?")
                    if (await p.stdin.read(1)) != "Y":
                        continue
                    self.flash, self.saves = copy.deepcopy(self.run), self.saves + 1
                    p.stdout.write("Y\r\n24-Dec-2026 11:27:48 %COPY-I-FILECPY: Files Copy - source URL running-config destination URL\r\n"
                                   "flash://system/configuration/startup-config\r\nCopy succeeded\r\n")
                    continue
                if callable(strike):
                    out = strike() or ""
                else:
                    out = "" if strike == "ignore" else "% bad parameter value\n" if strike == "refuse" else self._do(cmd, mode)
                if strike == "drop":
                    self.dead = True
                    break
                p.stdout.write(out.replace("\n", "\r\n"))
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    def _do(self, cmd, mode):
        at, no = mode[-1], "% Unrecognized command\n"
        if cmd in ("terminal datadump", "terminal width 0"):
            return ""
        if cmd.startswith("show "):
            out = self._show(cmd)
            return no if out is None else out
        if cmd == "end":
            mode[:] = [""]
            return ""
        if at == "":
            if cmd == "configure terminal":
                mode.append("config")
                return ""
            if m := re.fullmatch(r"set interface active (\S+)", cmd):
                self.closed.pop(m[1], None)
                return ""
            return "" if re.fullmatch(r"clear counters( \S+)?", cmd) else no
        if cmd == "exit":
            mode.pop()
            return ""
        if at == "config":
            if cmd == "vlan database":
                mode.append("config-vlan")
            elif (m := re.fullmatch(r"interface (\S+)", cmd)) and m[1] in PORTS:
                mode.append("config-if")
                self.on = self.run["ports"][m[1]]
            elif m := re.fullmatch(r"spanning-tree priority (\d+)", cmd):
                self.run["priority"] = int(m[1])
            elif cmd in ("spanning-tree", "no spanning-tree"):
                self.run["stp"] = cmd == "spanning-tree"
            else:
                return no
            return ""
        if at == "config-vlan":
            if m := re.fullmatch(r"(no )?vlan (\d+)", cmd):
                (self.run["vlans"].discard if m[1] else self.run["vlans"].add)(int(m[2]))
                return ""
            return no
        return "" if self._port(cmd, self.on) else no

    @staticmethod
    def _port(cmd, p):
        flags = {"shutdown": ("on", False), "no shutdown": ("on", True), "no description": ("name", ""),
                 "spanning-tree disable": ("stp", False), "no spanning-tree disable": ("stp", True),
                 "spanning-tree portfast": ("fast", "yes"), "spanning-tree portfast auto": ("fast", "auto"),
                 "no spanning-tree portfast": ("fast", "no"), "spanning-tree bpduguard enable": ("guard", True),
                 "spanning-tree bpduguard disable": ("guard", False), "switchport protected-port": ("isolated", True),
                 "no switchport protected-port": ("isolated", False)}
        if cmd in flags:
            p.update([flags[cmd]])
        elif m := re.fullmatch(r'description (?:"([^"]+)"|(\S+))', cmd):
            p["name"] = m[1] or m[2]
        elif m := re.fullmatch(r"switchport mode (access|trunk)", cmd):
            p["mode"] = m[1]
        elif m := re.fullmatch(r"switchport (access|trunk native) vlan (\d+|none)", cmd):
            p["access" if m[1] == "access" else "native"] = None if m[2] == "none" else int(m[2])
        elif m := re.fullmatch(r"switchport trunk allowed vlan (all|add|remove) ?([\d,\-]*)", cmd):
            p["allowed"] = set(EVERY) if m[1] == "all" else p["allowed"] | ids(m[2]) if m[1] == "add" else p["allowed"] - ids(m[2])
        else:
            return False
        return True

    # --- what it shows -------------------------------------------------------------------------------------------
    def _table(self, admin):
        head = "                                             Flow Link          Back   Mdix\n" \
               "Port     Type         Duplex  Speed Neg      ctrl State       Pressure Mode\n" \
               "-------- ------------ ------  ----- -------- ---- ----------- -------- -------\n"
        out = ""
        for n, p in self.run["ports"].items():
            kind = "1G-Combo-F" if n in ("gi9", "gi10") else "1G-Copper"
            if admin or p["on"] and n in self.up:
                out += f"{n:<8} {kind:<12} Full    1000  Enabled  Off  {'Up' if p['on'] else 'Down':<11} Disabled Off    \n"
            else:
                out += f"{n:<8} {kind:<12}   --      --     --     --  Down           --     --    \n"
        return head + out + "\n                                          Flow    Link\nCh       Type    Duplex  Speed  Neg      control  State\n" \
            "-------- ------- ------  -----  -------- -------  -----------\nPo1         --     --      --      --       --    Not Present\n"

    def _members(self, p):
        """What it carries: (untagged VLAN, tagged ones), of the VLANs that exist."""
        have = self.run["vlans"]
        if p["mode"] == "access":
            return p["access"] if p["access"] in have else None, set()
        return p["native"] if p["native"] in p["allowed"] & have else None, p["allowed"] & have - {p["native"]}

    def _show(self, cmd):
        ports, have = self.run["ports"], self.run["vlans"]
        if cmd in ("show interfaces status", "show interfaces configuration"):
            return self._table(cmd.endswith("configuration"))
        if cmd == "show interfaces description":
            return "Port      Description\n-------   -----------\n" + "".join(f"{n:<9} {p['name']}\n" for n, p in ports.items()) + \
                "\nCh        Description\n-------   -----------\nPo1\n"
        if cmd == "show interfaces switchport":
            def word(v):
                return "none" if v is None else f"{v}{'' if v in have else ' (Inactive)'}"
            out = "Gathering information...\n"
            for n, p in ports.items():
                real, not_yet = p["allowed"] & have, p["allowed"] - have
                out += f"Name: {n}\nSwitchport: enable\nAdministrative Mode: {p['mode']}\n" \
                       f"Operational Mode: {'up' if n in self.up else 'down'}\nAccess Mode VLAN: {word(p['access'])}\n" \
                       f"Access Multicast TV VLAN: none\nTrunking Native Mode VLAN: {word(p['native'])}\n" \
                       f"Trunking VLANs: {listed(real) or ('' if not_yet else 'none')}\n" \
                       + (f"                {listed(not_yet)} (Inactive)\n" if not_yet else "") + \
                       "General PVID: 1\nGeneral VLANs: none\nGeneral Egress Tagged VLANs: none\nGeneral Forbidden VLANs: none\n" \
                       "Customer Mode VLAN: none\nPrivate-vlan host-association Secondary VLAN: none\n\n" \
                       f"Protected: {'Enabled' if p['isolated'] else 'Disabled'}\n\nClassification rules:\n\n"
            return out
        if cmd == "show interfaces port-channel":
            groups = {}
            for n, g in self.lag.items():
                groups.setdefault(g, []).append(n)
            return "Load balancing: src-dst-mac.\nGathering information...\nChannel  Ports\n-------  -----\n" + \
                "".join(f"Po{g}      Active: {','.join(m)}\n" for g, m in groups.items())
        if cmd == "show vlan":
            out = "Created by: D-Default, S-Static, G-GVRP, R-Radius Assigned VLAN, V-Voice VLAN\n\n" \
                  "Vlan       Name           Tagged Ports      UnTagged Ports      Created by\n" \
                  "---- ----------------- ------------------ ------------------ ----------------\n"
            for v in sorted(have):
                tag, plain = [n for n, p in ports.items() if v in self._members(p)[1]], [n for n, p in ports.items() if self._members(p)[0] == v]
                out += f"{v:>3}  {v:^17} {','.join(tag)[:18]:<18} {','.join(plain)[:18]:<18} {'D' if v == 1 else 'S':^16}\n"
            return out
        if cmd in ("show spanning-tree", "show spanning-tree detail"):
            on = self.run["stp"]
            out = f"\nSpanning tree {'enabled' if on else 'disabled (BPDU flooding)'} mode {self.mode}\nDefault port cost method:  long\n\n"
            out += f"  Root ID    Priority    {self.run['priority'] if on else 'N/A'}\n             Address     02:00:00:00:01:00\n"
            out += "             This switch is the root\n\n" if on else f"\n  Bridge ID  Priority    {self.run['priority']}\n\n"
            if cmd.endswith("detail"):
                for i, (n, p) in enumerate(ports.items(), start=1):
                    out += f"Port {i} ({n}) {'enabled' if p['stp'] else 'disabled'}\nState: {'Forwarding' if n in self.up else 'Disabled'}" \
                           f"                            Role: Designated\nPort id: 128.{i}                           Port cost: 20000\n" \
                           f"Type: P2p (configured: auto) RSTP          Port Fast: No (configured:{p['fast']})\n" \
                           f"Guard root: Disabled                       BPDU guard: {'Enabled' if p['guard'] else 'Disabled'}\n" \
                           "BPDU: sent 2, received 170638\n\n"
                return out
            return out + "Interfaces\n  Name     State   Prio.Nbr    Cost    Sts   Role PortFast       Type\n" \
                "--------- -------- -------- --------- ------ ---- -------- -----------------\n" + "".join(
                    f"  {n:<7} {'enabled' if p['stp'] else 'disabled'}  128.{i:<4} {20000:>8}   {'Frw    Desg' if n in self.up else 'Dsbl   Dsbl'}    No         P2P (RSTP)\n"
                    for i, (n, p) in enumerate(ports.items(), start=1))
        if cmd == "show version":
            return f"Active-image: flash://system/images/image1.bin\n  Version: {self.release}\n  MD5 Digest: 00\nInactive-image: " \
                   "flash://system/images/image2.bin\n  Version: 1.4.0.88\n"
        if cmd == "show ip interface":
            return "\n    IP Address         I/F      I/F Status      Type       Status\n                                admin/oper\n" \
                   "------------------- ---------- ------------- ----------- -----------\n" + \
                (f"192.0.2.10/24       vlan {self.address}     UP/UP         Static      Valid\n" if self.address else "")
        if cmd == "show errdisable interfaces":
            return "Interface       Reason\n------------    ------------------\n" + "".join(f"{n:<15} {w}\n" for n, w in self.closed.items())
        if cmd == "show interfaces counters":
            n = int((time.time() - self.t0) * 1000) + 5
            return "".join(f"\n   Port      {w}UcastPkts  {w}McastPkts  {w}BcastPkts    {w}Octets\n---------- ------------ ------------ ------------ ------------\n"
                           + "".join(f"   {p:<7}{n:>12} {2:>12} {3:>12} {n * 100:>12}\n" for p in PORTS) for w in ("In", "Out"))
        if cmd == "show mac address-table":
            return "Flags: I - Internal usage VLAN\nAging time is 300 sec\n\n    Vlan          Mac Address         Port       Type\n" \
                   "------------ --------------------- ---------- ----------\n     1         02:00:00:00:01:00       0         self\n" \
                   "     1         02:00:00:00:0a:01      gi1      dynamic\n"
        if cmd == "show system":
            return "System Description:                       10-Port Gigabit Managed Switch\n" \
                   "System Up Time (days,hour:min:sec):       03,02:27:46\nSystem Name:                              lab-sw\n"
        return "" if cmd in ("show lldp neighbors", "show cpu utilization") else None


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--listen", default="127.0.0.1")
    args.add_argument("--port", type=int, default=2022)
    args = args.parse_args()
    switch = SG350(args.listen, args.port)
    print(f"an SG350-10 on {args.listen}:{switch.port}", flush=True)
    seen = 0
    while True:
        time.sleep(1)
        for said in switch.typed[seen:]:
            print(said, flush=True)
        seen = len(switch.typed)

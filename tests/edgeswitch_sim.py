"""An EdgeSwitch that can be changed: an SSH server with the command line, the modes and the VLAN rules of an ES-16-XG on
firmware 1.12.2 (its outputs are in issue #83; the commands' effects are from Ubiquiti's command reference). What the switch
runs and what it has saved are two things, so a restart goes back to the saved one. Run it alone to try the agent on it:

    python -m tests.edgeswitch_sim --listen 0.0.0.0 --port 2022        # reader / secret
"""
import argparse
import asyncio
import copy
import os
import re
import threading
import time

import asyncssh

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "edgeswitch")
SAME = {"show version": "version", "show environment": "environment"}     # answered from the fixture
KEY = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
INVALID = "                 ^\n% Invalid input detected at '^' marker.\n"


def fresh(up=(6, 13)):
    """The settings after a factory reset. A port's `member` is what `vlan participation` set, `tag` what `vlan tagging` did:
    two settings, so a VLAN can be tagged on a port that is not in it."""
    return {"vlans": {1: "default"}, "management": 1,
            "ports": {n: {"on": True, "name": "", "mode": "General", "pvid": 1, "accept": "Admit all", "member": {1: "include"},
                          "tag": set()} for n in range(1, 17)}}


class EdgeSwitch:
    """`strike` {command: what happens to it}: "refuse", "ignore" (no answer, no effect), "drop" (it takes effect, and then
    nothing can log in until restart()), "cut" (the session ends before it takes effect), or a function called instead."""

    def __init__(self, host="127.0.0.1", port=0, up=(6, 13)):
        self.run, self.up = fresh(), set(up)
        self.flash = copy.deepcopy(self.run)
        self.strike, self.dead, self.typed, self.saves, self.logins, self.t0 = {}, False, [], 0, 0, time.time()
        self.name_limit = 64
        self.loop, ready = asyncio.new_event_loop(), threading.Event()
        me = self

        class Server(asyncssh.SSHServer):
            def begin_auth(self, username):
                return True

            def password_auth_supported(self):
                return True

            def validate_password(self, username, password):
                return not me.dead and (username, password) == ("reader", "secret")

        async def serve():
            self.server = await asyncssh.create_server(
                Server, host, port, server_host_keys=[KEY],
                process_factory=self._shell, line_editor=False)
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
    async def _shell(self, p):
        self.logins += 1
        mode, line = [">"], ""

        def prompt():
            where = {">": ">", "#": "#"}.get(mode[-1]) or f"({mode[-1]})#"
            p.stdout.write(f"\r\n(ES-16-XG) {where}")
        prompt()
        try:
            while (ch := await p.stdin.read(1)):
                if ch != "\n":
                    line += ch
                    continue
                cmd, line = line, ""
                p.stdout.write(cmd + "\r\n")
                strike = self.strike.get(cmd)
                if mode[-1] != ">" and not cmd.startswith("show ") and cmd != "terminal length 0":
                    self.typed.append(cmd)
                if strike == "cut":
                    break
                if callable(strike):
                    out = strike() or ""
                else:
                    out = "" if strike == "ignore" else INVALID if strike == "refuse" else self._do(cmd, mode)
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
            return INVALID
        if cmd.startswith("show ") or cmd == "terminal length 0":
            return self._show(cmd)
        if cmd == "exit":
            if len(mode) > 1:
                mode.pop()
            return ""
        if at == "#":
            if cmd in ("configure", "vlan database"):
                mode.append({"configure": "Config", "vlan database": "Vlan"}[cmd])
                return ""
            if cmd == "write memory confirm":
                self.flash, self.saves = copy.deepcopy(self.run), self.saves + 1
                return "\nConfig file 'startup-config' created successfully .\n\n\nConfiguration Saved!\n"
        elif at == "Config" and (m := re.fullmatch(r"interface 0/(\d+)", cmd)) and int(m[1]) in self.run["ports"]:
            mode.append(f"Interface 0/{m[1]}")
            return ""
        elif at == "Vlan" and (m := re.fullmatch(r"(no )?vlan (\d+)", cmd)) and 2 <= int(m[2]) <= 4093:
            if m[1]:
                self.run["vlans"].pop(int(m[2]), None)
                for p in self.run["ports"].values():
                    p["member"].pop(int(m[2]), None)
                    p["tag"].discard(int(m[2]))
                    p["pvid"] = 1 if p["pvid"] == int(m[2]) else p["pvid"]
            else:
                self.run["vlans"].setdefault(int(m[2]), f"VLAN{int(m[2]):04}")
            return ""
        elif at.startswith("Interface"):
            return self._interface(self.run["ports"][int(at.split("/")[1])], cmd)
        return INVALID

    def _interface(self, p, cmd):
        if cmd in ("shutdown", "no shutdown"):
            p["on"] = cmd != "shutdown"
        elif m := re.fullmatch(r"description '([^']*)'", cmd):
            p["name"] = m[1][:self.name_limit]
        elif m := re.fullmatch(r"vlan participation (include|exclude|auto) (\d+)", cmd):
            if int(m[2]) not in self.run["vlans"]:
                return "VLAN ID not found.\n"
            p["member"][int(m[2])] = m[1]
        elif m := re.fullmatch(r"(no )?vlan tagging (\d+)", cmd):
            (p["tag"].discard if m[1] else p["tag"].add)(int(m[2]))
        elif (m := re.fullmatch(r"vlan pvid (\d+)", cmd)) and int(m[1]) in self.run["vlans"]:
            p["pvid"] = int(m[1])
        elif m := re.fullmatch(r"vlan acceptframe (all|vlanonly|admituntaggedonly)", cmd):
            p["accept"] = {"all": "Admit all", "vlanonly": "VLAN Only", "admituntaggedonly": "Admit Untagged Only"}[m[1]]
        else:
            return INVALID
        return ""

    # --- what it shows -------------------------------------------------------------------------------------------
    def _show(self, cmd):
        ports, busy = self.run["ports"], int(time.time() - self.t0) + 1
        link = {n: p["on"] and n in self.up for n, p in ports.items()}
        if cmd in SAME:
            with open(os.path.join(HERE, SAME[cmd] + ".txt")) as fh:
                return fh.read()
        if cmd == "show port all":
            head = """
                 Admin     Physical   Physical   Link   Link    LACP   Flow
Intf      Type   Mode      Mode       Status     Status Trap    Mode   Mode
--------- ------ --------- ---------- ---------- ------ ------- ------ -------
"""
            return head + "".join(f"0/{n:<14} {'Enable' if p['on'] else 'Disable':<9} Auto D     "
                                  f"{('10G Full' if n < 13 else '1000 Full') if link[n] else '':<10} "
                                  f"{'Up' if link[n] else 'Down':<6} Enable  Enable Disable\n" for n, p in ports.items())
        if cmd == "show interfaces description":
            return "\nInterface  Admin      Link    Description\n---------  ---------  ------  " + "-" * 64 + "\n" + "".join(
                f"0/{n:<7}  {'Enable' if p['on'] else 'Disable':<9}  {'Up' if link[n] else 'Down':<6}  {p['name']}\n"
                for n, p in ports.items())
        if cmd == "show vlan brief":
            return "\nVLAN ID VLAN Name                        VLAN Type\n------- " + "-" * 32 + " " + "-" * 19 + "\n" + "".join(
                f"{v:<7} {name:<32} {'Default' if v == 1 else 'Static'}\n" for v, name in sorted(self.run["vlans"].items()))
        if cmd == "show network":
            return f"\nInterface Status............................... Always Up\nManagement VLAN ID............................. " \
                   f"{self.run['management']}\n"
        if cmd == "show interfaces switchport":
            return "".join(self._switchport(n, p) for n, p in ports.items())
        if cmd == "show interface counters":
            out = ""
            for way in ("In", "Out"):
                out += f"\nPort            {way}Octets      {way}UcastPkts      {way}McastPkts      {way}BcastPkts\n"
                out += "--------- ---------------- ---------------- ---------------- ----------------\n"
                out += "".join(f"0/{n:<7} {busy * 125000 * link[n]:>16} {busy * 100 * link[n]:>16} {0:>16} {0:>16}\n" for n in ports)
            return out
        if cmd == "show mac-addr-table":
            return ("\nVLAN ID  MAC Address         Interface              IfIndex  Status\n"
                    "-------  ------------------  ---------------------  -------  ------------\n"
                    "1        02:00:00:00:0A:06   0/6                    6        Learned\n"
                    "1        02:00:00:00:0A:13   0/13                   13       Learned\n")
        if cmd == "show sysinfo":
            return f"\nSystem Up Time................................. 0 days 0 hrs {busy // 60} mins {busy % 60} secs\n"
        if cmd == "show spanning-tree":
            return ("\nMST0\nInterface   State           Role\n--------- ----------------- ----------\n"
                    + "".join(f"0/{n:<7} Forwarding        {'Root' if n == 13 else 'Designated'}\n" for n in ports if link[n]))
        if cmd in ("show port-channel all", "show interfaces status all", "show lldp remote-device all", "terminal length 0"):
            return ""
        return INVALID          # 1.12.2 has no `show spanning-tree mst port summary`

    @staticmethod
    def _switchport(n, p):
        ins = sorted(v for v, how in p["member"].items() if how == "include")
        plain, tagged = [str(v) for v in ins if v not in p["tag"]], [str(v) for v in ins if v in p["tag"]]
        never = [str(v) for v, how in sorted(p["member"].items()) if how == "exclude"]
        return f"""Port: 0/{n}
VLAN Membership Mode: {p['mode']}
Access Mode VLAN: 1 (default)
General Mode PVID: {p['pvid']}{' (default)' if p['pvid'] == 1 else ''}
General Mode Ingress Filtering: Enabled
General Mode Acceptable Frame Type: {p['accept']}
General Mode Dynamically Added VLANs:
General Mode Untagged VLANs: {','.join(plain)}
General Mode Tagged VLANs: {','.join(tagged)}
General Mode Forbidden VLANs: {','.join(never)}
Trunking Mode Native VLAN: 1 (default)
Trunking Mode Native VLAN tagging: Disable
Trunking Mode VLANs Enabled: All
Protected Port: False

"""


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--listen", default="127.0.0.1")
    args.add_argument("--port", type=int, default=2022)
    args = args.parse_args()
    switch = EdgeSwitch(args.listen, args.port)
    print(f"an ES-16-XG on {args.listen}:{switch.port}", flush=True)
    seen = 0
    while True:
        time.sleep(1)
        for said in switch.typed[seen:]:
            print(said, flush=True)
        seen = len(switch.typed)

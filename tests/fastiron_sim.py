"""An ICX that can be changed: an SSH server with the command line, the modes and the VLAN rules of an ICX7250-24P on FastIron
08.0.95 (its outputs are in issue #57). The rules are what others found on real ones: a port is untagged in one VLAN, has to
leave it before it joins another, and is untagged in the default VLAN when it is in no other. The words of its errors are made
up after theirs. What the switch runs and what it has saved are two things, so a restart goes back to the saved one. Run it
alone to try the agent on it:

    python -m tests.fastiron_sim --listen 0.0.0.0 --port 2022        # reader / secret
"""
import argparse
import asyncio
import copy
import re
import threading
import time

import asyncssh

KEY = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
PORTS = [f"1/1/{n}" for n in range(1, 25)] + [f"1/2/{n}" for n in range(1, 9)]


def fresh():
    """The settings after a factory reset."""
    return {"vlans": {1: vlan("DEFAULT-VLAN")},
            "ports": {p: {"on": True, "name": "", "plain": None, "tag": set(), "lines": set(), "poe": ""} for p in PORTS}}


def vlan(name=""):
    return {"name": name, "ve": False, "stp": "", "priority": None, "multicast": ""}


# Settings of a port that are a line of its own, there or not
FLAGS = ("no spanning-tree", "spanning-tree 802-1w admin-edge-port", "stp-bpdu-guard", "loop-detection", "protected-port")
OUT = -1                # `plain` of a port taken out of the default VLAN by hand


def ranges(ports):
    """ethe 1/1/1 to 1/1/4 ethe 1/2/1, as the switch writes a list of ports."""
    out, n = [], [PORTS.index(p) for p in ports]
    for i in n:
        if out and out[-1][1] == i - 1 and PORTS[i].rpartition("/")[0] == PORTS[i - 1].rpartition("/")[0]:
            out[-1][1] = i
        else:
            out.append([i, i])
    return " ".join(f"ethe {PORTS[a]}" + (f" to {PORTS[b]}" if a != b else "") for a, b in out)


class Icx:
    """`strike` {command: what happens to it}: "refuse", "ignore" (no answer, no effect), "drop" (it takes effect, and then
    nothing can log in until restart()), "cut" (the session ends before it takes effect), or a function called instead."""

    def __init__(self, host="127.0.0.1", port=0, up=("1/1/1", "1/1/13")):
        self.run, self.up, self.release = fresh(), set(up), "08.0.95qT213"
        self.flash = copy.deepcopy(self.run)
        self.strike, self.dead, self.typed, self.saves, self.t0 = {}, False, [], 0, time.time()
        self.closed, self.cleared = {}, []      # {port: why the switch closed it}, what `clear statistics` was typed for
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
            self.server = await asyncssh.create_server(Server, host, port, server_host_keys=[KEY], process_factory=self._shell,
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
    async def _shell(self, p):
        mode, line = [">"], ""

        def prompt():
            p.stdout.write("SSH@lab ICX" + ({">": ">", "#": "#"}.get(mode[-1]) or f"({mode[-1]})#"))
        prompt()
        try:
            while (ch := await p.stdin.read(1)):
                if ch != "\n":
                    line += ch
                    continue
                cmd, line = line, ""
                p.stdout.write(cmd + "\r\n")
                strike = self.strike.get(cmd)
                if mode[-1] != ">" and not cmd.startswith("show ") and cmd != "skip-page-display":
                    self.typed.append(cmd)
                if strike == "cut":
                    break
                if callable(strike):
                    out = strike() or ""
                else:
                    out = "" if strike == "ignore" else f"Invalid input -> {cmd}\nType ? for a list\n" if strike == "refuse" \
                        else self._do(cmd, mode)
                if strike == "drop":
                    self.dead = True
                    break
                p.stdout.write(out.replace("\n", "\r\n"))
                prompt()
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    def _do(self, cmd, mode):
        at, no = mode[-1], f"Invalid input -> {cmd}\nType ? for a list\n"
        if at == ">":
            if cmd == "enable":
                mode[:] = ["#"]
                return ""
            return no
        if cmd == "skip-page-display":
            return "Disable page display mode\n"
        if cmd.startswith("show "):
            out = self._show(cmd)
            return no if out is None else out
        if cmd == "end":
            mode[:] = ["#"]
            return ""
        if at == "#":
            if cmd == "configure terminal":
                mode.append("config")
                return ""
            if cmd == "write memory":
                self.flash, self.saves = copy.deepcopy(self.run), self.saves + 1
                return ""            # as an ICX7250 on 08.0.95q
            if m := re.fullmatch(r"clear statistics(?: ethernet (\S+))?", cmd):
                self.cleared.append(m[1])
                return ""
            return no
        if cmd == "exit":
            mode.pop()
            return ""
        if at == "config":
            if m := re.fullmatch(r"vlan (\d+)( by port)?", cmd):
                if not 1 <= int(m[1]) <= 4094 or int(m[1]) in (4087, 4090, 4093):
                    return f"Error - VLAN {m[1]} is reserved\n"
                self.run["vlans"].setdefault(int(m[1]), vlan())
                mode.append(f"config-vlan-{m[1]}")
                return ""
            if (m := re.fullmatch(r"no vlan (\d+)", cmd)) and int(m[1]) in self.run["vlans"] and m[1] != "1":
                del self.run["vlans"][int(m[1])]
                for p in self.run["ports"].values():
                    p["tag"].discard(int(m[1]))
                    p["plain"] = None if p["plain"] == int(m[1]) else p["plain"]
                return ""
            if (m := re.fullmatch(r"interface ethernet (\S+)", cmd)) and m[1] in PORTS:
                mode.append(f"config-if-e1000-{m[1]}")
                return ""
        elif at.startswith("config-vlan-"):
            if (m := re.fullmatch(r"(no )?(un)?tagged ethernet (\S+)", cmd)) and m[3] in PORTS:
                return self._member(int(at.rpartition("-")[2]), self.run["ports"][m[3]], m[3], not m[1], bool(m[2]))
            v = self.run["vlans"][int(at.rpartition("-")[2])]
            if m := re.fullmatch(r"(spanning-tree(?: 802-1w)?)(?: priority (\d+))?", cmd):
                v.update(stp=m[1], priority=int(m[2]) if m[2] else v["priority"])
                return ""
            if m := re.fullmatch(r"(no )?multicast (active|passive)", cmd):
                if m[1] and v["multicast"] != m[2]:
                    return f"Error - multicast {m[2]} is not configured\n"
                v["multicast"] = "" if m[1] else m[2]
                return ""
        elif at.startswith("config-if-"):
            p = self.run["ports"][at.rpartition("-")[2]]
            name = at.rpartition("-")[2]
            if cmd in ("enable", "disable"):
                if cmd == "enable" and p["on"] and name in self.closed:
                    return f"Port {name} is errdisabled, do disable first and then enable to enable it\n"
                if cmd == "disable":
                    self.closed.pop(name, None)
                p["on"] = cmd == "enable"
                return ""
            if re.fullmatch(r"(no )?inline power( (priority|power-limit) \d+)*", cmd) and name.startswith("1/1/"):
                p["poe"] = "" if cmd == "inline power" else cmd
                return ""
            if cmd in FLAGS or cmd == "spanning-tree" or cmd.removeprefix("no ") in FLAGS:
                (p["lines"].add if cmd in FLAGS else p["lines"].discard)(
                    cmd if cmd in FLAGS else "no spanning-tree" if cmd == "spanning-tree" else cmd.removeprefix("no "))
                return ""
            if m := re.fullmatch(r'no port-name|port-name (?:"([^"]+)"|(\S+))', cmd):
                p["name"] = m[1] or m[2] or ""
                return ""
        return no

    @staticmethod
    def _member(vid, p, name, add, plain):
        if plain:
            if vid == 1:
                if p["plain"] not in (None, OUT):
                    return f"error - port(s) ethe {name} are untagged in another vlan\n"
                p["plain"] = None if add else OUT
                return ""
            if add and (p["plain"] not in (None, vid) or vid in p["tag"]):
                return f"error - port(s) ethe {name} are not member of default vlan\n"
            if not add and p["plain"] != vid:
                return f"Error - port ethe {name} is not an untagged member of vlan {vid}\n"
            p["plain"] = vid if add else None
            return ""
        if vid == 1:
            return "error - ports cannot be tagged in the default vlan\n"
        if add and p["plain"] == vid:
            return f"error - port(s) ethe {name} are untagged members of vlan {vid}\n"
        if not add and vid not in p["tag"]:
            return f"Error - port ethe {name} is not a tagged member of vlan {vid}\n"
        (p["tag"].add if add else p["tag"].discard)(vid)
        return f"{'Added' if add else 'Deleted'} tagged port(s) ethe {name} {'to' if add else 'from'} port-vlan {vid}.\n"

    # --- what it shows -------------------------------------------------------------------------------------------
    def _show(self, cmd):
        ports, busy = self.run["ports"], int(time.time() - self.t0) + 1
        if cmd == "show version":
            return f"    UNIT 1: compiled on Dec  4 2024 labeled as SPR08095q\n        SW: Version {self.release}\n" \
                   f"  HW: Stackable ICX7250-24-HPOE\nSTACKID 1  system uptime is {busy // 60} minute(s) {busy % 60} second(s)\n"
        if cmd == "show interfaces":
            return "".join(self._interface(n, p, busy) for n, p in ports.items())
        if cmd == "show interfaces brief":
            return "\nPort       Link    State   Dupl Speed Trunk Tag Pvid Pri MAC             Name\n" + "".join(
                f"{n:<10} {'ERR-DIS' if n in self.closed else ('Up' if n in self.up else 'Down') if p['on'] else 'Disable':<7} "
                f"{'Forward Full 1G   ' if p['on'] and n in self.up else 'None    None None '} None  {'Yes' if p['tag'] else 'No':<3} "
                f"{'N/A' if p['plain'] == OUT else p['plain'] or 1:<4} 0   0200.0000.{i:04x}  {p['name'][:9]}\n" for i, (n, p) in enumerate(ports.items(), 1))
        if cmd == "show running-config vlan":
            out = ""
            for v, about in sorted(self.run["vlans"].items()):
                tag, plain = [n for n, p in ports.items() if v in p["tag"]], [n for n, p in ports.items() if p["plain"] == v]
                out += f"vlan {v}{' name ' + about['name'] if about['name'] else ''} by port\n"
                out += f" tagged {ranges(tag)} \n" if tag else ""
                out += f" untagged {ranges(plain)} \n" if plain else ""
                bare = [n for n, p in ports.items() if p["plain"] == OUT]
                out += f" no untagged {ranges(bare)} \n" if v == 1 and bare else ""
                out += f" {about['stp']}\n" if about["stp"] else ""
                out += f" {about['stp']} priority {about['priority']}\n" if about["priority"] is not None else ""
                out += f" multicast {about['multicast']}\n" if about["multicast"] else ""
                out += (f" router-interface ve {v}\n" if about["ve"] else "") + "!\n"
            return out + "!\n"
        if cmd == "show mac-address":
            return ("Total active entries from all ports = 1\nMAC-Address     Port           Type          VLAN\n"
                    "0200.0000.0a01  1/1/1          Dynamic       1\n")
        if cmd == "show running-config interface":
            out = ""
            for n, p in ports.items():
                lines = ([f"port-name {p['name']}"] if p["name"] else []) + [x for x in FLAGS if x in p["lines"]] + \
                    ([p["poe"]] if p["poe"] else []) + ([] if p["on"] else ["disable"])
                out += f"interface ethernet {n}\n" + "".join(f" {x}\n" for x in lines) + "!\n" if lines else ""
            return out
        if cmd == "show inline power":
            return "Power Capacity:         Total is 370000 mWatts. Current Free is 366000 mWatts.\n" + "".join(
                f" {n:>6} {'Off' if p['poe'].startswith('no') else 'On ':<7}{'On ' if n in self.up and not p['poe'].startswith('no') else 'Off'}"
                f"          {2000 * (n in self.up and not p['poe'].startswith('no')):>6}      0  n/a      n/a            3  n/a\n"
                for n, p in ports.items() if n.startswith("1/1/"))
        return "" if cmd == "show lldp neighbors detail" else None

    def _interface(self, name, p, busy):
        up, kind = p["on"] and name in self.up and name not in self.closed, "10GigabitEthernet" if name.startswith("1/2/") else "GigabitEthernet"
        n = busy * 125000 * up
        state = f"ERR-DISABLED ({self.closed[name]})" if name in self.closed else "up" if up else "down" if p["on"] else "disabled"
        return (f"{kind}{name} is {state}, line protocol is {'up' if up else 'down'}\n"
                f"  Hardware is {kind}, address is 0200.0000.0101 (bia 0200.0000.0101)\n"
                f"  Configured speed auto, actual {'1Gbit' if up else 'unknown'}, configured duplex fdx, actual {'fdx' if up else 'unknown'}\n"
                f"  Untagged member of L2 VLAN {p['plain'] or 1}, port state is {'FORWARDING' if up else 'BLOCKING'}\n"
                "  BPDU guard is Disabled, ROOT protect is Disabled, Designated protect is Disabled\n"
                "  STP configured to ON, priority is level0, mac-learning is enabled\n"
                + (f"  Port name is {p['name']}\n" if p["name"] else "  No port name\n")
                + f"  {n // 100} packets input, {n} bytes, 0 no buffer\n  {n // 100} packets output, {n} bytes, 0 underruns\n")


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--listen", default="127.0.0.1")
    args.add_argument("--port", type=int, default=2022)
    args = args.parse_args()
    switch = Icx(args.listen, args.port)
    print(f"an ICX7250-24P on {args.listen}:{switch.port}", flush=True)
    seen = 0
    while True:
        time.sleep(1)
        for said in switch.typed[seen:]:
            print(said, flush=True)
        seen = len(switch.typed)

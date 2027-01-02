"""An ICX that can be changed: an SSH server with the command line, modes and VLAN rules of FastIron 08.0.95.
The ICX7250-24P is from issue #57; the ICX7150-C12P uses shortened 08.0.95s readings with made-up addresses and links.
The rules are what others found on real ones: a port is untagged in one VLAN, has to
leave it before it joins another, and is untagged in the default VLAN when it is in no other. The words of its errors are made
up after theirs. What the switch runs and what it has saved are two things, so a restart goes back to the saved one. Run it
alone to try the agent on it:

    python -m tests.fastiron_sim --listen 0.0.0.0 --port 2022        # reader / secret
    python -m tests.fastiron_sim --model ICX7150-C12P              # reader / secret
"""
import argparse
import asyncio
import copy
import re
import threading
import time

import asyncssh

KEY = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
C12P = "ICX7150-C12P"
MODELS = {"ICX7250-24P": [f"1/1/{n}" for n in range(1, 25)] + [f"1/2/{n}" for n in range(1, 9)],
          C12P: [f"1/1/{n}" for n in range(1, 13)] + ["1/2/1", "1/2/2", "1/3/1", "1/3/2"]}


def fresh(ports):
    """The settings after a factory reset."""
    return {"vlans": {1: vlan("DEFAULT-VLAN")},
            "ports": {p: {"on": True, "name": "", "plain": None, "tag": set(), "lines": set(), "poe": ""} for p in ports}}


def vlan(name=""):
    return {"name": name, "ve": False, "stp": "", "priority": None, "multicast": ""}


# Settings of a port that are a line of its own, there or not
FLAGS = ("no spanning-tree", "spanning-tree 802-1w admin-edge-port", "stp-bpdu-guard", "loop-detection", "protected-port")
OUT = -1                # `plain` of a port taken out of the default VLAN by hand


def ranges(ports):
    """ethe 1/1/1 to 1/1/4 ethe 1/2/1, as the switch writes a list of ports."""
    out = []
    for port in ports:
        head, _, n = port.rpartition("/")
        if out and out[-1][1] == f"{head}/{int(n) - 1}":
            out[-1][1] = port
        else:
            out.append([port, port])
    return " ".join(f"ethe {a}" + (f" to {b}" if a != b else "") for a, b in out)


class Icx:
    """`strike` {command: what happens to it}: "refuse", "ignore" (no answer, no effect), "drop" (it takes effect, and then
    nothing can log in until restart()), "cut" (the session ends before it takes effect), or a function called instead."""

    def __init__(self, host="127.0.0.1", port=0, up=None, model="ICX7250-24P"):
        self.compact = model == C12P
        if up is None:
            up = ("1/1/1", "1/1/5", "1/3/1", "1/3/2") if self.compact else ("1/1/1", "1/1/13")
        self.run, self.up = fresh(MODELS[model]), set(up)
        self.release = "08.0.95sT213" if self.compact else "08.0.95qT213"
        self.sfp = "1/3/" if self.compact else "1/2/"
        if self.compact:
            self.modules = {"1/3/1": ("10GE SR 300m", "LAB-SR", "LAB001"),
                            "1/3/2": ("10GE Passive Twinax  1m", "LAB-DAC", "LAB002")}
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
                    out = (await strike() if asyncio.iscoroutinefunction(strike) else strike()) or ""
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
            if (m := re.fullmatch(r"interface ethernet (\S+)", cmd)) and m[1] in self.run["ports"]:
                mode.append(f"config-if-e1000-{m[1]}")
                return ""
        elif at.startswith("config-vlan-"):
            if (m := re.fullmatch(r"(no )?(un)?tagged ethernet (\S+)", cmd)) and m[3] in self.run["ports"]:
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
            if cmd == "no speed-duplex" or re.fullmatch(r"speed-duplex (?:10g|1000)-full" if name.startswith(self.sfp) else
                                                         r"speed-duplex (?:10|100)-(?:full|half)", cmd):
                if name.startswith("1/2/") and cmd.endswith("-half"):
                    return no
                p["lines"] = {x for x in p["lines"] if not x.startswith("speed-duplex ")}
                if cmd != "no speed-duplex":
                    p["lines"].add(cmd)
                return ""
            if m := re.fullmatch(r"(no )?((?:unknown-unicast|broadcast|multicast) limit|rate-limit output shaping) (\d+)", cmd):
                rate = int(m[3])
                if m[2].startswith("rate-limit"):
                    step, maximum = (128, 10000000) if name.startswith(self.sfp) else (8, 999936)
                    if not 0 < rate <= maximum or rate % step:
                        return no
                elif not self.compact or not 1 <= rate <= 8388607:
                    return no
                old = next((x for x in p["lines"] if x.startswith(m[2] + " ")), None)
                if old != (cmd[3:] if m[1] else None):
                    return no
                if old:
                    p["lines"].remove(old)
                else:
                    p["lines"].add(cmd)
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
            hw = "ICX7150-C12-POE" if self.compact else "ICX7250-24-HPOE"
            return f"        SW: Version {self.release}\n  HW: Stackable {hw}\n" \
                   f"STACKID 1  system uptime is {busy // 60} minute(s) {busy % 60} second(s)\n"
        if self.compact:
            if cmd == "show cpu":
                return "1 percent busy, from 103 sec ago\n1   sec avg:  4 percent busy\n5   sec avg:  5 percent busy\n"
            if cmd == "show memory":
                return ("Stack unit 1:\nTotal DRAM: 1021218816 bytes\n"
                        "  Dynamic memory: 1021218816 bytes total, 477446144 bytes free, 53% used\n")
            if cmd == "show chassis":
                return ("The stack unit 1 chassis info:\nFanless model\n"
                        "Slot 1 Current Temperature: 69.0 deg-C (Sensor 1), 10.0 deg-C (Sensor 2), "
                        "52.5 deg-C (Sensor 3), 54.2 deg-C (Sensor 4)\nSlot 2 Current Temperature: NA\n"
                        "Slot 3 Current Temperature: NA\n\tWarning level.......: 100.0 deg-C\n\tShutdown level......: 109.0 deg-C\n")
            if cmd == "show lldp local-info":
                return "".join(f"Local port: {n}\n  + Chassis ID (MAC address): 0200.0000.0abc\n" for n in ports)
            if cmd == "show lldp neighbors detail" and self._speed("1/3/2"):
                return ('Local port: 1/3/2\n  Neighbor: 0200.0000.0def, TTL 120 seconds\n'
                        '    + Chassis ID (locally assigned): "02:00:00:00:0d:ef"\n'
                        '    + Port ID (MAC address): 0200.0000.0dee\n    + Port description    : "eth10"\n')
            if cmd == "show media":
                return "".join(f"Port {n}:  Type  : 1G M-C (Gig-Copper)\n" for n in ports if not n.startswith(self.sfp)) + \
                    "".join(f"Port {n}:  Type  : {kind} (SFP+)\n" for n, (kind, _, _) in self.modules.items())
            if cmd.startswith("show media ethernet ") and (n := cmd.split()[-1]) in self.modules:
                kind, part, serial = self.modules[n]
                return (f"Port   {n}: Type  : {kind} (SFP+)\n\t     Vendor: Lab Optics     \tVersion: A1\n"
                        f"\t     Part# : {part}         \tSerial#: {serial}\n")
            if cmd.startswith("show optic "):
                return "Optical monitoring is not enabled.\n"
            if cmd == "show inline power":
                return self._compact_power(ports)
        if cmd == "show interfaces":
            return "".join(self._interface(n, p, busy) for n, p in ports.items())
        if cmd == "show interfaces brief":
            return "\nPort       Link    State   Dupl Speed Trunk Tag Pvid Pri MAC             Name\n" + "".join(
                f"{n:<10} {'ERR-DIS' if n in self.closed else ('Up' if n in self.up else 'Down') if p['on'] else 'Disable':<7} "
                f"{self._brief_speed(n):<18} None  {'Yes' if p['tag'] else 'No':<3} "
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
                lines = ([f"port-name {p['name']}"] if p["name"] else []) + sorted(p["lines"]) + \
                    ([p["poe"]] if p["poe"] else []) + ([] if p["on"] else ["disable"])
                out += f"interface ethernet {n}\n" + "".join(f" {x}\n" for x in lines) + "!\n" if lines else ""
            return out
        if cmd == "show inline power":
            return "Power Capacity:         Total is 370000 mWatts. Current Free is 366000 mWatts.\n" + "".join(
                f" {n:>6} {'Off' if p['poe'].startswith('no') else 'On ':<7}{'On ' if n in self.up and not p['poe'].startswith('no') else 'Off'}"
                f"          {2000 * (n in self.up and not p['poe'].startswith('no')):>6}      0  n/a      n/a            3  n/a\n"
                for n, p in ports.items() if n.startswith("1/1/"))
        return "" if cmd == "show lldp neighbors detail" else None

    def _compact_power(self, ports):
        rows, total = [], 0
        for name, p in ports.items():
            if not name.startswith("1/1/"):
                continue
            enabled = not p["poe"].startswith("no")
            linked = enabled and name in self.up
            powered = linked and name == "1/1/5"
            total += 15400 if powered else 0
            rows.append(f"{name:>7}\t{'On' if enabled else 'Off'}\t{'On' if powered else 'Non-PD' if linked else 'Off'}"
                        f"\t{2500 if powered else 0:>9} {15400 if powered else 0:>10}  {'2P-IEEE' if powered else 'n/a'}"
                        "      n/a            3  n/a\n")
        return f"Power Capacity:    \tTotal is 124000 mWatts. Current Free is {124000 - total} mWatts.\n" + "".join(rows)

    def _mode(self, name):
        return next((s.split()[1] for s in self.run["ports"][name]["lines"] if s.startswith("speed-duplex ")),
                    "optic-based" if name.startswith(self.sfp) else "auto")

    def _brief_speed(self, name):
        rate = self._speed(name)
        return f"Forward {'Half' if self._mode(name).endswith('-half') else 'Full'} {rate}" if rate else "None    None None"

    def _speed(self, name):
        if name not in self.up or name in self.closed or not self.run["ports"][name]["on"]:
            return ""
        mode = self._mode(name).partition("-")[0]
        if mode in ("10", "100", "1000", "10g"):
            return {"10": "10M", "100": "100M", "1000": "1G", "10g": "10G"}[mode]
        if self.compact and name == "1/1/5":
            return "100M"
        return "10G" if name.startswith(self.sfp) else "1G"

    def _interface(self, name, p, busy):
        speed, mode = self._speed(name), self._mode(name)
        duplex = "hdx" if mode.endswith("-half") else "fdx"
        up, kind = bool(speed), "10GigabitEthernet" if name.startswith(self.sfp) else "GigabitEthernet"
        n = busy * 125000 * up
        state = f"ERR-DISABLED ({self.closed[name]})" if name in self.closed else "up" if up else "down" if p["on"] else "disabled"
        return (f"{kind}{name} is {state}, line protocol is {'up' if up else 'down'}\n"
                f"  Hardware is {kind}, address is 0200.0000.0101 (bia 0200.0000.0101)\n"
                f"  Configured speed {mode}, actual {speed + 'bit' if up else 'unknown'}, configured duplex {duplex}, actual {duplex if up else 'unknown'}\n"
                f"  Untagged member of L2 VLAN {p['plain'] or 1}, port state is {'FORWARDING' if up else 'BLOCKING'}\n"
                "  BPDU guard is Disabled, ROOT protect is Disabled, Designated protect is Disabled\n"
                "  STP configured to ON, priority is level0, mac-learning is enabled\n"
                + (f"  Port name is {p['name']}\n" if p["name"] else "  No port name\n")
                + f"  {n // 100} packets input, {n} bytes, 0 no buffer\n  {n // 100} packets output, {n} bytes, 0 underruns\n")


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--listen", default="127.0.0.1")
    args.add_argument("--port", type=int, default=2022)
    args.add_argument("--model", choices=MODELS, default="ICX7250-24P")
    args = args.parse_args()
    switch = Icx(args.listen, args.port, model=args.model)
    print(f"an {args.model} on {args.listen}:{switch.port}", flush=True)
    seen = 0
    while True:
        time.sleep(1)
        for said in switch.typed[seen:]:
            print(said, flush=True)
        seen = len(switch.typed)

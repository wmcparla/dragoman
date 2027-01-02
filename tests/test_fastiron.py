"""The read-only Brocade and Ruckus ICX backend (agent/fastiron.py, docs/fastiron.md). The fixtures keep the layout of
output recorded on switches with FastIron 08.0.30 and 08.0.90 (NOTICE, ntc-templates), with made-up addresses and names. The
switch is a small SSH server that offers what 08.0.30 offers."""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import asyncssh

import backend
import capabilities
import clishell
import dragoman
import fastiron
import polled
from tests.test_portcfg import cfg

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "fastiron")
PORTS = ["1/1/1", "1/1/2", "1/1/3", "1/1/4", "1/2/1"]


def text(name):
    with open(os.path.join(HERE, f"{name}.txt")) as fh:
        return fastiron.clean(fh.read())


class Parsing(unittest.TestCase):
    def test_modules_match_port_type_and_units(self):
        port, kind = "1/3/1", "10GE SR 300m"
        media = "Port 1/3/1: Type : 10GE SR 300m (SFP +)\n  Part# : LAB     Serial#: TEST001\n"
        self.assertEqual(fastiron.modules("Port 1/2/1: Type : 1GE M-SX(SFP)"), {"1/2/1": "1GE M-SX"})
        optic = "1/3/1   34.1740 C  3.31 volts   -003.4110 dBm   -008.7000 dBm    7.008 mA\n"
        self.assertEqual(fastiron.module_details("1/3/2", kind, media, optic), {})
        self.assertEqual(fastiron.module_details(port, "10GE LR", media, optic), {})
        identity = {"sfp_part": "LAB", "sfp_serial": "TEST001"}
        for bad in (optic.replace(port, "1/3/2"), optic.replace("dBm", "mW"), ""):
            self.assertEqual(fastiron.module_details(port, kind, media, bad), identity)
        for sample in (optic, optic.replace("3.31 volts", "")):
            self.assertEqual(fastiron.module_details(port, kind, media, sample),
                             dict(identity, sfp_temperature=34.17, sfp_txpower=-3.41, sfp_rxpower=-8.7, sfp_current=7.01))
        partial = "1/3/1  37.0 C  3.0 volts  N/A -2.70 dBm N/A\n"
        self.assertEqual(fastiron.module_details(port, kind, media, partial), dict(identity, sfp_temperature=37, sfp_rxpower=-2.7))

    def test_interfaces(self):
        got = fastiron.interfaces(text("interfaces"))
        self.assertEqual(list(got), PORTS + ["1/2/2"])   # neither the LAG nor the management port
        one, two, last = got["1/1/1"], got["1/1/2"], got["1/2/2"]
        self.assertEqual((one["enabled"], one["up"], one["speed"], one["name"], one["guard"]),
                         (False, False, 0, "old printer", True))
        self.assertEqual((two["up"], two["speed"], two["full"], two["name"], two["stp"]), (True, 100, False, "", False))
        self.assertEqual(two["counters"], {
            "rx_packets": 1062555728308, "rx_bytes": 765022677409544, "tx_packets": 1011812222301,
            "tx_bytes": 722190810166867, "rx_broadcast": 2859573621, "rx_multicast": 859758753,
            "tx_broadcast": 8889886882, "tx_multicast": 3251477712, "rx_errors": 8, "tx_errors": 3})
        self.assertEqual(got["1/1/3"]["counters"], {"rx_packets": 5, "rx_bytes": 600})
        self.assertEqual((last["fast"], last["stacking"], last["name"], last["speed"]), (True, True, "", 10000))
        with self.assertRaises(fastiron.CliError):
            fastiron.interfaces("nothing here")

    def test_mac_tables_of_both_layouts(self):
        old = fastiron.macs(text("mac-0830"), {})
        self.assertEqual({p: (m[0]["mac"], m[0]["vlan"]) for p, m in old.items()},
                         {"1/1/2": ("02:00:00:00:0a:01", 10), "1/1/3": ("02:00:00:00:0a:02", 20)})
        new = fastiron.macs(text("mac-0890"), {1: "1/1/3"})
        self.assertEqual({p: (m[0]["vlan"], m[0]["static"]) for p, m in new.items()},
                         {"1/1/2": (10, False), "1/1/3": (20, False), "1/2/1": (1, True)})

    def test_no_unique_chassis_mac(self):
        one = "  + Chassis ID (MAC address): 0200.0000.0001\n"
        for other in ("0000.0000.0000", "0300.0000.0001", "not-a-mac"):
            self.assertIsNone(fastiron.local_chassis(one.replace("0200.0000.0001", other)))
        self.assertIsNone(fastiron.local_chassis(one + one.replace("0001", "0002")))
        self.assertIsNone(fastiron.local_chassis(one + '  + Chassis ID (local): "switch"\n'))

    def test_neighbours(self):
        got = fastiron.neighbours(text("lldp"), PORTS)
        self.assertEqual([(n["chassis_id"], n["local_port_idx"], n["port_id"]) for n in got],
                         [("02:00:00:00:0B:00", 2, "02:00:00:00:0b:31"), ("02:00:00:00:0C:00", 5, "Port 24")])

    def test_gateway_advertises_a_local_chassis_id_distinct_from_its_port(self):
        reply = '''Local port: 1/3/2
  Neighbor: 0200.0000.0a11, TTL 99 seconds
    + Chassis ID (locally assigned): "02:00:00:00:0a:01"
    + Port ID (MAC address): 0200.0000.0a11
    + Port description    : "eth10"
'''
        peer, = fastiron.neighbours(reply, ["1/3/1", "1/3/2"])
        self.assertEqual((peer["local_port_idx"], peer["chassis_id"], peer["port_id"], peer["port_descr"]),
                         (2, "02:00:00:00:0A:01", "02:00:00:00:0a:11", "eth10"))
        for other in ("gateway", "02:00:00:00:0a:01:ff", "00:00:00:00:00:00", "03:00:00:00:00:01"):
            self.assertEqual(fastiron.neighbours(reply.replace("02:00:00:00:0a:01", other), ["1/3/2"]), [])

    def test_lacp_needs_a_complete_dynamic_group_and_one_partner(self):
        sample = text("lag-08095")
        groups = {1: {"1/1/3": 7, "1/1/4": 2}}
        for bad in ("", sample.replace("dynamic", "static"), sample.replace("ID 1", "ID 2"), sample.replace("[Sys P]", ""),
                    sample.replace("Dwn", "???"), sample.replace("1/1/4", "1/1/3")):
            self.assertEqual(fastiron.lacp(bad, groups), {})
        for inactive in ("Ina", "Blo", "Dwn"):
            state = fastiron.lacp(sample.replace("Ope\n", inactive + "\n"), groups)
            self.assertEqual(state, {1: {"bundled": set(), "partner": None}})
        for partner in ("0000.0000.0000", "ffff.ffff.ffff", "not-a-mac"):
            self.assertEqual(fastiron.lacp(sample.replace("0200.0000.00aa", partner), groups),
                             {1: {"bundled": {7}, "partner": None}})
        both = sample.replace("Dwn", "Ope").replace("0000.0000.0000", "0200.0000.00bb")
        self.assertEqual(fastiron.lacp(both, groups), {1: {"bundled": {2, 7}, "partner": None}})

    def test_config(self):
        got = fastiron.config(PORTS + ["9/9/9"], fastiron.interfaces(text("interfaces")), fastiron.brief(text("brief")),
                              *fastiron.vlans(text("vlan")))
        p = got.ports
        self.assertEqual(got.vlans, {1, 10, 20, 30})
        self.assertEqual((p[1].enabled, p[1].name, p[1].native, p[1].tagged, p[1].guard), (False, "old printer", 1, set(), True))
        self.assertEqual((p[2].native, p[2].tagged), (10, {20}))        # dual mode: untagged in one, tagged in others
        self.assertEqual((p[3].native, p[3].tagged, p[3].odd), (None, {10, 30}, "in link aggregation 1"))
        self.assertEqual((p[5].native, p[5].tagged, p[5].odd), (None, {10, 20}, ""))
        self.assertEqual(p[6].odd, "not found on the switch")

    def test_a_real_icx7250_on_08095(self):
        # From the report in #57.
        port = """GigabitEthernet1/1/1 is up, line protocol is up
  Port up for 2 day(s) 23 hour(s) 29 minute(s) 54 second(s)
  Configured speed auto, actual 100Mbit, configured duplex fdx, actual fdx
  Untagged member of L2 VLAN 1, port state is FORWARDING
  BPDU guard is Disabled, ROOT protect is Disabled, Designated protect is Disabled
  STP configured to ON, priority is level0, mac-learning is enabled
  No port name
"""
        i = fastiron.interfaces(port)["1/1/1"]
        self.assertEqual((i["up"], i["speed"], i["full"], i["state"], i["guard"], i["stp"], i["name"]),
                         (True, 100, True, "FORWARDING", False, True, ""))
        rows = """Port       Link    State   Dupl Speed Trunk Tag Pvid Pri MAC             Name
1/1/1      Up      Forward Full 100M  None  No  1    0   0200.0000.0101
1/1/2      Down    None    None None  None  No  1    0   0200.0000.0102
1/1/11     Up      Forward Full 1G    None  Yes 1    0   0200.0000.010b
"""
        self.assertEqual(fastiron.brief(rows), {"1/1/1": (1, None), "1/1/2": (1, None), "1/1/11": (1, None)})
        self.assertEqual(fastiron.uptime("STACKID 1  system uptime is 108 day(s) 10 hour(s) 51 minute(s) 26 second(s)"),
                         9370286)

    def test_neighbours_of_a_real_icx7250(self):
        # From the report in #57: neighbours without a name, and a gateway whose port ID is an interface name.
        got = fastiron.neighbours(text("lldp-08095"), [f"1/1/{i}" for i in range(1, 25)] + ["1/2/1", "1/2/2"])
        self.assertEqual([(n["local_port_idx"], n["chassis_id"][-2:], n["port_id"]) for n in got], [
            (12, "01", "02:00:00:00:00:01"), (13, "02", "eth0"), (17, "03", "02:00:00:00:00:03"),
            (23, "04", "02:00:00:00:00:04"), (24, "05", "02:00:00:00:00:05"), (26, "06", "02:00:00:00:00:06")])

    def test_inline_power_of_a_real_icx7250(self):
        # From the report in #57. The sum is the switch's own "Total" line.
        got, budget = fastiron.inline_power(text("poe-08095"))
        self.assertEqual((list(got), budget), ([f"1/1/{i}" for i in range(1, 25)], 370))
        self.assertEqual({p: r["watts"] for p, r in got.items() if r["on"]},
                         {"1/1/1": 2.0, "1/1/3": 2.3, "1/1/5": 2.0, "1/1/23": 9.4, "1/1/24": 3.8})
        self.assertAlmostEqual(sum(r["watts"] for r in got.values()), 19.5)
        self.assertEqual(got["1/1/8"], {"enabled": True, "on": False, "watts": 0, "class": ""})   # PD Detection Fault

    def test_inline_power_of_both_manuals(self):
        old, budget = fastiron.inline_power(text("poe-0830"))
        self.assertEqual((list(old), budget), (["1/1/1", "1/1/2"], 720))
        self.assertEqual(old["1/1/1"], {"enabled": True, "on": True, "watts": 6.385, "class": "Class 2"})
        new, budget = fastiron.inline_power(text("poe-0870"))
        self.assertEqual(budget, 2160)
        self.assertEqual({p: (r["on"], r["watts"], r["class"]) for p, r in new.items()}, {
            "1/1/1": (True, 5.07, ""), "1/1/2": (True, 1.784, ""), "1/1/5": (True, 6.667, "Class 3"),
            "1/1/17": (False, 0, ""), "1/1/19": (False, 0, "")})
        self.assertEqual(fastiron.inline_power("Error - no PoE here"), ({}, 0))

    def test_uptime(self):
        self.assertEqual(fastiron.uptime(text("version")), 24 * 86400 + 4 * 3600 + 11 * 60 + 1)
        self.assertIsNone(fastiron.uptime(""))

    def test_port_lists(self):
        self.assertEqual(fastiron.expand("1/1/1-3,1/2/1"), ["1/1/1", "1/1/2", "1/1/3", "1/2/1"])
        self.assertEqual(fastiron.expand("1-2"), ["1", "2"])
        for bad in ("", "1/1/3-1", "e1/1/1", "1/1/1,1/1/1", "1/1/1/1", "mgmt1"):
            with self.subTest(bad), self.assertRaises(ValueError):
                fastiron.expand(bad)

    def test_pager_leaves_nothing_behind(self):
        self.assertEqual(fastiron.clean("one\r\n--More--, next page: Space, quit: Control-c\r          \rtwo  \r\n"), "one\ntwo\n")

    def test_a_backspace_takes_the_character_before_it(self):
        for said, shown in (("phone\b", "phon"), ("  \b", ""), ("\b\bab\b\b\bc", "c"), ("a b\b c", "a  c")):
            with self.subTest(said):
                self.assertEqual(fastiron.clean(said), shown)

    def test_the_pagers_words_in_a_name_are_no_pager(self):
        self.assertEqual(fastiron.clean("port-name --More--\r\nx"), "port-name --More--\nx")

    def test_a_neighbour_without_a_port(self):
        self.assertEqual(fastiron.neighbours("Local port: 1/1/1\nLocal port: ", ["1/1/1"]), [])

    def test_a_long_table_in_small_pieces_is_not_gone_through_each_time(self):
        rows, done = [f"0200.0000.{i:04x}  1/1/1  Dynamic  1\r\n" for i in range(3000)], []

        class Process:
            stdin = stdout = None

            def __init__(self):
                self.stdin = self.stdout = self
                self.todo = ["SSH@lab ICX#"]

            def write(self, text):
                self.todo += [text.strip() + "\r\n", *(rows if "mac" in text else []), "SSH@lab ICX#"]

            async def read(self, _):
                return self.todo.pop(0)

        async def run():
            cli = fastiron.Cli(Process())
            await cli.start()
            real = clishell.clean
            with mock.patch.object(clishell, "clean", lambda text, pager: done.append(len(text)) or real(text, pager)):
                return await cli.run("show mac-address")
        self.assertEqual(asyncio.run(run()).count("Dynamic"), 3000)
        self.assertLess(sum(done), 5 * sum(map(len, rows)))


class Switch:
    """An SSH server that answers as an ICX does, in a thread with an event loop of its own."""

    def __init__(self, privileged=True, enable=None, pages=False, refuse=(), algorithms=None):
        self.privileged, self.enable, self.pages, self.refuse, self.typed = privileged, enable, pages, refuse, []
        self.algorithms = algorithms or {}
        self.answers = {"show interfaces": "interfaces", "show interfaces brief": "brief", "show version": "version",
                        "show running-config vlan": "vlan", "show mac-address": "mac-0830",
                        "show lldp local-info": "lldp-local-08095", "show lldp neighbors detail": "lldp",
                        "show inline power": "poe-0870", "show lag": "lag-08095"}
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
        sign, asking, held = "#" if self.privileged else ">", False, []
        p.stdout.write(f"SSH@lab ICX{sign}")
        line = ""
        try:
            while (ch := await p.stdin.read(1)):
                if held and ch == " ":
                    p.stdout.write("\r" + " " * 60 + "\r" + held.pop(0) + (
                        "--More--, next page: Space, next line: Return key, quit: Control-c" if held else f"SSH@lab ICX{sign}"))
                    continue
                if ch != "\n":
                    line += ch
                    continue
                cmd, line = line, ""
                if asking:
                    asking, sign = False, "#" if cmd == self.enable else ">"
                    p.stdout.write(("\r\n" if sign == "#" else "\r\nError - incorrect username or password.\r\n") + f"SSH@lab ICX{sign}")
                    continue
                self.typed.append(cmd)
                p.stdout.write(cmd + "\r\n")
                if cmd == "enable" and self.enable:
                    asking = True
                    p.stdout.write("Password:")
                    continue
                if cmd == "enable":
                    sign = "#"
                if cmd in self.refuse or cmd not in self.answers and cmd not in ("enable", "skip-page-display"):
                    p.stdout.write(f"Invalid input -> {cmd}\r\nType ? for a list\r\n")
                elif cmd in self.answers:
                    with open(os.path.join(HERE, f"{self.answers[cmd]}.txt")) as fh:
                        out = fh.read().replace("\n", "\r\n")
                    if self.pages:
                        rows = out.splitlines(True)
                        held = ["".join(rows[i:i + 20]) for i in range(0, len(rows), 20)]
                        first = held.pop(0)
                        p.stdout.write(first + ("--More--, next page: Space, next line: Return key, quit: Control-c" if held else ""))
                        if held:
                            continue
                    else:
                        p.stdout.write(out)
                p.stdout.write(f"SSH@lab ICX{sign}")
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    def close(self):
        self.loop.call_soon_threadsafe(self.server.close)


OLD = {"kex_algs": ["diffie-hellman-group1-sha1"], "encryption_algs": ["aes128-cbc"], "mac_algs": ["hmac-sha1"],
       "signature_algs": ["ssh-rsa"]}


class Reading(unittest.TestCase):
    def backend(self, switch, **env):
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"FASTIRON_HOST": "127.0.0.1", "FASTIRON_PORT": str(switch.port), "FASTIRON_USER": "reader",
               "FASTIRON_PW": "secret", "FASTIRON_READ_ONLY": "1", **env}
        with mock.patch.dict(os.environ, env):
            return fastiron.FastIronBackend(d.name)

    def test_a_switch_with_only_the_old_algorithms(self):
        s = Switch(algorithms=OLD)
        b = self.backend(s)
        rows, system, lldp, _ = b.read_state()
        self.assertEqual(b.ports, PORTS)   # the stacking port is not mapped
        self.assertEqual([(r["up"], r["speed"], r["enable"], r["stp_state"]) for r in rows],
                         [(False, 0, False, "disabled"), (True, 100, True, "forwarding"), (True, 1000, True, "forwarding"),
                          (False, 0, True, "disabled"), (True, 10000, True, "discarding")])
        self.assertEqual([r["mac_table_count"] for r in rows], [0, 1, 1, 0, 0])
        self.assertEqual((rows[0]["name"], rows[1]["name"], rows[4]["media"]), ("old printer", "1/1/2", "SFP+"))
        self.assertEqual((len(lldp), system["uptime"]), (2, 2088661))

    def test_switch_health_reaches_the_inform(self):
        s = Switch()
        b = self.backend(s)
        answers = {cmd: text(name) for cmd, name in s.answers.items()}
        answers.update({"show media": "", "show cpu": "5 sec avg: 7 percent busy",
                        "show memory": "Dynamic memory: 8000000 bytes total, 6000000 bytes free, 25% used",
                        "show chassis": "Fanless model\nSlot 1 Current Temperature: 54.0 deg-C (Sensor 1)"})
        with mock.patch.object(b, "_get", side_effect=lambda commands, needed: {c: answers[c] for c in commands}):
            b.tick()
        state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
        report = dragoman.payload(state, b, "192.0.2.2")
        self.assertEqual((report["system-stats"]["cpu"], report["system-stats"]["mem"]), ("7", "25.0"))
        self.assertEqual(report["sys_stats"]["mem_used"], 2000000)
        self.assertEqual((report["general_temperature"], report["has_fan"]), (54, False))
        self.assertNotIn("fan_level", report)
        self.assertFalse(report["sys_error_caps"] & capabilities.SYSERR_OVERHEATING)  # no warning level

    def test_overheating_claim_follows_the_reading_not_the_alarm(self):
        state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
        for read_only in ("0", "1"):
            s = Switch()
            b = self.backend(s, FASTIRON_READ_ONLY=read_only)
            answers = {cmd: text(name) for cmd, name in s.answers.items()}
            for temp, hot in [(54, False), (70, True), (None, False)]:
                with self.subTest(read_only=read_only, temp=temp):
                    answers["show chassis"] = (f"Slot 1 Current Temperature: {temp} deg-C\nWarning level: 70 deg-C"
                                               if temp is not None else "")
                    with mock.patch.object(b, "_get", return_value=answers):
                        b._read_t = 0
                        b.tick()
                    report = dragoman.payload(state, b, "192.0.2.2")
                    self.assertEqual(bool(report["sys_error_caps"] & capabilities.SYSERR_OVERHEATING), temp is not None)
                    self.assertIs(report["overheating"], hot)

    def test_own_chassis_not_the_neighbours_in_the_inform(self):
        s = Switch(refuse=("show lldp local-info",))
        b = self.backend(s)
        b.tick()
        self.assertIsNone(b.chassis)
        self.assertEqual(b.lldp()[0]["chassis_id"], "02:00:00:00:0B:00")
        s.refuse = ()
        b._read_t = 0
        b.tick()
        state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
        with mock.patch.object(dragoman, "MAC", "02:00:00:00:00:01"):
            report = dragoman.payload(state, b, "192.0.2.2")
        self.assertEqual((report["mac"], report["service_mac"]), ("02:00:00:00:00:01", "02:00:00:00:00:ab"))
        s.typed.clear()
        b.read_state()
        self.assertNotIn(fastiron.LOCAL, s.typed)
        self.assertIn(fastiron.LLDP, s.typed)
        self.assertEqual(b.chassis, "02:00:00:00:00:ab")

    def test_conflicting_chassis_ids_are_retried_until_the_ports_agree(self):
        s = Switch()
        b = self.backend(s)
        answers = {cmd: text(name) for cmd, name in s.answers.items()}
        first = answers[fastiron.LOCAL]
        second = first.replace("00ab", "00cd")
        with mock.patch.object(b, "_get", return_value=answers):
            answers[fastiron.LOCAL] = first + second
            b.read_state()
            self.assertIsNone(b.chassis)
            answers[fastiron.LOCAL] = second
            b.read_state()
            self.assertEqual(b.chassis, "02:00:00:00:00:cd")

    def test_uplink_keeps_its_neighbour_but_not_the_routers_clients(self):
        b = self.backend(Switch(), FASTIRON_PORTS="1/1/3,1/1/2", FASTIRON_UPLINK="2")
        b.tick()
        down, up = b.table()
        self.assertEqual((up["is_uplink"], up["speed"], up["mac_table_count"], up["mac_table"]), (True, 100, 0, []))
        self.assertEqual(b.lldp()[0]["local_port_idx"], 2)
        self.assertEqual([(m["mac"], m["vlan"]) for m in down["mac_table"]], [("02:00:00:00:0a:02", 20)])

    def test_lacp_in_the_inform_follows_the_port_map_and_drops_stale_state(self):
        s = Switch()
        s.answers["show mac-address"] = "mac-0890"
        b = self.backend(s, FASTIRON_PORTS="1/1/4,1/1/2,1/1/3", FASTIRON_UPLINK="2")
        b.tick()
        state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
        first, other, last = dragoman.payload(state, b, "192.0.2.2")["port_table"]
        self.assertEqual((first["lag_idx"], first["aggregate_num_ports"], last["aggregated_by"]), (1, 2, 1))
        self.assertEqual(first["lacp_state"], [{"member_port": 1, "active": False, "speed": 0},
                                               {"member_port": 3, "active": True, "speed": 1000}])
        self.assertEqual(first["partner_system_id"], "02:00:00:00:00:aa")
        self.assertNotIn("lag_member", other)
        self.assertEqual(last["mac_table"][0]["vlan"], 20)
        s.refuse = ("show lag",)
        first = b.read_state()[0][0]
        self.assertEqual(first["aggregate_num_ports"], 2)
        self.assertNotIn("lacp_state", first)
        self.assertNotIn("partner_system_id", first)

    def test_show_lag_resumes_when_a_group_appears(self):
        s = Switch()
        b = self.backend(s)
        answers = {cmd: text(name) for cmd, name in s.answers.items()}
        grouped = answers["show interfaces brief"]
        with mock.patch.object(b, "_get", side_effect=lambda commands, needed: {c: answers.get(c, "") for c in commands}):
            answers["show interfaces brief"] = grouped.replace("1     Yes", "None  Yes")
            self.assertFalse(any("lag_member" in row for row in b.read_state()[0]))
            answers["show interfaces brief"] = grouped
            first = b.read_state()[0][2]
            self.assertEqual(first["aggregate_num_ports"], 2)
            self.assertNotIn("lacp_state", first)
            self.assertTrue(b.read_state()[0][2]["lacp_state"][0]["active"])

    def test_uplink_lag_omits_clients_even_on_another_member(self):
        for layout in ("mac-0830", "mac-0890"):
            with self.subTest(layout):
                s = Switch()
                s.answers["show mac-address"] = layout
                b = self.backend(s, FASTIRON_UPLINK="4")
                b.tick()
                self.assertEqual([r["mac_table_count"] for r in b.table()[1:4]], [1, 0, 0])

    def test_enable_with_a_password_and_a_pager(self):
        s = Switch(privileged=False, enable="topsecret", pages=True, refuse=("skip-page-display",))
        b = self.backend(s, FASTIRON_ENABLE_PW="topsecret")
        self.assertEqual(len(b.read_state()[0]), 5)
        self.assertEqual(b.read_config().ports[2].tagged, {20})
        for word, env in (("refused", {"FASTIRON_ENABLE_PW": "wrong"}), ("asks for a password", {})):
            with self.subTest(word), self.assertRaisesRegex(ValueError, word):
                self.backend(s, **env).read_state()

    def test_a_command_the_switch_does_not_have(self):
        s = Switch(refuse=("show lldp neighbors detail", "show mac-address"))
        rows, _, lldp, _ = self.backend(s).read_state()
        self.assertEqual((lldp, rows[1]["mac_table_count"], rows[1]["up"]), ([], 0, True))
        s = Switch(refuse=("show interfaces",))
        with self.assertRaisesRegex(ValueError, "show interfaces: Invalid input"):
            self.backend(s).read_state()

    def test_poe_is_read_only_when_asked_for(self):
        s = Switch()
        b = self.backend(s)
        b.tick()
        self.assertEqual((b.poe_ports(), b.poe_budget(), "show inline power" in s.typed), ({}, 0, False))
        b = self.backend(Switch(), FASTIRON_POE="1")
        b.tick()
        rows = b.table()
        self.assertAlmostEqual(backend.poe_fields(b, rows), 6.85)
        self.assertEqual((b.poe_budget(), [r["port_poe"] for r in rows]), (2160, [True, True, False, False, False]))
        self.assertEqual({k: v for k, v in rows[0].items() if k.startswith("poe")}, {
            "poe_caps": 3, "poe_mode": "auto", "poe_enable": True, "poe_good": True, "poe_class": "Unknown", "poe_power": "5.07"})

    def test_a_switch_without_poe_is_shown_as_before(self):
        plain = self.backend(Switch())
        b = self.backend(Switch(refuse=("show inline power",)), FASTIRON_POE="1")
        plain.tick()
        with self.assertLogs("dragoman", "INFO") as said:
            b.tick()
            b._read_t = 0
            b.tick()
        self.assertEqual(sum("show inline power" in line for line in said.output), 1)
        for x in (plain, b):
            backend.poe_fields(x, x.table())
        self.assertEqual((b.table(), b.poe_budget(), b.offline()), (plain.table(), 0, False))

    def test_the_controllers_poe_controls_reach_nothing(self):
        s = Switch()
        b = self.backend(s, FASTIRON_POE="1")
        b.tick()
        with self.assertLogs("dragoman", "INFO") as said:
            b.apply(cfg() + "\nswitch.port.1.poe=shutdown\nswitch.port.2.poe=auto\n")
            b.power_cycle(1)
        self.assertIn("port 1: PoE off is not set", "\n".join(said.output))
        self.assertNotIn("port 2: PoE", "\n".join(said.output))
        self.assertIn("power-cycle port 1: not done", "\n".join(said.output))
        self.assertTrue(all(c.startswith("show ") or c == "skip-page-display" for c in s.typed), s.typed)

    def test_a_wrong_password_and_another_host_key(self):
        s = Switch()
        with self.assertRaises(ConnectionError):
            self.backend(s, FASTIRON_PW="wrong").read_state()
        b = self.backend(s)
        b.read_state()
        other = Switch()
        self.addCleanup(other.close)
        b.pins.pins[f"ssh 127.0.0.1:{other.port}"] = b.pins.pins.pop(f"ssh 127.0.0.1:{s.port}")
        b.port = other.port
        with self.assertRaises(polled.ERRORS):
            b.read_state()
        self.assertEqual(other.typed, [])

    def test_what_the_config_does_not_mention_is_no_difference(self):
        # What a controller sends a device that claims neither VLANs nor spanning tree (#57).
        b = self.backend(Switch())
        b.seeder = mock.Mock()
        b.seeder.seed.return_value = ([], [])
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply("switch.port.1.name=Port 1\nswitch.port.2.name=changed\nswitch.port.2.opmode=switch"))
        said = "\n".join(logs.output)
        self.assertIn("names no VLANs", said)
        self.assertIn("port 2: name None, wanted changed", said)
        self.assertIn("port 1: enabled False, wanted True", said)
        for wrong in ("native", "tagged VLANs", "guard", "stp "):
            self.assertNotIn(wrong, said)
        ports = b.seeder.seed.call_args[0][0]   # the switch's own VLANs still go to the controller
        self.assertEqual((ports[2]["native"], ports[2]["tagged"], ports[2]["stp"]), (10, {20}, False))
        self.assertTrue(ports[1]["bpdu_guard"])

    def test_what_the_config_mentions_is_compared(self):
        with self.assertLogs("dragoman", "INFO") as logs:
            self.backend(Switch()).apply(cfg())
        said = "\n".join(logs.output)
        self.assertIn("port 1: guard True, wanted False", said)
        self.assertIn("port 2: native 10, wanted 1", said)
        self.assertNotIn("not compared", said)

    def test_every_inform_carries_new_counters(self):
        # The controller's rates are the change in the counters between two informs: a repeated reading shows as 0 (#57).
        sw = Switch()
        b, seen = self.backend(sw), []
        for now in range(1000, 1090, 15):    # the shortest wait the controller asked for in the lab
            answers = {c: text(f) for c, f in sw.answers.items()}
            answers["show interfaces"] = answers["show interfaces"].replace("765022677409544 bytes", f"{now * 1000} bytes")
            with mock.patch.object(b, "_get", return_value=answers), mock.patch.object(polled.time, "time", return_value=now):
                b.tick()
            seen.append(next(r["rx_bytes"] for r in b.table() if r["port_idx"] == 2))
        self.assertEqual(seen, [now * 1000 for now in range(1000, 1090, 15)])

    def test_nothing_but_reading_is_ever_sent(self):
        s = Switch()
        b = self.backend(s)
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(cfg({2: {"status": "disabled", "name": "changed"}})))
        # Compared at once, though the ports were not known before: a saved config is applied before the first read.
        said = "\n".join(logs.output)
        self.assertIn("NOT SENDING (read-only)", said)
        self.assertNotIn("FIRST_PUSH", said)   # it would change nothing here
        self.assertIn("port 2: name None, wanted changed", said)
        self.assertTrue(s.typed)
        for typed in s.typed:
            self.assertRegex(typed, r"^(show .*|enable|skip-page-display)$")
        for bad in ("configure terminal", "show version\nreload", "reload", "show run | begin x", "write memory", "boot system"):
            with self.subTest(bad), self.assertRaises(fastiron.CliError):
                fastiron.Cli(mock.Mock())._send(bad)

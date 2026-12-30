"""The read-only Cisco Mobility Express backend (agent/mobilityexpress.py, docs/mobilityexpress.md). The fixtures were
recorded on a real one (8.10.151.0, an AIR-AP2802I and an AIR-CAP3702I), with made-up addresses and names. The controller
is a small SSH server that asks for the login in its session, as the real one does."""
import asyncio
import os
import re
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import asyncssh

import clishell
import dragoman
import mobilityexpress as me

HERE = os.path.join(tests.util.FIXTURES, "mobilityexpress")
ID = "6b0000000000000000000001"
CFG = f"aaa.1.id={ID}\naaa.1.ssid=Lab\n"


def path(command):
    return os.path.join(HERE, re.sub(r"[^\w.-]+", "_", command.removeprefix("show ")) + ".txt")


def text(command):
    with open(path(command)) as fh:
        return fh.read()


class Parsing(unittest.TestCase):
    def test_fields(self):
        got = me.fields(text("show ap config general AP-North"))
        self.assertEqual((got["AP Model"], got["IP NetMask"], got["AP Mode"]), ("AIR-AP2802I-E-K9", "255.255.255.0", "FlexConnect"))

    def test_fields_of_odd_lines(self):
        self.assertEqual(me.fields("  Name : ..... a.b ..  \n::.. x\nNo dots: here\n.Dot first.. x\nA.. \nA.. again\nB. C...\tz"),
                         {"Name": "a.b ..", ":": "x", "A": "", "B. C": "\tz"})

    def test_a_long_line_without_dots_costs_no_time(self):
        line = "A" + " " * 40000 + "x\n"    # the regular expression this replaced took over ten seconds on it
        start = time.perf_counter()
        self.assertEqual(me.fields(line * 20 + "Name.... AP-North"), {"Name": "AP-North"})
        self.assertLess(time.perf_counter() - start, 2)

    def test_uptime(self):
        self.assertEqual(me.seconds("136 days, 14 h 18 m 38 s"), 136 * 86400 + 14 * 3600 + 18 * 60 + 38)
        self.assertIsNone(me.seconds("Not applicable"))

    def test_client_list_of_one_access_point(self):
        got = me.clients(text("show client summary"), "AP-South")
        self.assertEqual(len(got), 4)
        self.assertEqual(got["02:00:00:00:09:06"], (1, "n"))
        self.assertEqual(got["02:00:00:00:0c:01"], (0, "g"))
        self.assertEqual(got["02:00:00:00:0b:02"], (0, "n"))   # its capabilities say "Legacy", its protocol does not

    def test_radio_of_a_dual_band_slot(self):
        r = me.radio(0, text("show ap config 802.11-abgn AP-North"), text("show ap auto-rf 802.11-abgn AP-North"),
                     text("show ap stats 802.11-abgn AP-North"))
        self.assertEqual((r.name, r.band, r.up, r.channel, r.width, r.generation), ("wifi0", "ng", True, 11, 20, "n"))
        self.assertEqual((r.power, r.min_power, r.max_power, r.gain), (14, 2, 14, 4))

    def test_radio_at_80_mhz(self):
        r = me.radio(1, text("show ap config 802.11a AP-North"), text("show ap auto-rf 802.11a AP-North"),
                     text("show ap stats 802.11a AP-North"))
        self.assertEqual((r.band, r.channel, r.width, r.generation), ("na", 60, 80, "ac"))
        self.assertEqual((r.power, r.max_power, r.noise), (18, 18, -98))    # the noise on channel 60, no other
        self.assertEqual((r.busy, r.busy_tx, r.busy_rx), (0, 0, 0))
        self.assertEqual((r.tx_packets, r.tx_retries, r.rx_packets), (1450240150, 170786909, 266469105))

    def test_noise_is_not_mistaken_for_interference(self):
        r = me.radio(0, text("show ap config 802.11b AP-South"), text("show ap auto-rf 802.11b AP-South"),
                     text("show ap stats 802.11b AP-South"))
        self.assertEqual((r.channel, r.noise, r.busy), (6, -91, 29))        # -76 dBm is the interference on channel 6

    def test_rates_as_the_controller_writes_them(self):
        self.assertEqual(me.rate("m9 ss2", "ac"), (9, 2, None))
        self.assertEqual(me.rate("m15 ss1", "n"), (7, 2, None))     # an 802.11n index counts the streams itself
        self.assertEqual(me.rate("m6", "n"), (6, 1, None))
        self.assertEqual(me.rate("54.0", "g"), (None, 1, 54000))
        self.assertEqual(me.rate("", "n"), (None, 1, None))

    def test_wlans_of_a_radio(self):
        self.assertEqual(me.bssids(text("show ap wlan 802.11a AP-South")), {1: "02:00:00:00:04:0f"})
        self.assertEqual(me.ssid(text("show wlan 1")), "Lab")

    def test_ethernet_ports(self):
        one, two = me.ethernet(text("show ap stats ethernet AP-North"))
        self.assertEqual((one["up"], one["speed"], one["full"], one["rx_bytes"], one["rx_packets"]),
                         (True, 1000, True, 745877916, 2119071150))
        self.assertEqual((two["up"], two["speed"]), (False, 0))
        self.assertEqual(len(me.ethernet(text("show ap stats ethernet AP-South"))), 1)


class Commands(unittest.TestCase):
    def test_only_reading_is_allowed(self):
        ok = ["config paging disable", "show client summary", "show ap config general AP-North",
              "show ap auto-rf 802.11-abgn AP-North", "show client detail 02:00:00:00:0a:01", "show wlan 12"]
        no = ["config paging enable", "logout", "config 802.11a disable network", "save config", "reset system", "show run-config",
              "config ap reset AP-North", "show wlan 1\nsave config", "show ap config general AP-North; x", "transfer download start",
              "clear ap config AP-North", "y", "debug client 02:00:00:00:0a:01", "config client deauthenticate 02:00:00:00:0a:01"]
        self.assertEqual([c for c in ok if not me.Cli.allowed.fullmatch(c)], [])
        self.assertEqual([c for c in no if me.Cli.allowed.fullmatch(c)], [])


class Controller:
    """An SSH server that answers as a Mobility Express does, in a thread with an event loop of its own."""

    def __init__(self, login=("reader", "secret")):
        self.login, self.typed, self.logins, self.gone, self.full, self.slow = login, [], 0, set(), False, 0
        self.loop, ready = asyncio.new_event_loop(), threading.Event()

        async def serve():
            class Server(asyncssh.SSHServer):
                def begin_auth(self, username):
                    return False          # the login is asked for in the session
            self.server = await asyncssh.create_server(
                Server, "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-rsa", key_size=2048)],
                process_factory=self._shell, line_editor=False)
            self.port = self.server.sockets[0].getsockname()[1]
            ready.set()
        self.loop.create_task(serve())
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        ready.wait(10)

    async def _line(self, p, shown=True):
        line = ""
        while (ch := await p.stdin.read(1)) not in ("\n", ""):
            line += ch
            p.stdout.write(ch if shown else "*")
        return line if ch else None

    async def _shell(self, p):
        if self.full:                           # what a real one says to the sixth session
            p.stdout.write("Sorry, maximum number of connections reached!")
            return p.exit(0)
        try:
            while True:
                p.stdout.write("\r\n\r\n(Cisco Controller) \r\nUser: ")
                user = await self._line(p)
                p.stdout.write("\r\nPassword:")
                password = await self._line(p, shown=False)
                self.logins += 1
                if user is None or password is None:
                    return p.exit(0)
                if (user, password) == self.login:
                    break
            p.stdout.write("\r\nWelcome to the Cisco Mobility Express command line interface.\r\n\n\r\n(Cisco Controller) >")
            while (cmd := await self._line(p)) is not None:
                self.typed.append(cmd)
                await asyncio.sleep(self.slow)
                p.stdout.write("\r\n\r\n" + self._answer(cmd).replace("\n", "\r\n") + "\r\n(Cisco Controller) >")
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    def _answer(self, cmd):
        if cmd == "config paging disable":
            return ""
        if cmd.rpartition(" ")[2] in self.gone:
            return "Cisco AP name is invalid.\n"
        if re.match(r"show ap \S+ 802\.11b AP-North|show ap \S+ 802\.11-abgn AP-South", cmd):
            return f"AP does not have the {'802.11bg' if '802.11b ' in cmd else '802.11-abgn'} radio.\n"
        if os.path.exists(path(cmd)):
            return text(cmd)
        return "Incorrect usage.  Use the '?' or <TAB> key to list commands.\n"

    def close(self):
        self.loop.call_soon_threadsafe(self.server.close)


class Reading(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wlc = Controller()
        cls.addClassCleanup(cls.wlc.close)

    def setUp(self):
        self.wlc.typed.clear()
        self.wlc.gone.clear()
        self.wlc.logins = 0
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = state.name

    def backend(self, ap="AP-North", **more):
        env = {"MOBILITYEXPRESS_HOST": "127.0.0.1", "MOBILITYEXPRESS_PORT": str(self.wlc.port), "MOBILITYEXPRESS_USER": "reader",
               "MOBILITYEXPRESS_PW": "secret", "MOBILITYEXPRESS_AP": ap, **more}
        with mock.patch.dict(os.environ, env):
            return me.MobilityExpressBackend(self.state, mac="02:00:00:00:01:aa")

    def inform(self, b):
        state = {"adopted": True, "authkey": "0" * 32, "cfgversion": "1", "inform_url": "http://192.0.2.1:8080/inform"}
        return dragoman.payload(state, b, "198.51.100.1")

    def test_both_access_points_are_read(self):
        for ap, clients, ports in (("AP-North", 6, 2), ("AP-South", 4, 1)):
            b = self.backend(ap)
            b.tick()
            self.assertFalse(b.offline())
            self.assertEqual([(r.band, r.up) for r in b.air.radios], [("ng", True), ("na", True)])
            self.assertEqual((len(b.air.stations), len(b.air.vaps), len(b.table())), (clients, 2, ports))

    def test_nothing_but_reading_is_ever_typed(self):
        b = self.backend()
        b.tick()
        b.apply(CFG)
        for cmd in ("set-locate", "block-sta", "kick-sta", "clear-all-counters", "spectrum-scan"):
            b.command({"cmd": cmd, "mac": "02:00:00:00:0a:01"})
        self.assertIs(b.reboot({}), False)
        b.blocked_sta("02:00:00:00:0a:01")
        b.forgotten()
        self.assertGreater(len(self.wlc.typed), 10)
        self.assertEqual([c for c in self.wlc.typed if not c.startswith("show ") and c != "config paging disable"], [])

    def test_a_client(self):
        b = self.backend("AP-South")
        b.tick()
        s = next(s for s in b.air.stations if s.mac == "02:00:00:00:09:06")
        self.assertEqual((s.radio, s.ssid, s.signal, s.snr, s.generation, s.mcs, s.nss, s.vlan),
                         ("wifi1", "Lab", -49, 45, "n", 7, 1, 10))
        self.assertEqual(s.tx_rate, 135000)      # 40 MHz of the radio's 80: as far as 802.11n goes
        self.assertGreater(s.uptime, 0)
        old = next(s for s in b.air.stations if s.mac == "02:00:00:00:0c:01")
        self.assertEqual((old.generation, old.tx_rate, old.mcs), ("g", 54000, None))

    def test_the_inform_is_an_access_points(self):
        b = self.backend()
        b.tick()
        self.assertTrue(b.apply(CFG))
        body = self.inform(b)
        self.assertEqual((body["hostname"], body["ip"], body["netmask"]), ("AP-North", b.ip, "255.255.255.0"))
        self.assertNotEqual(body["ip"], "198.51.100.1")
        self.assertEqual((len(body["radio_table"]), len(body["radio_table_stats"]), len(body["vap_table"])), (2, 2, 2))
        self.assertEqual(sum(v["num_sta"] for v in body["vap_table"]), 6)
        self.assertGreater(body["satisfaction"], 0)
        for name in ("switch_caps", "stp_priority", "root_switch", "total_max_power", "poe_power_used",
                     "general_temperature", "fan_level"):
            self.assertNotIn(name, body)
        self.assertEqual(body["if_table"][0]["rx_bytes"], 745877916)      # the access point's, not the agent's
        self.assertEqual(body["if_table"][0]["speed"], 1000)
        self.assertGreater(body["uptime"], 136 * 86400)
        self.assertEqual([p["is_uplink"] for p in body["port_table"]], [True, False])

    def test_an_ssid_unknown_to_the_controller_is_named_once_in_the_log(self):
        b = self.backend()
        b.tick()
        with self.assertLogs("dragoman", "INFO") as logs:
            b.apply("")
            b.apply("")
        self.assertEqual(sum("Lab" in line for line in logs.output), 1)
        self.assertEqual(self.inform(b)["vap_table"], [])

    def test_an_adoption_promises_no_config(self):
        with self.assertNoLogs("dragoman", "INFO"):
            self.backend_quiet().adopted()

    def backend_quiet(self):
        with self.assertLogs("dragoman", "INFO"):
            return self.backend()

    def test_an_access_point_that_left_its_controller_goes_silent(self):
        b = self.backend("AP-South")
        b.tick()
        self.assertIsNone(b.cut_off())
        self.wlc.gone.add("AP-South")
        b._read_t = 0
        b.tick()
        self.assertIn("AP-South", b.cut_off())
        self.assertIsNone(b.problem())           # the agent does its job: its health check stays good
        self.wlc.gone.clear()
        b._read_t = 0
        b.tick()
        self.assertIsNone(b.cut_off())

    def test_a_wrong_password_is_sent_once_a_read(self):
        # Asked again after a refusal, the agent must not try again: repeats lock the account.
        b = self.backend(MOBILITYEXPRESS_PW="wrong")
        b.tick()
        self.assertTrue(b.offline())
        self.assertEqual(self.wlc.logins, 1)

    def test_no_free_session_is_named_and_tried_again(self):
        b = self.backend()
        self.wlc.full = True
        self.addCleanup(setattr, self.wlc, "full", False)
        with self.assertLogs("dragoman", "INFO") as logs:
            b.tick()
        self.assertIn("no free session", "\n".join(logs.output))
        self.assertEqual(self.wlc.logins, 0)
        self.wlc.full = False
        b._read_t = 0
        b.tick()                                # no pause: the password was never in question
        self.assertFalse(b.offline())
        self.assertEqual(self.wlc.logins, 1)

    def test_a_read_that_does_not_end_is_given_up(self):
        b = self.backend()
        self.wlc.slow = 0.2                     # each answer is in time, all of them together are not
        self.addCleanup(setattr, self.wlc, "slow", 0)
        with mock.patch.object(clishell, "ANSWER_MAX", 1), self.assertLogs("dragoman", "INFO") as logs:
            b.tick()
        self.assertIn(clishell.ENDLESS, "\n".join(logs.output))
        self.assertTrue(b.offline())

    def test_a_refused_login_is_not_tried_again_soon(self):
        b = self.backend(MOBILITYEXPRESS_PW="wrong")
        b.tick()
        b._read_t = 0
        b.tick()
        self.assertEqual(self.wlc.logins, 1)


if __name__ == "__main__":
    unittest.main()

"""Drift detection and IOS sessions (agent/cisco_session.py, agent/cisco_drift.py), offline: a fake IOS vty stands
in for the switch."""
import asyncio
import json
import logging
import os
import tempfile
import time
import unittest
from unittest import mock

from tests.util import every_port, fixture
import cisco
import cisco_drift as drift
import cisco_session as session

PORTS_12 = cisco.expand_ports("Te1/0/1-12")


class FakeIOS:
    """Answers like an IOS vty: echo, then the command's output, then the prompt. Each answer is its own message
    (the login prompt arrives before anything is typed, as on a real switch), read at most `chunk` characters at a
    time. errors: {command: output}. Lines over `width` are echoed scrolled ("$" and backspaces), lines over 252
    characters are cut as IOS cuts them. stale: commands preceded by an extra prompt, as a reprinted prompt would
    be."""

    def __init__(self, errors=None, host="sw1", width=80, chunk=7, valid_ifs=None, hang_on=None, running="",
                 stale=()):
        self.errors, self.host, self.width, self.chunk = errors or {}, host, width, chunk
        self.valid_ifs, self.stale = valid_ifs, stale
        self.hang_on, self.running = hang_on, running
        self.mode = None
        self.sent, self.typed = [], []
        self.pending = ["\r\nUser Access Verification\r\n\r\n" + self.prompt()]
        self.more = asyncio.Event()
        self.more.set()
        self.stdin, self.stdout = self, self

    def prompt(self):
        # IOS cuts the hostname to 20 characters in a configuration-mode prompt.
        return f"{self.host[:20]}({self.mode})#" if self.mode else f"{self.host}#"

    # stdin
    def write(self, data):
        for line in data.split("\n")[:-1]:
            self._line(line[:252])
        self.more.set()

    def _line(self, line):
        self.typed.append(line)
        cmd = line.strip()
        if cmd == self.hang_on:
            self.pending.append(line)   # echo, then nothing: the switch stops answering
            return
        if cmd in self.stale:
            self.pending.append("\r\n" + self.prompt())
        echo = line
        if len(line) + len(self.prompt()) > self.width:
            keep = self.width - len(self.prompt()) - 2
            echo = line[:keep] + "\b" * keep + "$" + line[-(keep - 1):]
        out = self.errors.get(cmd, "")
        if cmd == "configure terminal":
            out, self.mode = "Enter configuration commands, one per line.  End with CNTL/Z.", "config"
        elif cmd == "end":
            self.mode = None
        elif cmd == "exit":
            self.mode = "config" if self.mode and self.mode != "config" else None
        elif cmd.startswith("interface ") and not out:
            if self.valid_ifs is None or cmd.split()[1] in self.valid_ifs:
                self.mode = "config-if"
            else:
                out = "                    ^\n% Invalid input detected at '^' marker."
        elif cmd.startswith("hostname "):
            self.host = cmd.split()[1]
        elif cmd == "show running-config":
            out = self.running
        elif cmd == "write memory":
            out = "Building configuration...\n[OK]"
        if self.mode and cmd and not out:
            self.sent.append(cmd)
        self.pending.append(echo + "\r\n" + (out.replace("\n", "\r\n") + "\r\n" if out else "") + self.prompt())

    # stdout
    async def read(self, n):
        while not self.pending:
            self.more.clear()
            await self.more.wait()
        chunk, self.pending[0] = self.pending[0][:self.chunk], self.pending[0][self.chunk:]
        if not self.pending[0]:
            self.pending.pop(0)
        await asyncio.sleep(0)
        return chunk


def run_push(fake, cmds, pred=session.is_error):
    async def go():
        s = session.Session(fake, timeout=0.5)
        await s.start()
        await s.run("configure terminal")
        res, failed = await session.push(s, cmds, pred)
        await s.run("end")
        return res, failed
    return asyncio.run(go())


class SessionTest(unittest.TestCase):
    def test_each_error_belongs_to_its_own_command(self):
        # A prompt that arrives before a command's echo (here a reprinted one) used to end that command's read, so
        # its error was read with the next command, or never.
        fake = FakeIOS(errors={"switchport trunk native vlan 5000": "  ^\n% Invalid input detected at '^' marker."},
                       stale={"switchport trunk native vlan 5000", "exit"}, chunk=4096)
        cmds = ["interface Te1/0/1", " description a", " exit",
                "interface Te1/0/2", " switchport trunk native vlan 5000", " exit"]
        res, failed = run_push(fake, cmds)
        by_cmd = {r.cmd: r.errors() for r in res}
        self.assertEqual(by_cmd[" switchport trunk native vlan 5000"], ["% Invalid input detected at '^' marker."])
        self.assertEqual(by_cmd[" description a"], [])
        self.assertEqual(failed, {"Te1/0/2"})

    def test_error_on_the_last_line_is_not_lost(self):
        # The old reader stopped at the login prompt, so every read ran one command behind and the error printed
        # for the last line before "end" was never read at all.
        fake = FakeIOS(errors={"vlan 4095": "Command rejected: Bad VLAN list"}, chunk=3)
        res, failed = run_push(fake, ["lldp run", "vlan 4095"])
        self.assertEqual(res[-1].errors(), ["Command rejected: Bad VLAN list"])
        self.assertEqual(failed, {"top"})

    def test_children_of_a_failed_parent_are_not_sent(self):
        fake = FakeIOS(valid_ifs={"Te1/0/2"})
        res, failed = run_push(fake, ["interface Te1/0/13", " description x", " exit",
                                      "interface Te1/0/2", " description y", " exit"])
        self.assertNotIn(" description x", fake.typed)
        self.assertIn("description y", fake.sent)
        self.assertEqual(failed, {"Te1/0/13"})

    def test_line_wider_than_the_terminal(self):
        name = "a deliberately long description that IOS will scroll sideways on an eighty column terminal xyz"
        res, failed = run_push(FakeIOS(width=80), ["interface Te1/0/1", f" description {name}", " exit"])
        self.assertEqual(failed, set())
        self.assertEqual(res[1].mode, "config-if")

    def test_long_vlan_list_is_split_not_cut(self):
        vlans = list(range(2, 400, 3))
        line = " switchport trunk allowed vlan " + ",".join(map(str, vlans))
        fake = FakeIOS(width=511)
        res, failed = run_push(fake, ["interface Te1/0/1", line, " exit"])
        self.assertEqual(failed, set())
        sent = [t for t in fake.typed if "allowed vlan" in t]
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(len(t) <= session.MAX_LINE for t in sent))
        self.assertTrue(sent[0].startswith(" switchport trunk allowed vlan 2,"))
        self.assertTrue(all(t.startswith(" switchport trunk allowed vlan add ") for t in sent[1:]))
        got = set()
        for t in sent:
            got |= session.vlan_ids(t.split()[-1])
        self.assertEqual(got, set(vlans))

    def test_other_overlong_line_fails_its_block_unsent(self):
        fake = FakeIOS(width=511)
        res, failed = run_push(fake, ["interface Te1/0/1", " description " + "x" * 250, " exit",
                                      "interface Te1/0/2", " description ok", " exit"])
        self.assertEqual(failed, {"Te1/0/1"})
        self.assertFalse(any("xxxx" in t for t in fake.typed))
        self.assertIn("description ok", fake.sent)

    def test_hostname_change_moves_the_prompt(self):
        res, failed = run_push(FakeIOS(), ["hostname core-b", "lldp run"])
        self.assertEqual(failed, set())

    def test_silent_switch_raises(self):
        with self.assertRaises(session.SessionError):
            run_push(FakeIOS(hang_on="lldp run"), ["lldp run"])

    def test_a_long_answer_is_drawn_once(self):
        # A long table comes in thousands of pieces; drawing all of it for each one took minutes.
        row = "Gi1/0/11   0200.0000.0001 mab     UNKNOWN Unauth        0A0A0A0A00000FA1234ABCDE"
        drawn, real = [], session.render
        fake = FakeIOS(running="\n".join([row] * 500), chunk=90)

        async def go():
            s = session.Session(fake, timeout=5)
            await s.start()
            return await s.run("show running-config")
        with mock.patch.object(session, "render", lambda text: drawn.append(len(text)) or real(text)):
            out = asyncio.run(go()).output
        self.assertEqual(out, fake.running)
        self.assertLess(sum(drawn), 10 * len(out))

    def test_an_answer_without_an_end_is_given_up(self):
        with mock.patch.object(session, "MAX_OUTPUT", 1000), self.assertRaisesRegex(session.SessionError, "endless output"):
            run_push(FakeIOS(errors={"lldp run": "x" * 2000}), ["lldp run"])

    def test_a_switch_that_dribbles_does_not_hold_the_agent(self):
        class Slow(FakeIOS):
            async def read(self, n):
                await asyncio.sleep(0.05)
                return "x" if self.typed else await super().read(n)

        async def go(patience):
            s = session.Session(Slow(chunk=4096), timeout=0.2)
            await s.start()
            with mock.patch.object(session, "PATIENCE", patience):
                await asyncio.wait_for(s.run("show running-config"), 5)
        with self.assertRaisesRegex(session.SessionError, "did not finish its answer in time"):
            asyncio.run(go(2))

    def test_a_long_answer_may_take_longer_than_a_silence(self):
        class Slow(FakeIOS):
            async def read(self, n):
                await asyncio.sleep(0.05)
                return await super().read(n)

        async def go():
            s = session.Session(Slow(running="line\n" * 20, chunk=10), timeout=0.2)
            await s.start()
            return await s.run("show running-config")
        self.assertEqual(asyncio.run(go()).output.count("line"), 20)

    def test_each_kind_of_answer_has_its_limit(self):
        async def limit(silence):
            return session.Session._end(silence) - asyncio.get_running_loop().time()
        for silence, whole in ((15, 60), (60, 240), (120, 240)):
            self.assertAlmostEqual(asyncio.run(limit(silence)), whole, delta=1)

    def test_benign_warning_can_be_excluded(self):
        fake = FakeIOS(errors={"spanning-tree portfast": "%Warning: portfast should only be enabled on ports"})
        pred = lambda l: session.is_error(l) and "portfast should only" not in l
        _, failed = run_push(fake, ["interface Te1/0/1", " spanning-tree portfast", " exit"], pred)
        self.assertEqual(failed, set())


# lab_cfg() sends no IGMP keys, so snooping is off on its VLANs: IOS shows only that, in the "no" form.
IGMP_OFF = ("no ip igmp snooping vlan 1", "no ip igmp snooping vlan 30")


def running_config(blocks, top=("spanning-tree mode rapid-pvst", "spanning-tree extend system-id", "lldp run")
                   + IGMP_OFF):
    """A running config as IOS 16.12 prints it: defaults left out, the lines in IOS's own order."""
    out = ["Building configuration...", "", "Current configuration : 9509 bytes", "!", "version 16.12",
           "hostname sw1", "!"] + list(top) + ["!"]
    for name, lines in blocks.items():
        out += [f"interface {name}"] + [f" {l}" for l in lines] + ["!"]
    return "\n".join(out + ["end"])


VLANS = """VLAN Name                             Status    Ports
---- -------------------------------- --------- -------------------------------
1    default                          active    Te1/0/1, Te1/0/2
30   VLAN0030                         active
1002 fddi-default                     act/unsup
"""

# What the 12-port lab switch showed for a port the agent had configured as a trunk with native 1, tagged 30.
TRUNK_SHOWN = ["switchport trunk allowed vlan 1,30", "switchport mode trunk", "switchport nonegotiate"]


def lab_cfg():
    return every_port(12) + "\n".join(["switch.vlan.1.id=1", "switch.vlan.1.mode=untagged", "switch.vlan.2.id=30",
                                       "switch.vlan.2.mode=tagged", "switch.stp.status=enabled", "switch.stp.version=rstp",
                                       "switch.stp.priority=32768"])


class CompareTest(unittest.TestCase):
    def desired(self):
        return cisco.render(cisco.parse_cfg(lab_cfg()), PORTS_12)[0]

    def test_ios_defaults_are_not_drift(self):
        desired = self.desired()
        running = running_config({p: TRUNK_SHOWN for p in PORTS_12})
        self.assertEqual(drift.diff(desired, running, VLANS), {})

    def test_access_port_with_defaults_left_out(self):
        want = ["no description", "switchport mode access", "switchport nonegotiate", "switchport access vlan 1",
                "no switchport trunk native vlan", "no switchport trunk allowed vlan", "speed auto", "duplex auto"]
        self.assertEqual(drift.compare(want, ["switchport mode access", "switchport nonegotiate"]), [])

    def test_vlan_lists_compare_as_sets(self):
        want = ["switchport trunk allowed vlan " + ",".join(str(v) for v in [1, 20, 21, 22, 30] + list(range(100, 111)))]
        self.assertEqual(drift.compare(want, ["switchport trunk allowed vlan 1,20-22,30,100-110"]), [])
        self.assertEqual(drift.compare(["switchport trunk allowed vlan 2,5,50,53"],
                                       ["switchport trunk allowed vlan 2,5", "switchport trunk allowed vlan add 50,53"]), [])
        self.assertEqual(drift.compare(["no switchport trunk allowed vlan"], []), [])

    def test_hand_changes_are_found(self):
        desired = self.desired()
        blocks = {p: TRUNK_SHOWN for p in PORTS_12}
        blocks["TenGigabitEthernet1/0/12"] = ["description by hand", "switchport access vlan 30",
                                              "switchport mode access", "switchport nonegotiate", "speed 100"]
        found = drift.diff(desired, running_config(blocks), VLANS)
        self.assertEqual(list(found), ["TenGigabitEthernet1/0/12"])
        text = " | ".join(found["TenGigabitEthernet1/0/12"])
        for word in ("description: switch has by hand", "switchport mode: switch has access, wanted trunk",
                     "switchport access vlan: switch has 30", "switchport trunk allowed vlan: switch has the IOS default, wanted 1,30"):
            self.assertIn(word, text)
        # Only that block is pushed again, whole.
        cmds = cisco.commands(desired, drift.repair_base(desired, found))
        self.assertEqual(cmds[0], "interface TenGigabitEthernet1/0/12")
        self.assertEqual(cmds[1:-1], [f" {l}" for l in desired["TenGigabitEthernet1/0/12"]])

    def test_unmanaged_lines_are_not_drift(self):
        desired = self.desired()
        blocks = {p: TRUNK_SHOWN for p in PORTS_12}
        blocks["TenGigabitEthernet1/0/1"] = TRUNK_SHOWN + ["no cdp enable", "no lldp transmit"]
        self.assertEqual(drift.diff(desired, running_config(blocks), VLANS), {})

    def test_missing_vlan_and_global_line(self):
        desired = self.desired()
        running = running_config({p: TRUNK_SHOWN for p in PORTS_12}, top=("spanning-tree mode rapid-pvst",) + IGMP_OFF)
        found = drift.diff(desired, running, VLANS.replace("30   VLAN0030", "31   VLAN0031"))
        self.assertEqual(sorted(found["global"]), ["missing: lldp run", "missing: vlan 30"])
        self.assertEqual(cisco.commands(desired, drift.repair_base(desired, found)), ["lldp run", "vlan 30"])

    def test_lines_ios_rewrites(self):
        # As the 12XS showed them after the agent's push.
        want = {"monitor": ["monitor session 11 source interface TenGigabitEthernet2/0/8 both",
                            "monitor session 11 destination interface TenGigabitEthernet2/0/11"],
                "TenGigabitEthernet2/0/7": ["switchport mode trunk", "switchport trunk native vlan 1",
                                            "switchport port-security mac-address 02:00:00:00:00:07 vlan 1",
                                            "switchport port-security mac-address 02:00:00:00:00:07 vlan 30"]}
        run = running_config({"TenGigabitEthernet2/0/7": [
            "switchport mode trunk", "switchport port-security mac-address 0200.0000.0007",
            "switchport port-security mac-address 0200.0000.0007 vlan 30"]},
            top=["monitor session 11 source interface Te2/0/8", "monitor session 11 destination interface Te2/0/11"])
        self.assertEqual(drift.diff(want, run, VLANS), {})
        storm = {"Te1/0/5": ["storm-control broadcast level 10", "storm-control multicast level pps 200"]}
        shown = running_config({"Te1/0/5": ["storm-control broadcast level 10.00", "storm-control multicast level pps 200"]})
        self.assertEqual(drift.diff(storm, shown, VLANS), {})
        native30 = {"Te1/0/7": ["switchport trunk native vlan 30", "switchport port-security mac-address 02:00:00:00:00:17 vlan 30",
                                "switchport port-security mac-address 02:00:00:00:00:17 vlan 1"]}
        shown = running_config({"Te1/0/7": ["switchport trunk native vlan 30", "switchport port-security mac-address 0200.0000.0017 vlan 1",
                                            "switchport port-security mac-address 0200.0000.0017"]})
        self.assertEqual(drift.diff(native30, shown, VLANS), {})
        run2 = run.replace("Te2/0/8", "Te2/0/9").replace(" vlan 30", " vlan 40")
        self.assertEqual(set(drift.diff(want, run2, VLANS)), {"monitor", "TenGigabitEthernet2/0/7"})

    def test_lines_ios_shows_only_when_off(self):
        # IGMP snooping per VLAN is on by default and shown only as "no ..."; system mtu 1500 is never shown.
        want = {"global": ["system mtu 1500", "ip igmp snooping vlan 1"]}
        self.assertEqual(drift.diff(want, running_config({}, top=()), VLANS), {})
        off = running_config({}, top=["no ip igmp snooping vlan 1", "system mtu 9198"])
        self.assertEqual(sorted(drift.diff(want, off, VLANS)["global"]),
                         ["missing: ip igmp snooping vlan 1", "system mtu: switch has 9198, wanted the IOS default"])

    def test_priority_and_sub_mode_blocks(self):
        want = ["spanning-tree mst configuration", " name unifi", " revision 1", " exit", "spanning-tree mode mst",
                "spanning-tree mst 0 priority 4096", "no spanning-tree vlan 1-4094 priority"]
        top = ["spanning-tree mode mst", "spanning-tree mst 0 priority 4096", "spanning-tree mst configuration"]
        run = running_config({}, top=top).replace("spanning-tree mst configuration",
                                                  "spanning-tree mst configuration\n name unifi\n revision 1")
        self.assertEqual(drift.diff({"@stp": want}, run, VLANS), {})
        default = ["spanning-tree mode mst", "spanning-tree mst 0 priority 32768"]   # IOS leaves the default out
        self.assertEqual(drift.diff({"@stp": default}, running_config({}, top=["spanning-tree mode mst"]), VLANS), {})
        run2 = run.replace("spanning-tree mode mst", "spanning-tree mode mst\nspanning-tree vlan 1-4094 priority 8192")
        self.assertEqual(drift.diff({"@stp": want}, run2, VLANS),
                         {"@stp": ["spanning-tree vlan 1-4094 priority: switch has 8192, wanted the IOS default"]})

    def test_udm_fixture_matches_its_own_ios_view(self):
        # A 26-port render against a running config written the way IOS shows each of its blocks.
        ports = cisco.expand_ports("Gi1/0/1-24,Te1/1/3-4")
        desired = cisco.render(cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt")), ports)[0]
        blocks = {}
        for name in ports:
            shown = []
            for l in desired[name]:
                if l.startswith("no ") or l in ("speed auto", "duplex auto", "switchport access vlan 1"):
                    continue
                if l.startswith("switchport trunk allowed vlan "):
                    l = "switchport trunk allowed vlan " + ",".join(session.vlan_ranges(session.vlan_ids(l.split()[-1])))
                shown.append(l)
            blocks[name] = shown
        vlans = "\n".join(f"{l.split()[1]}   VLAN   active" for l in desired["global"] if l.startswith("vlan "))
        # IOS shows a default-on line only in its "no" form, and no other "no" line.
        top = [l for k, ls in desired.items() if not drift.is_interface(k) for l in ls
               if not l.startswith("vlan ") and not drift.DEFAULT_ON.fullmatch(l)
               and (not l.startswith("no ") or drift.DEFAULT_ON.fullmatch(l[3:]))] + ["spanning-tree extend system-id"]
        self.assertEqual(drift.diff(desired, running_config(blocks, top=top), vlans + "\n1 default active"), {})


class RecordTest(unittest.TestCase):
    def test_failed_block_keeps_its_old_record(self):
        desired = {"global": ["lldp run", "vlan 30"], "Gi1/0/1": ["description new"], "Gi1/0/2": ["description b"]}
        old = {"global": ["lldp run"], "Gi1/0/1": ["description old"], "Gi1/0/2": ["description a"]}
        rec = drift.merge_record(desired, old, {"Gi1/0/1"})
        self.assertEqual(rec, {"global": ["lldp run", "vlan 30"], "Gi1/0/1": ["description old"],
                               "Gi1/0/2": ["description b"]})
        rec = drift.merge_record(desired, old, {"top"})
        self.assertEqual(rec["global"], ["lldp run"])
        self.assertEqual(rec["Gi1/0/1"], ["description new"])
        # A block never applied before stays out of the record.
        self.assertNotIn("Gi1/0/3", drift.merge_record({"global": [], "Gi1/0/3": ["x"]}, {}, {"Gi1/0/3"}))


class BootTest(unittest.TestCase):
    def test_uptime_ignores_a_wrong_clock(self):
        d = {"current-time": "2026-12-21T03:18:26+00:00", "boot-time": "2026-12-21T01:01:12+00:00"}
        self.assertEqual(drift.uptime(d), 2 * 3600 + 17 * 60 + 14)

    def test_reboot_seen_across_agent_restarts(self):
        with tempfile.TemporaryDirectory() as d:
            now = 1_800_000_000
            w = drift.BootWatch(d)
            self.assertFalse(w.observe(3600, now))            # first sight: nothing to compare with
            self.assertFalse(w.observe(3660 + 30, now + 60))   # 30 s of jitter is no reboot
            w2 = drift.BootWatch(d)                            # the agent restarts
            self.assertFalse(w2.observe(7200, now + 3600))
            self.assertTrue(w2.observe(300, now + 7200))      # booted 5 minutes ago
            self.assertFalse(drift.BootWatch(d).observe(360, now + 7260))


class RepairsTest(unittest.TestCase):
    def test_same_drift_after_a_push_is_left_alone(self):
        r = drift.Repairs()
        desired = {"Gi1/0/1": ["x"]}
        found = {"Gi1/0/1": ["missing: x"]}
        fresh, stuck = r.filter(desired, found)
        self.assertEqual((fresh, stuck), (found, {}))
        r.pushed(desired, fresh)
        self.assertEqual(r.filter(desired, found), ({}, found))   # reported once
        self.assertEqual(r.filter(desired, found), ({}, {}))      # then quiet
        self.assertEqual(r.filter({"Gi1/0/1": ["y"]}, found)[0], found)   # new desired lines: try again

    def test_a_refused_line_belongs_to_its_own_block(self):
        # Every global block counts as failed then, but the type 6 key IOS took is not one it refused.
        desired = {"global": ["qos queue-softmax-multiplier 1200"], "@dot1x": ["radius server unifi-1", " key 0 s"]}
        found = {"global": [drift.Diff("qos", "value")], "@dot1x": [drift.Diff("missing: key s", "missing", line="key s")]}
        r = drift.Repairs()
        r.pushed(desired, found, {"top"}, ["qos queue-softmax-multiplier 1200"])
        self.assertEqual(r.refused(desired, found), set())
        r.pushed(desired, found, {"top"}, ["radius server unifi-1"])
        self.assertEqual(r.refused(desired, found), {"@dot1x"})


class BackendTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        env = {"CISCO_HOST": "192.0.2.10", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te1/0/1-12",
               "CISCO_APPLY": "1", "CISCO_VERIFY_MIN": "10", "FIRST_PUSH": "apply"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)
        self.env.stop()
        self.dir.cleanup()

    def backend(self, fake):
        b = cisco.CiscoBackend(self.dir.name)

        class Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def create_process(self, **kw):
                return fake
        b._connect = lambda: Conn()
        return b

    def record(self, b):
        with open(b.applied_file) as fh:
            return json.load(fh)

    def test_push_error_keeps_old_record_for_that_port_only(self):
        fake = FakeIOS(errors={"description bad": "% Unrecognized command"})
        b = self.backend(fake)
        cfg = lab_cfg() + "\nswitch.port.3.name=bad"
        self.assertFalse(b.apply(cfg))
        rec = self.record(b)
        self.assertEqual(rec["TenGigabitEthernet1/0/3"], [])   # the switch's lines (none): sent again
        self.assertIn("TenGigabitEthernet1/0/4", rec)
        # Next config: only the refused port is sent again.
        cmds = cisco.commands(cisco.render(cisco.parse_cfg(cfg), b.ports)[0], rec)
        self.assertEqual(cmds[0], "interface TenGigabitEthernet1/0/3")
        self.assertEqual(sum(c.startswith("interface") for c in cmds), 1)

    def test_save_only_after_a_clean_push(self):
        with mock.patch.dict(os.environ, {"CISCO_SAVE": "1"}):
            fake = FakeIOS()
            self.assertTrue(self.backend(fake).apply(lab_cfg()))
            self.assertIn("write memory", fake.typed)
            fake = FakeIOS(errors={"vlan 30": "% bad"})
            self.backend(fake).apply(lab_cfg())
            self.assertNotIn("write memory", fake.typed)
        fake = FakeIOS()
        self.backend(fake).apply(lab_cfg())
        self.assertNotIn("write memory", fake.typed)

    def test_reboot_compares_with_the_startup_config_and_pushes_the_difference(self):
        b = self.backend(FakeIOS())
        b.apply(lab_cfg())
        self.assertTrue(os.path.exists(b.applied_file))
        os.utime(b.applied_file, (time.time() - 3600, time.time() - 3600))   # pushed an hour ago
        b.boot.observe(7200, time.time() - 600)
        sysdata = {"current-time": "2026-12-21T03:00:00+00:00", "boot-time": "2026-12-21T02:56:00+00:00"}
        b.rc.get = lambda path: {"Cisco-IOS-XE-device-hardware-oper:device-system-data": sysdata}
        b._read_lldp = lambda: []
        b.system()
        self.assertTrue(b._reapply)
        # The switch came back with none of it (an empty running config here): every block is pushed again.
        fake = FakeIOS()
        b._connect = self.backend(fake)._connect
        b.tick()
        self.assertEqual(sum(c.startswith("interface") for c in fake.typed), 12)
        self.assertFalse(b._reapply)

    def test_a_dry_run_configures_nothing(self):
        fake = FakeIOS()
        with mock.patch.dict(os.environ, {"CISCO_APPLY": "0"}):
            b = self.backend(fake)
        logging.disable(logging.NOTSET)
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(lab_cfg()))
        self.assertIn("(dry run)", "\n".join(logs.output))   # there was something to send
        self.assertIn("show running-config", fake.typed)
        self.assertNotIn("configure terminal", fake.typed)
        self.assertEqual(fake.sent, [])
        self.assertFalse(os.path.exists(b.applied_file))

    def test_a_dry_run_keeps_listing_what_it_would_send_after_a_drift_check(self):
        # A dry run's drift check pushes nothing: the repair memory must not make a later apply say "nothing to
        # change" while the switch still differs.
        with mock.patch.dict(os.environ, {"CISCO_APPLY": "0"}):
            b = self.backend(FakeIOS())
        desired = cisco.render(cisco.parse_cfg(lab_cfg()), b.ports)[0]
        live = ("", "1    default    active\n")
        b.repairs.pushed(desired, drift.diff(desired, *live))
        logging.disable(logging.NOTSET)
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b._reconcile(desired, live))
        text = "\n".join(logs.output)
        self.assertIn("(dry run)", text)
        self.assertNotIn("nothing to change", text)

    def test_boot_from_the_agents_own_reload_is_not_pushed_twice(self):
        # cisco_cmd.py reloaded the switch and pushes everything once it answers: no second full push.
        b = self.backend(FakeIOS())
        b.boot.observe(7200, time.time() - 600)
        b.cmd.reloaded_at = time.time() - 300
        b.apply(lab_cfg())
        sysdata = {"current-time": "2026-12-21T03:00:00+00:00", "boot-time": "2026-12-21T02:56:00+00:00"}
        b.rc.get = lambda path: {"Cisco-IOS-XE-device-hardware-oper:device-system-data": sysdata}
        b._read_lldp = lambda: []
        b.system()
        self.assertTrue(os.path.exists(b.applied_file))
        self.assertFalse(b._reapply)

    def restarted(self):
        """A backend whose switch the agent has reloaded with lab_cfg() on it, and which answers again."""
        b = self.backend(FakeIOS())
        b.apply(lab_cfg())
        fake = FakeIOS()   # up again without any of it
        b._connect = self.backend(fake)._connect
        b.rc.get = lambda path: {}
        b.cmd.reapply_at = time.time() - 1
        return b, fake

    def test_the_config_is_pushed_after_the_agents_own_reload(self):
        b, fake = self.restarted()
        b.tick()
        self.assertEqual(sum(c.startswith("interface") for c in fake.typed), 12)
        self.assertIsNone(b.cmd.reapply_at)

    def test_a_config_from_before_a_forget_or_adoption_is_not_pushed_after_the_reload(self):
        for policy in ("apply", "hold"):
            for event in ("forgotten", "adopted"):
                with self.subTest(event, policy=policy), mock.patch.dict(os.environ, {"FIRST_PUSH": policy}):
                    b, fake = self.restarted()
                    getattr(b, event)()
                    held = b.first.held
                    b.tick()
                    self.assertEqual(fake.typed, [])
                    self.assertEqual(b.first.held, held)

    def test_a_push_after_the_reload_that_breaks_off_is_tried_again(self):
        b, fake = self.restarted()
        with mock.patch.object(b, "apply", return_value=None):
            b.tick()
        self.assertEqual(fake.typed, [])
        b.tick()
        self.assertEqual(sum(c.startswith("interface") for c in fake.typed), 12)

    LLDP = {"Cisco-IOS-XE-lldp-oper:lldp-entries": {"lldp-intf-details": [{"if-name": PORTS_12[0], "lldp-neighbor-details": [
        {"chassis-id": "0200.0000.0009", "chassis-id-type": "chassis-mac", "port-id": "1"}]}]}}
    BOOTED = {"Cisco-IOS-XE-device-hardware-oper:device-system-data":
              {"current-time": "2026-12-21T03:00:00+00:00", "boot-time": "2026-12-21T02:56:00+00:00"}}

    def test_a_failed_read_is_logged_once_and_hides_nothing_else(self):
        b, broken = self.backend(FakeIOS()), set()

        def get(path):
            if any(word in path for word in broken):
                raise OSError("timed out")
            return self.LLDP if "lldp" in path else self.BOOTED if "device-system-data" in path else {}
        b.rc.get = get
        b.system()
        self.assertEqual((b.lldp()[0]["chassis_id"], b.system()["uptime"]), ("02:00:00:00:00:09", 240))
        logging.disable(logging.NOTSET)
        for broken, words, times in (({"lldp", "system-data", "cpu", "memory"}, "not read (OSError: timed out)", 4), ((), "read again", 4)):
            with self.assertLogs("dragoman", "INFO") as logs:
                for _ in range(3):
                    b._sys_t = 0
                    b.system()
            self.assertEqual(sum(words in line for line in logs.output), times, logs.output)
            self.assertEqual(len(b.lldp()), 1)            # the last neighbours stay
        self.assertEqual(b.system()["uptime"], 240)

    def test_a_boot_counts_when_its_time_cannot_be_kept(self):
        b = self.backend(FakeIOS())
        b.boot.observe(7200, time.time() - 600)
        b.rc.get = lambda path: self.BOOTED if "device-system-data" in path else {}
        with mock.patch("cisco_drift.os.replace", side_effect=OSError("disk full")):
            b.system()
        self.assertTrue(b._reapply)

    def test_push_after_an_unseen_boot_does_not_hide_it(self):
        # Switch and agent came back together; the startup apply pushed one change before the first uptime read.
        # The switch runs its startup config, so everything is pushed again.
        b = self.backend(FakeIOS())
        b.boot.observe(7200, time.time() - 600)
        b.apply(lab_cfg())
        sysdata = {"current-time": "2026-12-21T03:00:00+00:00", "boot-time": "2026-12-21T02:56:00+00:00"}
        b.rc.get = lambda path: {"Cisco-IOS-XE-device-hardware-oper:device-system-data": sysdata}
        b._read_lldp = lambda: []
        b.system()
        self.assertTrue(b._reapply)

    def test_verify_pushes_only_the_drifted_port(self):
        blocks = {p: TRUNK_SHOWN for p in PORTS_12}
        blocks["TenGigabitEthernet1/0/5"] = ["description by hand"] + TRUNK_SHOWN
        fake = FakeIOS(running=running_config(blocks), width=511)
        b = self.backend(fake)
        b._cfg = lab_cfg()
        b._show = lambda cmds: asyncio.sleep(0, [running_config(blocks), VLANS, ""])
        b.verify()
        pushed_ifs = [t for t in fake.typed if t.startswith("interface")]
        self.assertEqual(pushed_ifs, ["interface TenGigabitEthernet1/0/5"])
        self.assertIn("no description", fake.sent)
        # The same drift right after a clean push is not pushed again.
        fake.typed.clear()
        b.verify()
        self.assertEqual(fake.typed, [])

    def test_broken_session_is_tried_again(self):
        blocks = {p: TRUNK_SHOWN for p in PORTS_12}
        blocks["TenGigabitEthernet1/0/5"] = ["description by hand"] + TRUNK_SHOWN
        b = self.backend(FakeIOS(hang_on="no description"))
        b._cfg = lab_cfg()
        b._show = lambda cmds: asyncio.sleep(0, [running_config(blocks), VLANS, ""])
        b.ssh_timeout = 0.3
        b.verify()
        self.assertFalse(os.path.exists(b.applied_file))   # nothing recorded
        fake = FakeIOS()
        b._connect = self.backend(fake)._connect
        b.verify()
        self.assertIn("interface TenGigabitEthernet1/0/5", fake.typed)

    def test_a_switch_that_opens_no_shell_does_not_hold_the_agent(self):
        class Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def create_process(self, **kw):
                await asyncio.sleep(5)
        b = self.backend(None)
        b._connect, b.ssh_timeout = Conn, 0.1
        began = time.monotonic()
        self.assertIsNone(b.apply(lab_cfg()))
        self.assertLess(time.monotonic() - began, 4)

    def refusing(self, *refused, more=""):
        """A backend whose switch refuses the lines `refused`, after a config, a drift check and the config again, now with
        another name on port 1; and the two results."""
        cfg = lab_cfg() + "\nswitch.dot1x.status=enabled\nswitch.port.3.dot1x.mode=auto\nswitch.vlan.2.port.3.mode=exclude" + more
        fake = FakeIOS(errors={l: "% Invalid input detected at '^' marker." for l in refused}, width=511)
        with mock.patch.dict(os.environ, {"CISCO_UPLINK": "12"}):
            b = self.backend(fake)
        live = {p: [] for p in PORTS_12}
        b._show = lambda cmds: asyncio.sleep(0, [running_config(live), VLANS, ""])
        first = b.apply(cfg)
        # What the switch took, as its running config then shows it.
        desired = cisco.render(cisco.parse_cfg(cfg), PORTS_12, uplink=12)[0]
        for p in PORTS_12:
            live[p] = [l for l in desired[p] if l not in refused and not l.startswith("no ")]
        b.verify()
        fake.typed.clear()
        return b, fake, first, b.apply(cfg + "\nswitch.port.1.name=door")

    def test_a_port_ios_refuses_to_close_is_never_reported_as_closed(self):
        b, fake, first, again = self.refusing("authentication port-control auto", "authentication host-mode multi-host")
        self.assertEqual((first, again), (False, False))
        self.assertIn("interface TenGigabitEthernet1/0/1", fake.typed)       # the rest is still sent
        self.assertNotIn("interface TenGigabitEthernet1/0/3", fake.typed)    # what IOS refuses is not
        self.assertNotIn("authentication port-control auto", self.record(b)["TenGigabitEthernet1/0/3"])
        self.assertEqual(b._dot1x_fields(3, "TenGigabitEthernet1/0/3", b._applied()),
                         {"dot1x_mode": "force_auth", "dot1x_status": "authorized"})

    def test_a_refused_line_that_guards_nothing_does_not_hold_the_config_back(self):
        _, _, first, again = self.refusing("spanning-tree portfast")
        self.assertEqual((first, again), (False, True))
        storm = "\nswitch.port.3.stormctrl.status=enabled\nswitch.port.3.stormctrl.type=rate\nswitch.port.3.stormctrl.bcast=100"
        _, _, first, again = self.refusing("storm-control broadcast level pps 100", more=storm)   # a limit, not a guard
        self.assertEqual((first, again), (False, True))

    def test_dhcp_snooping_ios_refuses_to_start_is_never_reported_as_on(self):
        b, fake, first, again = self.refusing("ip dhcp snooping", more="\nswitch.dhcp_snoop.status=enabled")
        self.assertEqual((first, again), (False, False))
        self.assertIn("interface TenGigabitEthernet1/0/1", fake.typed)       # the rest is still sent
        self.assertNotIn("ip dhcp snooping", fake.typed)                     # what IOS refuses is not
        self.assertNotIn("ip dhcp snooping", self.record(b).get("late", []))

    def test_dhcp_snooping_held_back_for_its_trusted_port_is_never_reported_as_on(self):
        # Whatever line of the uplink IOS refuses, snooping does not start: the port it trusts must be set first.
        for line in ("ip dhcp snooping trust", "switchport nonegotiate"):
            b, fake, first, again = self.refusing(line, more="\nswitch.dhcp_snoop.status=enabled")
            self.assertEqual((first, again), (False, False), line)
            self.assertNotIn("ip dhcp snooping", fake.typed)
            self.assertNotIn("ip dhcp snooping", self.record(b).get("late", []))

    def test_verify_dry_run_sends_nothing(self):
        with mock.patch.dict(os.environ, {"CISCO_APPLY": "0"}):
            fake = FakeIOS()
            b = self.backend(fake)
            b._cfg = lab_cfg()
            b._show = lambda cmds: asyncio.sleep(0, [running_config({}), VLANS, ""])
            with self.assertLogs("dragoman.cisco", "INFO") as logs:
                logging.disable(logging.NOTSET)
                b.verify()
            self.assertEqual(fake.typed, [])
            self.assertTrue(any("is not in the running config" in m for m in logs.output))
            self.assertTrue(any("(dry run)" in m for m in logs.output))


if __name__ == "__main__":
    unittest.main()

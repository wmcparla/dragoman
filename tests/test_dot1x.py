"""802.1X and RADIUS (agent/cisco_dot1x.py, docs/cisco.md "802.1X"). The keys are those a lab controller (Network
10.6.109) sent to a simulated switch claiming 802.1X; addresses and secrets are made up."""
import asyncio
import logging
import os
import tempfile
import unittest
from unittest import mock

from tests.test_drift import FakeIOS
from tests.util import fixture
import cisco
import cisco_drift as drift
import cisco_dot1x as dot1x
import cisco_session as session

PORTS = cisco.expand_ports("Te2/0/1-12")
SECRET = "Xq7vLp2mRt9w"
ON = f"""switch.dot1x.status=enabled
switch.dot1x.dynvlan=disabled
switch.radius.auth.1.ip=192.0.2.10
switch.radius.auth.1.port=1812
switch.radius.auth.1.secret={SECRET}
switch.dot1x.guest_vlan=30
switch.port.1.dot1x.mode=auto
switch.port.2.dot1x.mode=multi_host
switch.port.3.dot1x.mode=mac_based
switch.port.3.dot1x.idle_timeout=600
switch.port.4.dot1x.mode=force_unauthorized
switch.vlan.2.port.2.mode=exclude
switch.vlan.2.port.3.mode=exclude
"""
OFF = "switch.dot1x.status=disabled"


def cfg_text(extra=ON, more=""):
    text = fixture("system_cfg_usaggpro_lab.txt").replace("switch.dot1x.status=disabled\n", "")
    for p in range(5, 13):
        if "dot1x.status=enabled" in extra:
            text += f"switch.port.{p}.dot1x.mode=force_authorized\n"
    return text + extra + more


def render(extra=ON, more="", **kw):
    kw.setdefault("uplink", 12)   # without an uplink no port gets 802.1X (test_no_uplink_no_dot1x)
    return cisco.render(cisco.parse_cfg(cfg_text(extra, more)), PORTS, **kw)


# What 16.12 shows after the agent's push (seen on the 3850-12XS): the key in clear without its type (no
# service password-encryption), the trailing space after the authorization line.
RUNNING = f"""aaa new-model
aaa group server radius unifi
 server name unifi-1
aaa authentication login default local
aaa authentication dot1x default group unifi
aaa authorization exec default local
aaa session-id common
dot1x system-auth-control
radius server unifi-1
 address ipv4 192.0.2.10 auth-port 1812 acct-port 1813
 key {SECRET}
"""


class RenderTest(unittest.TestCase):
    def test_parse(self):
        d = cisco.parse_cfg(cfg_text())["dot1x"]
        self.assertEqual((d["enabled"], d["dynvlan"], d["guest_vlan"]), (True, False, 30))
        self.assertEqual(d["servers"], [{"ip": "192.0.2.10", "port": "1812", "secret": SECRET}])
        self.assertIsNone(cisco.parse_cfg("switch.vlan.1.id=1")["dot1x"])

    def test_global_block(self):
        desired, _ = render()
        self.assertEqual(desired["@dot1x"], [
            "radius server unifi-1", " address ipv4 192.0.2.10 auth-port 1812 acct-port 1813", f" key 0 {SECRET}",
            " exit", "aaa group server radius unifi", " server name unifi-1", " exit",
            "aaa authentication dot1x default group unifi",
            "mab request format attribute 1 groupsize 12 separator - uppercase", "dot1x system-auth-control"])

    def test_radius_vlan_needs_authorization(self):
        desired, _ = render(ON.replace("dynvlan=disabled", "dynvlan=enabled"))
        self.assertIn("aaa authorization network default group unifi", desired["@dot1x"])

    def test_vrf_and_source(self):
        desired, _ = render(radius=("Mgmt-vrf", "GigabitEthernet0/0"))
        block = desired["@dot1x"]
        i = block.index("aaa group server radius unifi")
        self.assertEqual(block[i + 1:i + 5], [" server name unifi-1", " ip vrf forwarding Mgmt-vrf",
                                              " ip radius source-interface GigabitEthernet0/0", " exit"])
        with self.assertRaises(ValueError):
            dot1x.settings(vrf="Mgmt vrf", source="")

    def test_port_modes(self):
        desired, _ = render()
        auto, multi, mac, closed = (desired[f"TenGigabitEthernet2/0/{i}"] for i in (1, 2, 3, 4))
        self.assertIn("authentication host-mode multi-host", auto)        # Credentials: one host opens the port
        self.assertIn("authentication host-mode multi-auth", multi)       # Multiple Credentials: each host
        self.assertIn("authentication host-mode multi-auth", mac)
        self.assertIn("mab", mac)
        self.assertIn("authentication timer inactivity 600", mac)
        self.assertNotIn("mab", multi)
        for lines in (auto, multi, mac):
            self.assertIn("authentication port-control auto", lines)
            self.assertIn("authentication periodic", lines)
            self.assertEqual(lines[-1], "dot1x pae authenticator")
        self.assertEqual([l for l in closed if "authentication" in l or "dot1x" in l],
                         ["authentication port-control force-unauthorized", "dot1x pae authenticator"])
        self.assertFalse([l for l in desired["TenGigabitEthernet2/0/5"] if "authentication" in l or "dot1x" in l])

    def test_unauthorized_vlan_on_access_ports_only(self):
        desired, notes = render()
        self.assertIn("authentication event fail action authorize vlan 30", desired["TenGigabitEthernet2/0/3"])
        self.assertIn("authentication event no-response action authorize vlan 30", desired["TenGigabitEthernet2/0/2"])
        self.assertFalse([l for l in desired["TenGigabitEthernet2/0/1"] if "event" in l])   # a trunk
        self.assertTrue(any("port 1: 802.1X Unauthorized VLAN 30 not set on a trunk" in n for n in notes))
        _, notes = render(ON.replace("guest_vlan=30", "guest_vlan=99"))
        self.assertTrue(any("Unauthorized VLAN 99 is not one of the site's VLANs" in n for n in notes))

    def test_no_mab_format_without_a_mac_port(self):
        desired, _ = render(ON.replace("dot1x.mode=mac_based", "dot1x.mode=auto"))
        self.assertFalse([l for l in desired["@dot1x"] if l.startswith("mab")])

    def test_no_uplink_no_dot1x(self):
        # Without CISCO_UPLINK any port could be the way up (the reviewed failure: every port closed, the real
        # uplink with them): no port gets 802.1X, and the backend does not claim it at all.
        desired, notes = render(uplink=None)
        self.assertFalse([l for k, v in desired.items() if drift.is_interface(k) for l in v
                          if l.startswith(("authentication", "dot1x", "mab"))])
        self.assertTrue(any("no uplink set (CISCO_UPLINK)" in n for n in notes))
        env = {"CISCO_HOST": "192.0.2.1", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/0/1-12"}
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, env):
            self.assertNotIn("dot1x", cisco.CiscoBackend(state).features)
            with mock.patch.dict(os.environ, {"CISCO_UPLINK": "12"}):
                self.assertIn("dot1x", cisco.CiscoBackend(state).features)

    def test_ports_that_cannot_authenticate(self):
        more = ("switch.port.1.opmode=aggregate\nswitch.port.1.lag=1\nswitch.port.5.opmode=aggregate\n"
                "switch.port.5.lag=1\nswitch.port.4.opmode=mirror\nswitch.port.4.mirror_port=6\n")
        desired, notes = render(more=more)
        for i in (1, 4):
            self.assertFalse([l for l in desired[f"TenGigabitEthernet2/0/{i}"] if "authentication" in l])
        self.assertTrue(any("port 1: 802.1X auto not translated on an aggregated port" in n for n in notes))
        self.assertTrue(any("port 4: 802.1X force_unauthorized not translated on a mirror destination" in n
                            for n in notes))
        desired, notes = render(uplink=2)
        self.assertFalse([l for l in desired["TenGigabitEthernet2/0/2"] if "authentication" in l])
        self.assertTrue(any("on the uplink (CISCO_UPLINK)" in n for n in notes))

    def test_a_secret_ios_cannot_take_is_refused_without_naming_it(self):
        desired, notes = render(ON.replace(SECRET, "abc?def"))
        self.assertFalse([l for l in desired["@dot1x"] if "radius server" in l])
        self.assertIn("aaa authentication dot1x default group unifi", desired["@dot1x"])   # fails closed
        self.assertFalse([n for n in notes if "abc" in n])
        self.assertTrue(any("cannot be typed into IOS" in n for n in notes))

    def test_off_and_silent(self):
        desired, _ = render(OFF)
        self.assertEqual(desired["@dot1x"], ["no dot1x system-auth-control", "no aaa authentication dot1x default"])
        self.assertFalse([l for l in desired["TenGigabitEthernet2/0/1"] if "authentication" in l])
        desired, _ = render("")
        self.assertEqual(desired["@dot1x"], [])
        self.assertEqual(dot1x.block_commands([], RUNNING.splitlines()), [])
        self.assertEqual(dot1x.stale([], drift.parse_running(RUNNING)[1]), [])


class CommandsTest(unittest.TestCase):
    def test_turning_on_sends_the_servers_before_the_ports(self):
        off, _ = render(OFF)
        on, _ = render()
        cmds = cisco.commands(on, off)
        self.assertLess(cmds.index("dot1x system-auth-control"), cmds.index("interface TenGigabitEthernet2/0/1"))
        self.assertNotIn("no aaa authorization network default", cmds)

    def test_turning_off_removes_ports_first_then_the_agents_servers(self):
        on, _ = render(ON.replace("dynvlan=disabled", "dynvlan=enabled"))
        off, _ = render(OFF)
        cmds = cisco.commands(off, on)
        first_global = cmds.index("no dot1x system-auth-control")
        port = cmds.index(" no authentication port-control")
        self.assertLess(port, first_global)
        self.assertEqual(cmds[first_global:first_global + 6], [
            "no dot1x system-auth-control", "no aaa authentication dot1x default",
            "no aaa authorization network default", "no mab request format attribute 1",
            "no aaa group server radius unifi", "no radius server unifi-1"])
        i = cmds.index("interface TenGigabitEthernet2/0/3")
        self.assertEqual(cmds[i + 1:cmds.index(" exit", i)], [
            " no authentication host-mode", " no authentication port-control", " no authentication periodic",
            " no authentication timer reauthenticate", " no mab", " no authentication timer inactivity",
            " no authentication event fail", " no authentication event no-response", " no dot1x pae"])

    def test_changing_a_mode_overwrites_instead_of_removing(self):
        before, _ = render()
        after, _ = render(ON.replace("port.1.dot1x.mode=auto", "port.1.dot1x.mode=multi_host"))
        cmds = cisco.commands(after, before)
        self.assertIn(" authentication host-mode multi-auth", cmds)
        self.assertNotIn(" no authentication host-mode", cmds)

    def test_a_server_that_leaves(self):
        two = ON + "switch.radius.auth.2.ip=192.0.2.11\nswitch.radius.auth.2.port=1812\n" \
                   f"switch.radius.auth.2.secret={SECRET}2\n"
        before, _ = render(two)
        after, _ = render()
        cmds = cisco.commands(after, before)
        i = cmds.index("aaa group server radius unifi")
        self.assertEqual(cmds[i + 1], " no server name unifi-2")
        self.assertEqual(cmds[-1], "no radius server unifi-2")
        self.assertNotIn("no aaa group server radius unifi", cmds)


class DriftTest(unittest.TestCase):
    def ports(self, desired, extra=""):
        out = RUNNING + extra
        for name, lines in desired.items():
            if drift.is_interface(name):
                out += f"interface {name}\n" + "".join(f" {l}\n" for l in lines if not l.startswith("no "))
        return out

    def test_the_switch_as_ios_shows_it_is_clean(self):
        desired, _ = render()
        found = drift.diff({"@dot1x": [l for l in desired["@dot1x"] if not l.startswith("mab")]},
                           RUNNING, "1 default active\n30 v active\n")
        self.assertEqual(found, {})

    def test_type_7_key_is_the_same_key(self):
        desired, _ = render(ON.replace(SECRET, "cisco"))
        running = RUNNING.replace(f" key {SECRET}", " key 7 0822455D0A16")
        block = [l for l in desired["@dot1x"] if not l.startswith("mab")]
        self.assertEqual(drift.diff({"@dot1x": block}, running, ""), {})
        found = drift.diff({"@dot1x": block}, running.replace("0822455D0A16", "020910530E14"), "")
        self.assertIn("@dot1x", found)

    def test_a_stale_server_is_found_and_removed(self):
        desired, _ = render()
        block = desired["@dot1x"]
        running = RUNNING + "radius server unifi-3\n address ipv4 192.0.2.99 auth-port 1812 acct-port 1813\n key x\n" \
                            "aaa authorization network default group unifi \n"
        found = drift.diff({"@dot1x": block}, running, "")
        self.assertIn("unwanted: radius server unifi-3", found["@dot1x"])
        self.assertIn("unwanted: aaa authorization network default group unifi", found["@dot1x"])
        base = drift.repair_base({"@dot1x": block}, found, drift.parse_running(running)[1])
        cmds = cisco.commands({"global": [], "@dot1x": block}, dict(base, **{"global": []}))
        self.assertEqual(cmds[-2:], ["no aaa authorization network default", "no radius server unifi-3"])
        self.assertNotIn("no aaa group server radius unifi", cmds)

    def test_hand_made_port_authentication_is_drift(self):
        desired, _ = render(OFF)
        running = "interface TenGigabitEthernet2/0/7\n authentication port-control auto\n authentication open\n" \
                  " dot1x pae authenticator\n"
        found = drift.diff({"TenGigabitEthernet2/0/7": desired["TenGigabitEthernet2/0/7"], "@dot1x": desired["@dot1x"]},
                           running, "")
        self.assertIn("unwanted: authentication open", found["TenGigabitEthernet2/0/7"])
        self.assertIn("unwanted: dot1x pae", found["TenGigabitEthernet2/0/7"])

    def test_wanted_port_lines_are_not_drift(self):
        desired, _ = render()
        name = "TenGigabitEthernet2/0/3"
        running = f"interface {name}\n" + "".join(f" {l}\n" for l in desired[name] if not l.startswith("no "))
        found = drift.diff({name: desired[name]}, running, "")
        self.assertFalse([d for d in found.get(name, []) if "authentication" in d or "dot1x" in d or "mab" in d])


class SecretTest(unittest.TestCase):
    def test_mask(self):
        dot1x.remember(SECRET)
        self.assertEqual(dot1x.mask(f"  key 0 {SECRET}"), "  key <secret>")
        self.assertEqual(dot1x.mask("drift on @dot1x: radius server unifi-1: missing: key 7 0822455D0A16"),
                         "drift on @dot1x: radius server unifi-1: missing: key <secret>")
        self.assertEqual(dot1x.mask("adoption over SSH: inform url set, new key received"),
                         "adoption over SSH: inform url set, new key received")
        self.assertEqual(dot1x.mask(f"IOS: % something about {SECRET} <- key 0 {SECRET}"),
                         "IOS: % something about <secret> <- key <secret>")

    def test_a_secret_with_a_quote_is_hidden_whole(self):
        for secret in ("ab\\cd'Clear99", "ab\\cd\"Clear99", "0123456789'" + "Clear" * 12):
            self.assertNotIn("Clear", dot1x.mask(f"drift on @dot1x: radius server unifi-1: missing: key {secret}"))
            fake = FakeIOS(hang_on=f"key 0 {secret}")

            async def go():
                s = session.Session(fake, timeout=0.2)
                await s.start()
                await s.run(f" key 0 {secret}")
            dot1x.remember(secret)
            with self.assertRaises(session.SessionError) as caught:
                asyncio.run(go())
            self.assertEqual(dot1x.mask(f"translator: push to sw broke off ({caught.exception}); sent again later"),
                             "translator: push to sw broke off (no answer from the switch after 'key <secret>'); sent again later")

    def test_a_dry_run_logs_no_secret(self):
        env = {"CISCO_HOST": "192.0.2.1", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/0/1-12",
               "CISCO_APPLY": "0", "CISCO_UPLINK": "12"}
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, env):
            b = cisco.CiscoBackend(state)
            b.first.release()
            running = "interface TenGigabitEthernet2/0/1\n radius-wrong\n"
            with mock.patch.object(b, "_read_running", return_value=(running, "1 default active\n")), \
                    self.assertLogs("dragoman.cisco", logging.INFO) as logs:
                b.apply(cfg_text(ON.replace(SECRET, "Zz9-only-here")))
        text = "\n".join(logs.output)
        self.assertIn("radius server unifi-1", text)
        self.assertIn("key <secret>", text)
        self.assertNotIn("Zz9-only-here", text)


class ReportTest(unittest.TestCase):
    SESSIONS = """
Interface                MAC Address    Method  Domain  Status Fg  Session ID
--------------------------------------------------------------------------------------------
Te2/0/1                  0200.0000.0001 dot1x   DATA    Auth        0A0000010000000C00A1B2C3
Te2/0/3                  0200.0000.0003 mab     DATA    Unauth      0A0000010000000D00A1B2C4

Session count = 2
"""

    def test_parse_sessions(self):
        self.assertEqual(dot1x.parse_sessions(self.SESSIONS), {"Te2/0/1": True, "Te2/0/3": False})
        self.assertEqual(dot1x.parse_sessions("No sessions currently exist\n"), {})

    def test_port_fields(self):
        cfg = cisco.parse_cfg(cfg_text())
        desired, _ = render()
        f = lambda i, auth: dot1x.port_fields(cfg["dot1x"], cfg["ports"][i], desired[PORTS[i - 1]], auth)
        self.assertEqual(f(1, True), {"dot1x_mode": "auto", "dot1x_status": "authorized"})
        self.assertEqual(f(2, False), {"dot1x_mode": "auto", "dot1x_status": "unauthorized"})
        self.assertEqual(f(3, None), {"dot1x_mode": "mac_based", "dot1x_status": "unauthorized"})
        self.assertEqual(f(4, None), {"dot1x_mode": "force_unauth", "dot1x_status": "unauthorized"})
        self.assertEqual(f(5, None), {"dot1x_mode": "force_auth", "dot1x_status": "authorized"})
        self.assertEqual(dot1x.port_fields(cfg["dot1x"], cfg["ports"][1], [], True),
                         {"dot1x_mode": "force_auth", "dot1x_status": "authorized"})   # not translated: open
        self.assertEqual(dot1x.port_fields(None, {}, [], None), {"dot1x_mode": "unknown", "dot1x_status": "disabled"})


if __name__ == "__main__":
    unittest.main()

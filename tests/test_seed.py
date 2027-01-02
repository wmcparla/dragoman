"""The first-push hold, seeding the controller from the switch, and reconciling against the running config
(agent/seed.py, agent/cisco_seed.py, agent/controller_api.py, cisco_drift.live_base; docs/seed.md), offline.

Fixtures from a 3850-12XS run against a Network 10.6 lab controller: seed_running_hand.txt is the switch's running
config with a hand configuration on ports 2-7 (interface blocks and the global lines that matter only), and
seed_controller_overrides.json the port overrides the controller stored after the agent seeded them."""
import hashlib
import http.server
import json
import logging
import os
import ssl
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

from tests.util import fixture
from tests.test_drift import FakeIOS, VLANS
from tests.test_pin import _Quiet, self_signed
import cisco
import cisco_drift as drift
import cisco_seed
import controller_api
import dragoman
import lifecycle
import portcfg
import seed

PORTS = cisco.expand_ports("Te2/0/1-12")
RUNNING = fixture("seed_running_hand.txt")
STORED = json.loads(fixture("seed_controller_overrides.json"))
NETS = {int(k): v for k, v in STORED["networks"].items()}


def default_cfg(extra=()):
    """A newly adopted device's config: every port at the controller's defaults (Allow All, edge auto)."""
    return "\n".join(["switch.vlan.1.id=1", "switch.vlan.1.mode=untagged", "switch.vlan.2.id=30",
                      "switch.vlan.2.mode=tagged", "switch.stp.status=enabled", "switch.stp.version=rstp",
                      "switch.stp.priority=32768", "switch.dhcp_snoop.status=enabled"]
                     + [f"switch.port.{i}.stp.edge=auto" for i in range(1, 13)] + list(extra))


# The config the controller sends once the seed is in (the keys as docs/protocol.md lists them per override).
SEEDED = default_cfg([
    "resolv.host.1.name=sw-seed", "switch.stp.priority=8192",
    "switch.port.2.name=seed-access-30", "switch.port.2.pvid=30", "switch.vlan.1.port.2.mode=exclude",
    "switch.vlan.2.port.2.mode=untagged", "switch.port.2.stp.edge=enabled", "switch.port.2.stp.bpdu_guard=enabled",
    "switch.port.3.name=seed-trunk-native30", "switch.port.3.pvid=30", "switch.vlan.1.port.3.mode=tagged",
    "switch.vlan.2.port.3.mode=untagged", "switch.port.3.stp.edge=enabled",
    "switch.port.4.name=seed-off", "switch.port.4.status=disabled", "switch.port.4.port-security=enabled",
    "switch.vlan.1.port.4.mode=exclude", "switch.vlan.2.port.4.mode=exclude",
    "switch.port.5.isolation=enabled", "switch.port.5.stormctrl.status=enabled", "switch.port.5.stormctrl.type=rate",
    "switch.port.5.stormctrl.bcast=2000", "switch.port.5.stormctrl.mcast=3000", "switch.port.5.stp.edge=disabled",
    "switch.port.6.stp.port_mode=disabled",
])


def sections():
    return drift.parse_running(RUNNING)[1]


class PortStateTest(unittest.TestCase):
    def state(self, port):
        return cisco_seed.port_state(sections()[f"interface TenGigabitEthernet2/0/{port}"])

    def test_access_port_with_portfast_and_guard(self):
        st, notes = self.state(2)
        self.assertEqual((st["name"], st["native"], st["tagged"], st["edge"], st["bpdu_guard"]),
                         ("seed-access-30", 30, frozenset(), "enabled", True))
        self.assertEqual(notes, [])

    def test_trunk_with_other_native(self):
        st, _ = self.state(3)
        self.assertEqual((st["native"], st["tagged"], st["edge"]), (30, frozenset({1}), "enabled"))

    def test_shutdown(self):
        self.assertFalse(self.state(4)[0]["enabled"])

    def test_isolation_and_storm_control_as_ios_shortens_it(self):
        st, _ = self.state(5)
        self.assertTrue(st["isolation"])
        self.assertEqual(st["storm"], {"type": "rate", "bcast": 2000, "mcast": 3000})   # shown as pps 2k / 3k

    def test_bpdu_filter_is_stp_off(self):
        st, _ = self.state(6)
        self.assertEqual((st["stp"], st["edge"], st["bpdu_guard"]), (False, "enabled", False))

    def test_trunk_with_only_its_native_vlan_is_noted(self):
        st, notes = self.state(7)
        self.assertEqual(st["tagged"], frozenset())
        self.assertIn("access port", notes[0])

    def test_what_unifi_cannot_say_is_noted(self):
        _, notes = cisco_seed.port_state(["switchport mode access", "switchport port-security",
                                          "storm-control broadcast level pps 100", "storm-control multicast level 5.00",
                                          "storm-control unicast level 10.00", "speed 100"])
        text = " ".join(notes)
        for word in ("fixed MACs", "mixes pps and percent", "unicast", "duplex"):
            self.assertIn(word, text)

    def test_secure_macs_and_forced_speed(self):
        st, notes = cisco_seed.port_state(["switchport mode access", "switchport access vlan 30", "speed 100",
                                           "duplex full", "switchport port-security",
                                           "switchport port-security mac-address 0200.0000.0007"])
        self.assertEqual((st["speed"], st["full_duplex"], st["secure_macs"]), (100, True, ["02:00:00:00:00:07"]))
        self.assertEqual(notes, [])

    def test_dtp_port_is_seeded_as_access_and_noted(self):
        st, notes = cisco_seed.port_state(["switchport access vlan 30"])
        self.assertEqual((st["native"], st["tagged"]), (30, frozenset()))
        self.assertIn("DTP", notes[0])


class OverrideTest(unittest.TestCase):
    def test_a_second_seed_of_what_the_controller_stored_changes_nothing(self):
        # The forms the lab controller stored (it rewrites customize + block_all as native, Allow All on the default
        # network as all, and adds voice_networkconf_id): seeding again from the same switch must write nothing.
        seeds = {}
        for o in STORED["port_overrides"]:
            st, _ = cisco_seed.port_state(sections()[f"interface TenGigabitEthernet2/0/{o['port_idx']}"])
            fields, why = seed.override(st, NETS)
            self.assertIsNone(why)
            seeds[o["port_idx"]] = fields
        # The fixture predates the edge-port keys; the lab controller (10.6.109) stores those as written, so the
        # first seed adds them to every enabled port once and the next one changes nothing.
        first, changed = seed.merged(STORED["port_overrides"], seeds)
        edge = {"port_keepalive_enabled": False, "lldpmed_enabled": True, "egress_rate_limit_kbps_enabled": False,
                "voice_networkconf_id": ""}
        self.assertEqual(changed, [o["port_idx"] for o in STORED["port_overrides"] if o.get("forward") != "disabled"])
        for o in first:
            if o.get("forward") != "disabled":
                self.assertEqual({k: o[k] for k in edge}, edge)
        self.assertEqual(seed.merged(first, seeds)[1], [])

    def test_disabled_port_is_the_web_uis_combination(self):
        fields, _ = seed.override(seed.port_state(enabled=False, name="off"), NETS)
        self.assertEqual(fields, {"name": "off", **seed.DISABLED})

    def test_network_11_stores_the_seeds_forms(self):
        # Read back from a UDM Pro on Network 11.2.51 after the seed's own writes (docs/seed.md): the disabled
        # combination is kept as sent plus voice_networkconf_id, and a forced speed is kept beside the UI's
        # setting_preference (not a key the seed owns), so a second seed of either port writes nothing.
        off, _ = seed.override(seed.port_state(enabled=False), NETS)
        fixed, _ = seed.override(seed.port_state(native=1, tagged=seed.ALL, speed=100), NETS)
        stored = [{"port_idx": 2, **off, "voice_networkconf_id": ""},
                  {"port_idx": 3, "setting_preference": "auto", **fixed}]
        self.assertEqual(seed.merged(stored, {2: off, 3: fixed}), (stored, []))

    def test_tagged_subset_excludes_the_other_networks(self):
        nets = {1: "n1", 30: "n30", 40: "n40"}
        fields, _ = seed.override(seed.port_state(native=1, tagged=frozenset({30})), nets)
        self.assertEqual((fields["forward"], fields["tagged_vlan_mgmt"], fields["excluded_networkconf_ids"]),
                         ("customize", "custom", ["n40"]))

    def test_vlan_that_is_no_network_is_not_seeded(self):
        fields, why = seed.override(seed.port_state(native=1, tagged=frozenset({77})), NETS)
        self.assertIsNone(fields)
        self.assertIn("77", why)
        self.assertIsNone(seed.override(seed.port_state(native=77), NETS)[0])

    def test_tagged_subset_with_unknown_vlan_seeds_known_vlans_and_notes_unknown(self):
        nets = {1: "n1", 30: "n30", 40: "n40"}
        fields, why = seed.override(seed.port_state(native=1, tagged=frozenset({30, 4094})), nets)
        self.assertEqual((fields["forward"], fields["tagged_vlan_mgmt"], fields["excluded_networkconf_ids"]),
                         ("customize", "custom", ["n40"]))
        self.assertIn("4094", why)
        fields, why = seed.override(seed.port_state(native=1, tagged=frozenset({30, 40, 4094})), nets)
        self.assertEqual((fields["forward"], fields["tagged_vlan_mgmt"]), ("all", "auto"))
        self.assertIn("4094", why)
        self.assertIsNone(seed.override(seed.port_state(native=4094, tagged=frozenset({30})), nets)[0])

    def test_trunk_without_a_native_vlan(self):
        nets = {1: "n1", 30: "n30", 40: "n40"}
        for tagged, mgmt, excluded in ((seed.ALL, "auto", None), (frozenset({1, 30, 40}), "auto", None),
                                       (frozenset({30, 40}), "custom", ["n1"])):
            with self.subTest(tagged):
                fields, why = seed.override(seed.port_state(native=None, tagged=tagged, tag_only=True), nets)
                self.assertIsNone(why)
                self.assertEqual((fields["forward"], fields["native_networkconf_id"], fields["tagged_vlan_mgmt"],
                                  fields.get("excluded_networkconf_ids")), ("customize", "", mgmt, excluded))
        # Every network excluded is how the controller stores a port that is off.
        fields, why = seed.override(seed.port_state(native=None, tag_only=True), nets)
        self.assertEqual((fields, why), (None, "it carries no VLAN"))

    def test_trunk_without_a_native_vlan_needs_the_claim(self):
        # The controller refuses it otherwise, and the other ports of the same write with it.
        port = portcfg.Port(native=None, tagged=seed.ALL)
        fields, why = seed.override(portcfg.seed_state(port, {"device-ssh"}), NETS)
        self.assertIsNone(fields)
        self.assertIn("no native VLAN", why)
        self.assertIsNotNone(seed.override(portcfg.seed_state(port, {"vlan-tagging"}), NETS)[0])

    def test_merge_keeps_foreign_keys_and_drops_owned_ones_the_seed_does_not_set(self):
        old = [{"port_idx": 3, "poe_mode": "off", "excluded_networkconf_ids": ["n40"], "portconf_id": "p1"},
               {"port_idx": 9, "name": "other"}]
        new, changed = seed.merged(old, {3: {"forward": "all", "tagged_vlan_mgmt": "auto"}})
        self.assertEqual(changed, [3])
        self.assertEqual(new[0], {"port_idx": 3, "poe_mode": "off", "forward": "all", "tagged_vlan_mgmt": "auto"})
        self.assertEqual(new[1], {"port_idx": 9, "name": "other"})


class HarmlessTest(unittest.TestCase):
    def test_additions(self):
        for line in ("lldp run", "vlan 30", "switchport nonegotiate", "errdisable recovery cause bpduguard"):
            self.assertTrue(cisco_seed.harmless(drift.Diff("x", "missing", line=line), {1}))
        self.assertFalse(cisco_seed.harmless(drift.Diff("x", "missing", line="spanning-tree portfast"), {1}))
        self.assertFalse(cisco_seed.harmless(drift.Diff("x", "unwanted", line="shutdown"), {1}))

    def test_allowed_list_narrowed_only_by_vlans_the_switch_lacks(self):
        d = drift.compare(["switchport trunk allowed vlan 1,30"], [])[0]   # the switch allows all (IOS default)
        self.assertTrue(cisco_seed.harmless(d, {1, 30, 1002, 1003}))      # 1002-1005 never carry traffic
        self.assertFalse(cisco_seed.harmless(d, {1, 30, 40}))             # VLAN 40 would lose this trunk
        widened = drift.compare(["switchport trunk allowed vlan 1,30"], ["switchport trunk allowed vlan 1"])[0]
        self.assertFalse(cisco_seed.harmless(widened, {1, 30}))


class FakeController:
    def __init__(self, record):
        self.record, self.puts = record, []

    def device(self, mac):
        return self.record if self.record and self.record["mac"] == mac else None

    def networks(self):
        return dict(NETS)

    def update_device(self, device_id, fields):
        self.puts.append(fields)
        self.record.update(fields)


class SeederTest(unittest.TestCase):
    MAC = "02:00:00:00:5e:01"

    def seeder(self, **rec):
        record = {"mac": self.MAC, "_id": "d1", "adopted": True, "name": "USW Pro Aggregation", "stp_priority": 32768,
                  "port_overrides": [], **rec}
        c = FakeController(record)
        return seed.Seeder(c, self.MAC.upper()), c

    def test_writes_ports_and_device_settings_once(self):
        s, c = self.seeder()
        ports = {2: seed.port_state(native=30, name="a")}
        done, notes = s.seed(ports, {"stp_priority": 8192, "name": "sw-seed"})
        self.assertEqual(done, ["ports 2", "stp_priority 8192", "name sw-seed"])
        self.assertEqual(c.puts[0]["port_overrides"][0]["native_networkconf_id"], "net-30")
        # The controller rewrote nothing here, but even if it had: the same seed is not written twice in a row.
        c.record["port_overrides"][0]["forward"] = "something-else"
        self.assertEqual(s.seed(ports, {"stp_priority": 8192}), ([], []))
        self.assertEqual(len(c.puts), 1)

    def test_unknown_vlan_is_a_note_and_nothing_is_written(self):
        s, c = self.seeder()
        done, notes = s.seed({4: seed.port_state(native=77)})
        self.assertEqual((done, c.puts), ([], []))
        self.assertIn("port 4: native VLAN 77", notes[0])

    def test_left_out_tagged_vlan_is_noted_once(self):
        s, c = self.seeder()
        ports = {3: seed.port_state(native=1, tagged=frozenset({30, 4094}))}
        done, notes = s.seed(ports)
        self.assertEqual(done, ["ports 3"])
        self.assertEqual(
            (c.puts[0]["port_overrides"][0]["forward"], c.puts[0]["port_overrides"][0]["tagged_vlan_mgmt"]),
            ("all", "auto"),
        )
        self.assertEqual(len(notes), 1)
        self.assertIn("port 3:", notes[0])
        self.assertIn("4094", notes[0])
        self.assertEqual(s.seed(ports), ([], []))
        self.assertEqual(len(c.puts), 1)

    def test_left_out_tagged_vlan_note_retries_when_update_fails(self):
        s, c = self.seeder()
        ports = {3: seed.port_state(native=1, tagged=frozenset({30, 4094}))}
        real_update = c.update_device

        def fail_once(device_id, fields):
            c.update_device = real_update
            raise controller_api.APIError("transient")

        c.update_device = fail_once
        self.assertRaises(controller_api.APIError, s.seed, ports)
        done, notes = s.seed(ports)
        self.assertEqual(done, ["ports 3"])
        self.assertEqual(len(notes), 1)
        self.assertIn("4094", notes[0])
        self.assertEqual(s.seed(ports), ([], []))

    def test_device_not_adopted_or_missing(self):
        s, _ = self.seeder(adopted=False)
        self.assertRaises(LookupError, s.seed, {})
        s, c = self.seeder()
        c.record["mac"] = "02:00:00:00:00:99"
        self.assertRaises(LookupError, s.seed, {})


class FirstPushTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def test_existing_agent_is_not_held_new_one_is(self):
        self.assertFalse(seed.FirstPush(self.dir.name, has_record=True).held)
        self.assertTrue(seed.FirstPush(self.dir.name, has_record=False).held)

    def test_adoption_and_release_persist(self):
        f = seed.FirstPush(self.dir.name, has_record=True)
        f.adopted()
        self.assertTrue(seed.FirstPush(self.dir.name, has_record=True).held)
        f.release()
        self.assertFalse(seed.FirstPush(self.dir.name, has_record=False).held)

    def test_policy(self):
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "apply"}):
            f = seed.FirstPush(self.dir.name, has_record=False)
            f.adopted()
            self.assertFalse(f.held)
        self.assertFalse(seed.FirstPush(self.dir.name, has_record=False).held)   # switched to hold later: no mark
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "maybe"}):
            self.assertRaises(ValueError, seed.FirstPush, self.dir.name, False)


class ControllerApiTest(unittest.TestCase):
    def test_from_env(self):
        self.assertIsNone(controller_api.Controller.from_env({}))
        c = controller_api.Controller.from_env({"CONTROLLER_URL": "https://ctl.example:443", "CONTROLLER_API_KEY": "k"})
        self.assertEqual((c.site, c.prefix), ("default", "/proxy/network"))
        c = controller_api.Controller.from_env({"CONTROLLER_URL": "https://ctl.example:8443", "CONTROLLER_USER": "u",
                                                "CONTROLLER_PASS": "p", "CONTROLLER_SITE": "lab"})
        self.assertEqual((c.site, c.prefix), ("lab", ""))
        for bad in ({"CONTROLLER_URL": "https://x"},
                    {"CONTROLLER_URL": "https://x", "CONTROLLER_API_KEY": "k", "CONTROLLER_USER": "u",
                     "CONTROLLER_PASS": "p"},
                    {"CONTROLLER_URL": "https://x", "CONTROLLER_USER": "u"},
                    {"CONTROLLER_URL": "ctl.example", "CONTROLLER_API_KEY": "k"}):
            self.assertRaises(ValueError, controller_api.Controller.from_env, bad)

    def test_cookie_login_and_one_retry_on_an_expired_session(self):
        c = controller_api.Controller("https://ctl.example:8443", "default", user="u", password="p")
        calls, expired = [], [False]

        def request(method, path, body=None):
            calls.append(path)
            if path.endswith("stat/device") and expired[0]:
                expired[0] = False
                raise urllib.error.HTTPError(path, 401, "expired", {}, None)
            return {"meta": {"rc": "ok"}, "data": [{"mac": "02:00:00:00:5e:01", "_id": "d1"}]}
        c._request = request
        self.assertEqual(c.device("02:00:00:00:5E:01")["_id"], "d1")
        self.assertEqual(calls, ["/api/login", "/api/s/default/stat/device"])
        calls.clear()
        expired[0] = True
        self.assertEqual(c.device("02:00:00:00:5e:01")["_id"], "d1")
        self.assertEqual(calls, ["/api/s/default/stat/device", "/api/login", "/api/s/default/stat/device"])

    def test_refusal_names_the_controllers_message(self):
        c = controller_api.Controller("https://ctl.example", "default", api_key="k")
        c._request = lambda *a, **k: {"meta": {"rc": "error", "msg": "api.err.Invalid"}}
        with self.assertRaisesRegex(controller_api.APIError, "api.err.Invalid"):
            c.update_device("d1", {"name": "x"})
        self.assertRaises(controller_api.APIError, c.update_device, "", {})

    def test_a_site_name_that_is_none_is_refused(self):
        c = controller_api.Controller("https://ctl.example", "default", api_key="k")
        c._request = lambda *a, **k: {"meta": {"rc": "ok"}, "data": [{"name": "default", "desc": "Home"}, {"name": "x1y2z3a4"}]}
        self.assertEqual(c.sites(), [("default", "Home"), ("x1y2z3a4", "x1y2z3a4")])
        for bad in ("\nFIRST_PUSH=apply", "a/../b", "a b", "x" * 65):
            c._request = lambda *a, **k: {"meta": {"rc": "ok"}, "data": [{"name": bad, "desc": "Default"}]}
            with self.assertRaisesRegex(controller_api.APIError, "no site's short name", msg=repr(bad)):
                c.sites()

    def test_networks_map_vlans_and_skip_wan(self):
        c = controller_api.Controller("https://ctl.example", "default", api_key="k")
        c._request = lambda *a, **k: {"meta": {"rc": "ok"}, "data": [
            {"_id": "a", "purpose": "corporate", "vlan": None, "vlan_enabled": False},
            {"_id": "b", "purpose": "vlan-only", "vlan": 30, "vlan_enabled": True},
            {"_id": "c", "purpose": "wan", "vlan": 99},
            {"_id": "d", "purpose": "guest", "vlan": "40"}]}
        self.assertEqual(c.networks(), {1: "a", 30: "b", 40: "d"})


class _ApiHandler(http.server.BaseHTTPRequestHandler):
    keys = []

    def do_GET(self):
        _ApiHandler.keys.append(self.headers.get("X-API-KEY"))
        body = json.dumps({"meta": {"rc": "ok"}, "data": [{"mac": "02:00:00:00:5e:01", "_id": "d1"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class ControllerPinTest(unittest.TestCase):
    """CONTROLLER_PIN against a real HTTPS server on 127.0.0.1 with a self-signed certificate, as a UniFi OS console
    presents (made for another name than the address the agent uses)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        _ApiHandler.keys = []
        self.httpd = _Quiet(("127.0.0.1", 0), _ApiHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cert, key = self_signed(self.tmp.name, "console.invalid")
        ctx.load_cert_chain(cert, key)
        with open(cert) as fh:
            self.digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(fh.read())).hexdigest()
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def test_the_pinned_certificate_is_accepted_whatever_its_name(self):
        pin = ":".join(self.digest[i:i + 2] for i in range(0, 64, 2)).upper()   # as openssl prints it
        c = controller_api.Controller.from_env({"CONTROLLER_URL": self.url, "CONTROLLER_API_KEY": "k",
                                                "CONTROLLER_PIN": pin})
        self.assertEqual(c.device("02:00:00:00:5e:01")["_id"], "d1")
        self.assertEqual(_ApiHandler.keys, ["k"])

    def test_another_certificate_is_refused_before_the_key_is_sent(self):
        c = controller_api.Controller(self.url, "default", api_key="k", pin="ab" * 32)
        with self.assertRaisesRegex(controller_api.APIError, "not the pinned"):
            c.device("02:00:00:00:5e:01")
        self.assertEqual(_ApiHandler.keys, [])

    def test_without_a_pin_the_self_signed_certificate_fails_verification(self):
        c = controller_api.Controller(self.url, "default", api_key="k")
        self.assertRaises(controller_api.APIError, c.device, "02:00:00:00:5e:01")
        self.assertEqual(_ApiHandler.keys, [])

    def test_pin_settings(self):
        base = {"CONTROLLER_URL": self.url, "CONTROLLER_API_KEY": "k"}
        for bad in ({"CONTROLLER_PIN": "12:34"}, {"CONTROLLER_PIN": "zz" * 32},
                    {"CONTROLLER_PIN": self.digest, "CONTROLLER_INSECURE": "1"},
                    {"CONTROLLER_PIN": self.digest, "CONTROLLER_CA": "/x.pem"}):
            self.assertRaises(ValueError, controller_api.Controller.from_env, {**base, **bad})


class BackendHoldTest(unittest.TestCase):
    MAC = "02:00:00:00:5e:01"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        env = {"CISCO_HOST": "192.0.2.10", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/0/1-12",
               "CISCO_APPLY": "1", "CISCO_UPLINK": "12", "INFORM_URL": "http://192.0.2.5:8080/inform"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)
        self.env.stop()
        self.dir.cleanup()

    def backend(self, running=RUNNING):
        b = cisco.CiscoBackend(self.dir.name, mac=self.MAC)
        self.fake = FakeIOS(host="sw-seed", width=511)

        class Conn:
            async def __aenter__(s):
                return s

            async def __aexit__(s, *a):
                return False

            async def create_process(s, **kw):
                return self.fake
        b._connect = lambda: Conn()
        b._read_running = lambda: (running, VLANS)
        self.ctl = FakeController({"mac": self.MAC, "_id": "d1", "adopted": True, "name": "USW Pro Aggregation",
                                   "stp_priority": 32768, "port_overrides": []})
        b.seeder = seed.Seeder(self.ctl, self.MAC)
        return b

    def test_new_agent_holds_and_seeds_instead_of_pushing(self):
        b = self.backend()
        self.assertTrue(b.first.held)
        self.assertEqual(b.apply(default_cfg()), lifecycle.HELD)
        self.assertEqual(self.fake.typed, [])   # no session to the switch's CLI at all
        put = self.ctl.puts[0]
        self.assertEqual([o["port_idx"] for o in put["port_overrides"]], [2, 3, 4, 5, 6, 7])
        self.assertEqual((put["stp_priority"], put["name"]), (8192, "sw-seed"))
        self.assertTrue(b.first.held)
        self.assertFalse(os.path.exists(b.applied_file))
        b.verify()                              # no drift repair while held either
        self.assertEqual(self.fake.typed, [])

    def test_held_while_a_difference_remains_then_released_with_only_harmless_lines(self):
        b = self.backend()
        b.apply(SEEDED)   # port 7 is a trunk with only VLAN 1: UniFi can only say "access port"
        self.assertTrue(b.first.held)
        self.assertEqual(self.fake.typed, [])
        b._read_running = lambda: (RUNNING.replace(" switchport trunk allowed vlan 1\n",
                                                   " switchport trunk allowed vlan 1,30\n"), VLANS)
        self.assertTrue(b.apply(SEEDED))
        self.assertFalse(b.first.held)
        sent = [t.strip() for t in self.fake.typed]
        self.assertIn("errdisable recovery cause bpduguard", sent)   # port 2's BPDU guard recovery: harmless
        self.assertFalse([t for t in sent if t.startswith("interface")])
        self.assertTrue(os.path.exists(b.applied_file))

    def test_held_config_is_not_reported_as_applied(self):
        # While held the controller must show Provisioning: otherwise every change the operator makes is
        # acknowledged and never reaches the switch, with nothing in the UI to say so.
        b = self.backend()
        state = {"cfgversion": "old"}
        cfg = lifecycle.ConfigApply(state)
        ok, error = lifecycle.apply_result(b.apply(default_cfg()))
        cfg.done("new", ok, error, now=0)
        self.assertEqual(cfg.report()["cfgversion"], "old")
        self.assertIn("held", cfg.report()["commit_errors"])

    def test_a_dry_run_is_not_shown_as_provisioning(self):
        b = self.backend()
        b.apply_enabled = False
        self.assertIs(b.apply(default_cfg()), True)
        self.assertTrue(b.first.held)
        self.assertEqual(self.fake.typed, [])
        self.assertTrue(self.ctl.puts)          # and seeded all the same
        b.apply_enabled = True
        self.assertEqual(b.apply(default_cfg()), lifecycle.HELD)

    def test_release_removes_nothing_the_earlier_adoption_made(self):
        # Found in review: the release push was built with the earlier adoption's applied record, so it removed
        # VLANs and SPAN sessions that record named and the new config lacks: lines the hold check never showed.
        b = self.backend()
        b._write_record({"global": ["lldp run", "vlan 50"],
                         "monitor": ["monitor session 1 source interface TenGigabitEthernet2/0/8 both",
                                     "monitor session 1 destination interface TenGigabitEthernet2/0/9"]})
        b.first.adopted()
        running = (RUNNING.replace(" switchport trunk allowed vlan 1\n", " switchport trunk allowed vlan 1,30\n")
                   + "\nmonitor session 1 source interface Te2/0/8\nmonitor session 1 destination interface Te2/0/9\n")
        vlans = VLANS + "50   VLAN0050                         active\n"
        b._read_running = lambda: (running, vlans)
        self.assertTrue(b.apply(SEEDED))
        self.assertFalse(b.first.held)
        sent = [t.strip() for t in self.fake.typed]
        self.assertNotIn("no vlan 50", sent)
        self.assertNotIn("no monitor session 1", sent)
        self.assertNotIn("vlan 50", b._applied()["global"])   # from now on, VLAN 50 counts as made by hand

    def test_vlan_list_without_vlan_1_holds(self):
        b = self.backend()
        b._read_running = lambda: (RUNNING.replace(" switchport trunk allowed vlan 1\n",
                                                   " switchport trunk allowed vlan 1,30\n"), "")
        self.assertEqual(b.apply(SEEDED), lifecycle.HELD)
        self.assertTrue(b.first.held)
        self.assertEqual(self.fake.typed, [])

    def test_adoption_holds_again(self):
        b = self.backend()
        b.first.release()
        b.adopted()
        self.assertTrue(b.first.held)

    def test_config_of_the_earlier_adoption_is_not_checked_after_a_new_one(self):
        # The switch runs the config it had before a Forget: checked against the switch it would release the hold
        # (found on the 12XS: the held check ran on it a second after set-adopt and decided not to seed the name).
        b = self.backend(running=RUNNING)
        b._cfg = SEEDED
        b.first.release()
        b.adopted()
        b._reconcile = mock.Mock()
        b.tick()
        b._reconcile.assert_not_called()
        self.assertTrue(b.first.held)

    def test_unreadable_switch_sends_nothing(self):
        b = self.backend()

        def broken():
            raise OSError("no route")
        b._read_running = broken
        self.assertIsNone(b.apply(default_cfg()))
        self.assertEqual((self.fake.typed, self.ctl.puts), ([], []))

    def test_factory_adoption_while_applying_only_into_the_own_controller(self):
        b = cisco.CiscoBackend(self.dir.name)
        self.assertIsNone(b.adopt_guard("factory", "http://192.0.2.5:8080/inform"))
        self.assertIn("INFORM_URL", b.adopt_guard("factory", "http://198.51.100.7:8080/inform"))
        self.assertIn("INFORM_URL", b.adopt_guard("factory", "http://192.0.2.5:8081/inform"))
        self.assertIsNone(b.adopt_guard("site", "http://198.51.100.7:8080/inform"))
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "apply"}):
            b = cisco.CiscoBackend(self.dir.name)
            self.assertIn("FIRST_PUSH", b.adopt_guard("factory", "http://192.0.2.5:8080/inform"))


class MixedPriorityTest(unittest.TestCase):
    def test_different_priorities_per_vlan_are_not_seeded(self):
        top = ["hostname sw", "spanning-tree vlan 1 priority 4096", "spanning-tree vlan 20 priority 61440"]
        self.assertIsNone(cisco_seed.device_state(top, "rapid-pvst")["stp_priority"])
        self.assertEqual(cisco_seed.device_state(top[:2], "rapid-pvst")["stp_priority"], 4096)
        running = "\n".join(top) + "\n"
        found = {"@stp": [drift.Diff("spanning-tree vlan 1 priority: 4096, want 32768", "value",
                                       key="spanning-tree vlan 1 priority", have="4096", want="32768")]}
        ports, device, notes = cisco_seed.plan(found, running, PORTS, "rapid-pvst")
        self.assertNotIn("stp_priority", device)
        self.assertTrue(any("per VLAN" in n for n in notes))


class LiveBaseTest(unittest.TestCase):
    def test_controller_change_is_compared_with_the_switch_not_the_record(self):
        desired = cisco.render(cisco.parse_cfg(default_cfg()), PORTS, uplink=12)[0]
        running = RUNNING.replace("interface TenGigabitEthernet2/0/2", "interface TenGigabitEthernet2/0/2\n"
                                  " description typed by hand")
        # An empty record: what is pushed comes from comparing with the switch; only the hand-made ports differ.
        base = drift.live_base(desired, running, VLANS, {})
        cmds = cisco.commands(desired, base)
        pushed = {c for c in cmds if c.startswith("interface")}   # port 5's policy removals come first, apart
        self.assertEqual(pushed, {f"interface TenGigabitEthernet2/0/{i}" for i in range(2, 8)})
        self.assertIn(" no storm-control broadcast level", cmds)   # from the switch's lines, not from a record

    def test_record_says_what_the_agent_may_remove(self):
        desired = {"global": ["lldp run"], "monitor": [], "TenGigabitEthernet2/0/1": ["no description"]}
        running = "\n".join(["hostname sw", "lldp run", "monitor session 3 source interface Te2/0/2",
                             "monitor session 3 destination interface Te2/0/3",
                             "monitor session 9 source interface Te2/0/4",
                             "monitor session 9 destination interface Te2/0/5",
                             "interface Port-channel4", " switchport mode trunk", "!",
                             "interface TenGigabitEthernet2/0/1", "!"])
        vlans = VLANS + "40   VLAN0040                         active\n50   VLAN0050                         active\n"
        record = {"global": ["lldp run", "vlan 30", "vlan 40"], "Port-channel4": ["switchport mode trunk"],
                  "monitor": ["monitor session 3 source interface TenGigabitEthernet2/0/2 both",
                              "monitor session 3 destination interface TenGigabitEthernet2/0/3"]}
        cmds = cisco.commands(desired, drift.live_base(desired, running, vlans, record))
        self.assertIn("no vlan 30", cmds)          # the agent made it, the controller dropped it
        self.assertIn("no vlan 40", cmds)
        self.assertNotIn("no vlan 50", cmds)       # made by hand: not the agent's to remove
        self.assertIn("no interface Port-channel4", cmds)
        self.assertIn("no monitor session 3", cmds)
        self.assertNotIn("no monitor session 9", cmds)   # a session made by hand stays

    def test_members_leave_before_a_dropped_channel_goes(self):
        # Found on the 12XS: with the members' blocks unchanged, `no interface Port-channel1` came alone, and IOS
        # shut both members. Each member must drop its channel-group (and get its no shutdown) first.
        members = ("TenGigabitEthernet2/0/10", "TenGigabitEthernet2/0/11")
        desired = {"global": ["lldp run"], "monitor": [],
                   **{m: ["no description", "switchport mode trunk", "no shutdown"] for m in members}}
        running = "\n".join(["lldp run", "interface Port-channel1", " switchport mode trunk", "!"] + [
            l for m in members for l in (f"interface {m}", " switchport mode trunk", " channel-group 1 mode active",
                                         "!")])
        record = {"global": ["lldp run"], "Port-channel1": ["switchport mode trunk"],
                  **{m: ["no description", "switchport mode trunk", "no shutdown", "channel-group 1 mode active"]
                     for m in members}}
        cmds = cisco.commands(desired, drift.live_base(desired, running, VLANS, record))
        for m in members:
            i = cmds.index(f"interface {m}")
            self.assertEqual(cmds[i + 1], " no channel-group")
            self.assertLess(i, cmds.index("no interface Port-channel1"))
        self.assertEqual(cmds[-1], "no interface Port-channel1")

    def test_wanted_span_session_the_switch_runs_is_left_alone(self):
        want = ["monitor session 3 source interface TenGigabitEthernet2/0/2 both",
                "monitor session 3 destination interface TenGigabitEthernet2/0/3"]
        desired = {"global": [], "monitor": want}
        running = "monitor session 3 source interface Te2/0/2\nmonitor session 3 destination interface Te2/0/3\n"
        self.assertEqual(cisco.commands(desired, drift.live_base(desired, running, VLANS, {})), [])


class AgentAdoptionHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for p in (mock.patch.object(dragoman, "STATE_DIR", self.tmp.name),
                  mock.patch.object(dragoman, "STATE_FILE", os.path.join(self.tmp.name, "state.json"))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_adoption_over_the_inform_alone_tells_the_backend(self):
        backend = mock.Mock(**{"adopt_guard.return_value": None})
        state = {"authkey": dragoman.inform.DEFAULT_KEY, "cfgversion": "?", "adopted": False,
                 "inform_url": "http://192.0.2.5:8080/inform"}
        reply = {"_type": "setparam", "mgmt_cfg": "authkey=" + "1" * 32 + "\ncfgversion=abc\n"}
        dragoman.handle(reply, state, backend)
        backend.adopted.assert_called_once_with()
        dragoman.handle(reply, state, backend)   # already adopted: a new key alone is no adoption
        backend.adopted.assert_called_once_with()

    def test_a_new_adoption_drops_the_earlier_config(self):
        saved = os.path.join(self.tmp.name, "system_cfg.txt")
        with open(saved, "w") as fh:
            fh.write("switch.port.1.name=from the forgotten adoption\n")
        state = {"authkey": "1" * 32, "cfgversion": "old", "adopted": True, "pending_cfg": {"cfgversion": "old"}}
        dragoman.adopted(mock.Mock(), state)
        self.assertFalse(os.path.exists(saved))
        self.assertEqual(state["cfgversion"], "?")
        self.assertNotIn("pending_cfg", state)


class DeviceVlansOffCiscoTest(unittest.TestCase):
    def test_cisco_seed_and_backend_leave_vlans_off(self):
        running = "\n".join([
            "hostname sw",
            "lldp run",
            "no ip igmp snooping vlan 1",
            "no ip igmp snooping vlan 30",
            "spanning-tree mode rapid-pvst",
            "ip dhcp snooping vlan 1,30",
            "no ip dhcp snooping information option",
            "ip dhcp snooping",
            "interface TenGigabitEthernet2/0/1",
            " switchport mode access",
            " switchport nonegotiate",
            " switchport access vlan 4094",
            " spanning-tree portfast",
            "!",
            "interface TenGigabitEthernet2/0/2",
            " switchport mode trunk",
            " switchport nonegotiate",
            " switchport trunk native vlan 4094",
            " switchport trunk allowed vlan 1,30,4094",
            " spanning-tree portfast trunk",
            "!",
            "interface TenGigabitEthernet2/0/3",
            " switchport mode trunk",
            " switchport nonegotiate",
            " switchport trunk native vlan 1",
            " switchport trunk allowed vlan 1,30,4094",
            "!",
            "interface TenGigabitEthernet2/0/4",
            " switchport mode trunk",
            " switchport nonegotiate",
            " switchport trunk native vlan 1",
            " switchport trunk allowed vlan 1,4094",
            "!",
            *[f"interface TenGigabitEthernet2/0/{i}\n switchport mode access\n switchport nonegotiate\n switchport access vlan 1\n!"
              for i in range(5, 12)],
            "interface TenGigabitEthernet2/0/12",
            " switchport mode access",
            " switchport nonegotiate",
            " switchport access vlan 1",
            " ip dhcp snooping trust",
            "!",
        ])
        vlans = VLANS + "4094 VLAN4094                         active\n"
        # port_state excludes 4094 from tagged
        st3, _ = cisco_seed.port_state(drift.parse_running(running)[1]["interface TenGigabitEthernet2/0/3"], off=frozenset({4094}))
        self.assertEqual(st3["tagged"], frozenset({30}))
        st4, _ = cisco_seed.port_state(drift.parse_running(running)[1]["interface TenGigabitEthernet2/0/4"], off=frozenset({4094}))
        self.assertEqual(st4["tagged"], frozenset())

        # leave_vlans keeps 4094 on port 3 & 4 even if UniFi asks for access on port 4, and leaves ports 1 & 2 out
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "CISCO_HOST": "192.0.2.10", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/0/1-12",
                "CISCO_UPLINK": "12", "FIRST_PUSH": "hold", "DEVICE_VLANS_OFF": "4094"}):
            b = cisco.CiscoBackend(tmp)
            b.seeder = mock.Mock()
            b.seeder.seed.return_value = (["ports 3"], [])
            b._read_running = lambda: (running, vlans)
            b.adopted()
            # First push with port 3 as access 1 -> held because port 3 has tagged 30 (4094 is ignored); port 1 & 2 left alone, port 4 matches access 1
            cfg_unifi = default_cfg([
                "resolv.host.1.name=sw",
                *[f"switch.port.{i}.stp.edge=disabled" for i in range(1, 13)],
                *[f"switch.port.{i}.pvid=1" for i in range(1, 13)],
                *[f"switch.vlan.1.port.{i}.mode=untagged" for i in range(1, 13)],
                *[f"switch.vlan.2.port.{i}.mode=exclude" for i in range(1, 13)],
            ])
            self.assertIs(b.apply(cfg_unifi), True)   # dry run returns True while held
            self.assertTrue(b.first.held)
            seeded, _ = b.seeder.seed.call_args[0]
            self.assertEqual(list(seeded), [3])
            self.assertEqual(seeded[3]["tagged"], frozenset({30}))

            # Now UniFi matches port 3 as trunk native 1 tagged 30 -> hold releases!
            cfg_match = cfg_unifi.replace("switch.vlan.2.port.3.mode=exclude", "switch.vlan.2.port.3.mode=tagged")
            self.assertIs(b.apply(cfg_match), True)
            self.assertFalse(b.first.held)

            # Even when pushed afterwards with port 3 set to access 1, 4094 is never removed from port 3
            desired = b._render(cfg_unifi)[0]
            left = cisco_seed.leave_vlans(desired, running, drift.parse_vlans(vlans), b.ports, frozenset({4094}))
            self.assertNotIn("TenGigabitEthernet2/0/1", left)
            self.assertNotIn("TenGigabitEthernet2/0/2", left)
            self.assertIn("switchport mode trunk", left["TenGigabitEthernet2/0/3"])
            self.assertIn("switchport trunk allowed vlan 1,4094", left["TenGigabitEthernet2/0/3"])

            # UniFi asking to put access port 5 into ignored VLAN 4094 keeps port 5 on switch's native VLAN 1
            cfg_want_4094 = cfg_unifi.replace("switch.port.5.pvid=1", "switch.port.5.pvid=4094")
            left2 = cisco_seed.leave_vlans(b._render(cfg_want_4094)[0], running, drift.parse_vlans(vlans), b.ports, frozenset({4094}))
            self.assertIn("switchport access vlan 1", left2["TenGigabitEthernet2/0/5"])
            self.assertNotIn("vlan 4094", left2["global"])

    def test_cisco_verify_and_log_once_with_vlans_off(self):
        running = "\n".join([
            "hostname sw",
            "lldp run",
            "no ip igmp snooping vlan 1",
            "no ip igmp snooping vlan 30",
            "spanning-tree mode rapid-pvst",
            "ip dhcp snooping vlan 1,30",
            "no ip dhcp snooping information option",
            "ip dhcp snooping",
            "interface TenGigabitEthernet2/0/1",
            " switchport mode access",
            " switchport nonegotiate",
            " switchport access vlan 4094",
            "!",
            "interface TenGigabitEthernet2/0/2",
            " switchport mode trunk",
            " switchport nonegotiate",
            " switchport trunk native vlan 1",
            " switchport trunk allowed vlan 1,4094",
            "!",
            *[f"interface TenGigabitEthernet2/0/{i}\n switchport mode access\n switchport nonegotiate\n switchport access vlan 1\n!"
              for i in range(3, 12)],
            "interface TenGigabitEthernet2/0/12",
            " switchport mode access",
            " switchport nonegotiate",
            " switchport access vlan 1",
            " ip dhcp snooping trust",
            "!",
        ])
        vlans = VLANS + "4094 VLAN4094                         active\n"
        cfg_unifi = default_cfg([
            "resolv.host.1.name=sw",
            *[f"switch.port.{i}.stp.edge=disabled" for i in range(1, 13)],
            *[f"switch.port.{i}.pvid=1" for i in range(1, 13)],
            *[f"switch.vlan.1.port.{i}.mode=untagged" for i in range(1, 13)],
            *[f"switch.vlan.2.port.{i}.mode=exclude" for i in range(1, 13)],
        ])
        for apply_val in ("0", "1"):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                    "CISCO_HOST": "192.0.2.10", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/0/1-12",
                    "CISCO_UPLINK": "12", "FIRST_PUSH": "apply", "CISCO_APPLY": apply_val, "DEVICE_VLANS_OFF": "4094"}):
                b = cisco.CiscoBackend(tmp)
                b._read_running = lambda: (running, vlans)
                b._send = mock.Mock(return_value=True)
                b._cfg = cfg_unifi
                with self.assertLogs("dragoman.cisco", "INFO") as logs1:
                    b.verify()
                b._send.assert_not_called()
                self.assertIn("drift: 192.0.2.10 runs the controller's config", "\n".join(logs1.output))
                self.assertIn("ports 1: native VLAN is in DEVICE_VLANS_OFF", "\n".join(logs1.output))
                self.assertIn("ports 2: VLANs in DEVICE_VLANS_OFF stay on those ports", "\n".join(logs1.output))
                with self.assertLogs("dragoman.cisco", "INFO") as logs2:
                    b.verify()
                    cisco.log.info("sentinel")
                b._send.assert_not_called()
                self.assertNotIn("DEVICE_VLANS_OFF", "\n".join(logs2.output))

    def test_cisco_seed_leave_vlans_port_channel_svi_and_voice(self):
        running = "\n".join([
            "interface TenGigabitEthernet2/0/1",
            " switchport mode trunk",
            " switchport nonegotiate",
            " switchport trunk native vlan 1",
            " switchport trunk allowed vlan 1,4094",
            "!",
            "interface TenGigabitEthernet2/0/2",
            " switchport mode access",
            " switchport nonegotiate",
            " switchport access vlan 1",
            " switchport voice vlan 4094",
            "!",
            "interface Port-channel1",
            " switchport mode trunk",
            " switchport nonegotiate",
            " switchport trunk native vlan 1",
            " switchport trunk allowed vlan 1,4094",
            "!",
            "interface Port-channel2",
            " switchport mode access",
            " switchport nonegotiate",
            " switchport access vlan 4094",
            "!",
        ])
        vlans = VLANS + "4094 VLAN4094                         active\n"
        desired = {
            "global": ["vlan 1", "vlan 20"],
            "TenGigabitEthernet2/0/1": ["switchport mode access", "switchport nonegotiate", "switchport access vlan 1",
                                        "no switchport trunk native vlan", "no switchport trunk allowed vlan",
                                        "switchport voice vlan 20", "spanning-tree portfast"],
            "TenGigabitEthernet2/0/2": ["switchport mode access", "switchport nonegotiate", "switchport access vlan 1",
                                        "no switchport trunk native vlan", "no switchport trunk allowed vlan",
                                        "no switchport voice vlan"],
            "Port-channel1": ["switchport mode access", "switchport nonegotiate", "switchport access vlan 1",
                              "no switchport trunk native vlan", "no switchport trunk allowed vlan"],
            "Port-channel2": ["switchport mode access", "switchport nonegotiate", "switchport access vlan 1"],
            "Vlan4094": ["ip address 192.0.2.1 255.255.255.0"],
        }
        notes = []
        left = cisco_seed.leave_vlans(
            desired, running, drift.parse_vlans(vlans),
            ["TenGigabitEthernet2/0/1", "TenGigabitEthernet2/0/2"], frozenset({4094}), notes)
        # Port-channel1 keeps 4094; Port-channel2 (native 4094) is left out; Vlan4094 SVI is untouched
        self.assertIn("switchport trunk allowed vlan 1,4094", left["Port-channel1"])
        self.assertNotIn("Port-channel2", left)
        self.assertEqual(left["Vlan4094"], ["ip address 192.0.2.1 255.255.255.0"])
        # Access+voice port promoted to trunk strips switchport voice vlan 20 and includes 20 in allowed
        p1 = left["TenGigabitEthernet2/0/1"]
        self.assertIn("switchport mode trunk", p1)
        self.assertIn("switchport trunk allowed vlan 1,20,4094", p1)
        self.assertNotIn("switchport voice vlan 20", p1)
        self.assertIn("no switchport voice vlan", p1)
        self.assertIn("spanning-tree portfast trunk", p1)
        # Running switchport voice vlan 4094 is preserved on access port and cleared in port_state()
        p2 = left["TenGigabitEthernet2/0/2"]
        self.assertIn("switchport voice vlan 4094", p2)
        self.assertNotIn("no switchport voice vlan", p2)
        st2, _ = cisco_seed.port_state(drift.parse_running(running)[1]["interface TenGigabitEthernet2/0/2"], off=frozenset({4094}))
        self.assertEqual(st2["voice"], 0)
        self.assertEqual(notes, ["ports 1-2: VLANs in DEVICE_VLANS_OFF stay on those ports"])

    def test_cisco_prior_applied_off_vlan_not_deleted(self):
        running = "vlan 1\nvlan 4094\n!\ninterface Port-channel2\n switchport mode access\n switchport access vlan 4094\n!\n"
        vlans = VLANS + "4094 VLAN4094                         active\n"
        desired = {"global": ["vlan 1"]}
        record = {"global": ["vlan 1", "vlan 4094"], "Port-channel2": ["switchport mode access", "switchport access vlan 4094"]}
        base = drift.live_base(desired, running, vlans, record, off=frozenset({4094}))
        self.assertNotIn("vlan 4094", base.get("global", []))
        self.assertNotIn("Port-channel2", base)
        cmds = cisco.commands(desired, base, off=frozenset({4094}))
        self.assertNotIn("no vlan 4094", cmds)
        self.assertNotIn("no interface Port-channel2", cmds)

    def test_cisco_leave_vlans_collapses_ranges(self):
        running = "\n".join([
            "interface TenGigabitEthernet2/0/1",
            " switchport mode trunk",
            " switchport trunk native vlan 1",
            " switchport trunk allowed vlan 1-4094",
            "!",
        ])
        desired = {
            "TenGigabitEthernet2/0/1": [
                "switchport mode trunk", "switchport nonegotiate", "no switchport access vlan",
                "switchport trunk native vlan 1", "switchport trunk allowed vlan 1-4094",
            ],
        }
        left = cisco_seed.leave_vlans(desired, running, set(range(1, 4095)), ["TenGigabitEthernet2/0/1"], frozenset({4094}))
        self.assertIn("switchport trunk allowed vlan 1-4094", left["TenGigabitEthernet2/0/1"])


if __name__ == "__main__":
    unittest.main()

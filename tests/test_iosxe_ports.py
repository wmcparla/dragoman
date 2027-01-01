"""UniFi profiles, policies and replay through a synthetic IF-MIB and an IOS XE SSH peer."""

import os
import tempfile
import unittest
from unittest import mock

from tests import replay
from tests import test_iosxe_multi as multi
from tests.test_iosxe_poe import ENV, Switch, cycle
from tests.test_iosxe_port_cli import ACCESS, Loop, Switch as Shell
from tests.test_iosxe_sfp import config, interfaces

import backends
import iosxe_ports
import iosxe_profiles
import lifecycle
import settings
import snmp
from iosxe_port_cli import Profile
from iosxe_power import PowerError


BASE = dict(DEVICE_BACKEND="snmp", DEVICE_MAC="02:00:00:00:00:17", SNMP_HOST="127.0.0.1",
            SNMP_PORTS="102,106,107", SNMP_UPLINK="3", SNMP_COMMUNITY="lab-ro",
            IOSXE_PORT_CONTROL="1", IOSXE_PORT_MEMBER="3", IOSXE_PORT_PROFILES="desk:10,guest:20,lab:10+20",
            IOSXE_PORT_RULES="1:desk+lab+guest", IOSXE_PORT_ADMIN="1")
LIVE = dict(BASE, IOSXE_PORT_APPLY="1", IOSXE_PORT_USER="lab-port", IOSXE_PORT_PASSWORD="example",
            IOSXE_PORT_HOST_KEY=ENV["IOSXE_POE_HOST_KEY"])
BOTH = dict(ENV | LIVE, IOSXE_POE_PORTS="2")
POWER = "\nswitch.port.2.poe=auto"
DESK = """switch.vlan.1.id=10
switch.vlan.1.mode=untagged
switch.vlan.2.id=20
switch.vlan.2.mode=exclude
switch.port.1.opmode=switch
switch.port.1.name=Port 1"""
LAB = DESK + "\nswitch.vlan.1.port.1.mode=untagged\nswitch.vlan.2.port.1.mode=tagged"
RESTORE = DESK + "\nswitch.vlan.1.port.1.mode=untagged\nswitch.vlan.2.port.1.mode=exclude"
ON = DESK + "\nswitch.port.1.status=enabled"
GUEST = DESK + "\nswitch.vlan.1.port.1.mode=exclude\nswitch.vlan.2.port.1.mode=untagged"
OFF = DESK + "\nswitch.port.1.status=disabled"


class PolicyTests(unittest.TestCase):
    def test_existing_controller_fixture_resolves_profile_names_locally(self):
        policy = iosxe_profiles.from_env(dict(BASE, SNMP_PORTS="101,102,103,104,105", SNMP_UPLINK="5",
                                              IOSXE_PORT_RULES="1:tagged,4:access", IOSXE_PORT_ADMIN="",
                                              IOSXE_PORT_PROFILES="tagged:1+30,access:30"))
        path = os.path.join(os.path.dirname(__file__), "fixtures", "replay", "change-0.txt")
        with open(path, encoding="utf-8") as f:
            actual = iosxe_profiles.snapshot(f.read(), policy, set())
        self.assertEqual(actual.profiles, {1: Profile(True, 1, frozenset({30})), 4: Profile(True, 30, frozenset())})

    def test_settings(self):
        for env in (BASE, LIVE, BOTH, dict(LIVE, IOSXE_PROTECT="2-3")):
            self.assertEqual(settings.validate(env), ([], []))
        self.assertTrue(settings.BY_NAME["IOSXE_PORT_PASSWORD"].secret)
        for key, samples in {
            "IOSXE_PORT_CONTROL": ["0"], "IOSXE_PORT_MEMBER": ["", "0", "9"], "SNMP_UPLINK": ["0", "1", "4"],
            "IOSXE_PORT_RULES": ["", "1:nope", "1:desk,1:lab", "3:desk", "4:desk", "1:desk+desk", "01:lab"],
            "IOSXE_PORT_PROFILES": ["desk:1002", "desk:4095", "desk:1,desk:5", "desk:10,lab:10",
                                    "desk:10+10", "desk:10+20+20", "desk:1+all", "desk:10\nend"],
            "IOSXE_PORT_ADMIN": ["2", "1,3", "all"], "IOSXE_PROTECT": ["1", "1-3"],
            "SNMP_PORTS": ["auto", "100-103", "102,102,107", "01,3,4"], "FIRST_PUSH": ["apply"],
            "IOSXE_PORT_PASSWORD": [LIVE["SNMP_COMMUNITY"]], "IOSXE_PORT_HOST_KEY": ["auto"],
            "GS348T_CONTROL": ["1"], "CATALYST_WRITE_COMMUNITY": ["not-for-this-backend"],
            "ARUBA1930_CONTROL": ["1"], "ARUBA1930_WRITE_COMMUNITY": ["not-for-this-backend"],
        }.items():
            for val in samples:
                with self.subTest(key=key, value=val):
                    self.assertTrue(settings.validate(dict(LIVE, **{key: val}))[0])
        for key in ("IOSXE_PORT_PASSWORD", "IOSXE_PORT_USER", "IOSXE_PORT_HOST_KEY"):
            self.assertTrue(settings.validate({k: v for k, v in LIVE.items() if k != key})[0])

    def test_disjoint_writers_and_shared_protection(self):
        self.assertTrue(settings.validate(dict(BASE, IOSXE_PORT_PASSWORD=BASE["SNMP_COMMUNITY"]))[0])
        self.assertTrue(settings.validate(dict(BASE, IOSXE_PROTECT="4"))[0])
        for values in (dict(IOSXE_POE_MEMBER="1"), dict(IOSXE_POE_PORTS="1,2"), dict(IOSXE_PROTECT="2"),
                       dict(IOSXE_POE_APPLY="0"), dict(IOSXE_PORT_APPLY="0"), dict(IOSXE_POE_USER="lab-port"),
                       dict(IOSXE_POE_PASSWORD="example"), dict(IOSXE_POE_HOST_KEY="SHA256:" + "B" * 42 + "A")):
            with self.subTest(values=values):
                self.assertTrue(settings.validate(BOTH | values)[0])
        self.assertTrue(settings.validate(dict(ENV, DEVICE_BACKEND="snmp", DEVICE_MAC=BASE["DEVICE_MAC"],
                                               IOSXE_PROTECT="2"))[0])

    def test_controller_expansion_and_bounded_profiles(self):
        policy = iosxe_profiles.from_env(LIVE)
        for cfg, want in ((DESK, ACCESS), (LAB, Profile(True, 10, frozenset({20}))),
                          (GUEST, Profile(True, 20, frozenset())), (OFF, ACCESS._replace(enabled=False))):
            for sep in ("\n", "\r\n"):
                got = iosxe_profiles.snapshot(cfg.replace("\n", sep), policy, set())
                self.assertEqual(got.profiles, {1: want})
        for cfg in ("", DESK.replace("switch.port.1.opmode=switch", ""), DESK.replace("exclude", "untagged"),
                    DESK.replace("exclude", "all"), DESK.replace("opmode=switch", "opmode=mirror"),
                    DESK.replace("id=20", "id=10"), DESK.replace("id=10", "id=1"), DESK.replace("id=10", "id=0"),
                    LAB + "\nswitch.vlan.2.port.1.mode=exclude", DESK + "\nswitch.port.01.status=disabled",
                    DESK + "\nswitch.port.1.status=down", OFF + "\nswitch.port.1.status=enabled",
                    DESK + "\nswitch.port.1.pvid=20", DESK + "\nswitch.port.1.isolation=enabled",
                    DESK + "\nswitch.vlan.1.status=disabled", LAB + "\nswitch.port.1.pvid=10;end"):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                iosxe_profiles.snapshot(cfg, policy, set())


class Ports(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tables = Switch()
        self.writes = []
        self.live = {}

    def make(self, env=LIVE):
        cls = iosxe_ports.IosXePortsWithPower if env.get("IOSXE_POE_CONTROL") == "1" else iosxe_ports.IosXePortsBackend
        with mock.patch.dict(os.environ, env, clear=True):
            backend = backends.make("snmp", self.tmp.name)
            self.assertIs(type(backend), cls)
        backend.client = self.tables
        if backend.with_power:
            backend.cli = self.tables
        if backend.port_cli:
            by_name = {backend._interface(n): backend.policy.indices[n - 1] for n in backend.policy.rules}

            def change(name, old, new, *, guard):
                guard()
                self.assertEqual(old, self.live.get(name, ACCESS))
                self.writes.append((name, new))
                self.live[name] = new
                self.tables.columns[snmp.PORT_COLUMNS["admin"]][by_name[name]] = 1 if new.enabled else 2

            backend.port_cli.inspect = lambda name: self.live.get(name, ACCESS)
            backend.port_cli.change = change
        return backend

    def test_opt_in_preview_does_not_open_ssh(self):
        with mock.patch("iosxe_ports.PortCLI") as cli:
            b = self.make(BASE)
            self.assertIs(b.apply(DESK), True)
            self.assertIs(b.apply(LAB), True)
            cli.assert_not_called()
            self.assertTrue(b.first.held)
            self.assertFalse(b.apply(DESK + "\nswitch.port.3.status=disabled"))

    def test_cycle_cannot_target_a_port_hidden_by_the_model(self):
        env = dict(ENV | config(48), IOSXE_POE_ACTIONS="cycle", IOSXE_POE_PORTS="31",
                   IOSXE_POE_CYCLE_TARGET=multi.TARGET)
        for change in ({}, {"DEVICE_MODEL": "unknown"}, {"DEVICE_MODEL": "US48PRO", "DEVICE_SYSID": "60214"}):
            with self.subTest(change=change), mock.patch.dict(os.environ, env | change, clear=True):
                self.assertIn("IOSXE_POE_PORTS needs a known DEVICE_MODEL", " ".join(settings.validate(os.environ)[0]))
                with self.assertRaisesRegex(ValueError, "DEVICE_MODEL"):
                    backends.make("snmp", self.tmp.name)
        # As for identity.of_the_model, a known system id takes precedence over the model code.
        self.assertEqual(settings.validate(dict(env, DEVICE_MODEL="US24PRO", DEVICE_SYSID="060263")), ([], []))
        self.assertEqual(settings.validate(dict(env, DEVICE_MODEL="US48PRO")), ([], []))

    def test_model_limit_applies_to_each_writer_but_leaves_read_only_ports_alone(self):
        env = dict(LIVE | config(48), IOSXE_PORT_RULES="26:desk+lab", IOSXE_PORT_ADMIN="26")
        self.assertEqual(settings.validate(env), ([], []))
        self.assertTrue(self.make(env).apply_enabled)
        for invalid in (dict(env, IOSXE_PORT_RULES="26:desk+lab,27:desk"), dict(env, DEVICE_MODEL="unknown"),
                        dict(BOTH | config(48), IOSXE_POE_PORTS="27"),
                        dict(BOTH | config(48), IOSXE_PORT_RULES="1:desk+lab,51:desk")):
            with self.subTest(ports=invalid["IOSXE_PORT_RULES"]):
                self.assertIn("DEVICE_MODEL", " ".join(settings.validate(invalid)[0]))
                with self.assertRaisesRegex(ValueError, "DEVICE_MODEL"):
                    self.make(invalid)

    def test_unknown_model_keeps_preview_and_plain_snmp_available(self):
        for opts in ({}, BASE, dict(BOTH, IOSXE_PORT_APPLY="0", IOSXE_POE_APPLY="0")):
            env = dict(opts | config(48), DEVICE_MODEL="unknown")
            self.assertEqual(settings.validate(env), ([], []))
            with mock.patch.dict(os.environ, env, clear=True):
                b = backends.make("snmp", self.tmp.name)
            self.assertFalse(b.apply_enabled)
            self.assertEqual(b.sfp.copper, 48)

    def test_baseline_and_undo(self):
        b = self.make()
        self.assertIs(b.apply(LAB), lifecycle.HELD)
        self.assertFalse(self.writes)
        self.assertTrue(b.first.held)
        for cfg in (DESK, GUEST, LAB, LAB, RESTORE, OFF, OFF, ON):
            self.assertIs(b.apply(cfg), True)
        self.assertFalse(b.first.held)
        self.assertEqual(len(self.writes), 5)
        self.assertEqual(self.writes[-1], ("GigabitEthernet3/0/1", ACCESS))
        for reset in (b.forgotten, b.adopted):
            reset()
            self.assertIs(b.apply(OFF), lifecycle.HELD)
            self.assertIs(b.apply(DESK), True)
        self.assertEqual(len(self.writes), 5)

    def test_omission_is_never_authority_to_undo_a_change(self):
        b = self.make()
        for cfg, undo in ((OFF, ON), (LAB, RESTORE), (GUEST, RESTORE)):
            self.assertIs(b.apply(DESK), True)
            self.assertIs(b.apply(cfg), True)
            count = len(self.writes)
            self.assertFalse(b.apply(DESK))
            self.assertIs(b.apply(DESK), lifecycle.HELD)
            self.assertEqual(len(self.writes), count)
            self.assertIs(b.apply(cfg), True)
            self.assertIs(b.apply(undo), True)

    def test_admin_denied_mixed_push_unrelated_change_and_multiple_ports(self):
        b = self.make(dict(LIVE, IOSXE_PORT_ADMIN=""))
        for cfg in (OFF, LAB + "\nswitch.port.1.status=disabled", LAB + "\nswitch.port.2.poe=shutdown",
                    LAB + "\nswitch.port.3.status=disabled", LAB + "\nswitch.port.1.stp.edge=enabled",
                    LAB + "\nswitch.vlan.3.id=32\nswitch.vlan.3.mode=exclude", LAB + "\nswitch.stp.status=disabled"):
            self.assertTrue(b.apply(DESK))
            self.assertFalse(b.apply(cfg))
        b = self.make(dict(LIVE, IOSXE_PORT_RULES="1:desk+lab,2:desk+lab"))
        self.assertTrue(b.apply(DESK + "\nswitch.port.2.opmode=switch"))
        self.assertFalse(b.apply(LAB + "\nswitch.port.2.opmode=switch\nswitch.vlan.2.port.2.mode=tagged"))
        self.assertFalse(self.writes)

    def test_external_drift_or_unknown_outcome_requires_realignment(self):
        b = self.make()
        self.assertTrue(b.apply(DESK))
        self.live[b._interface(1)] = ACCESS._replace(native=20)
        self.assertFalse(b.apply(LAB))
        self.live.clear()
        self.assertIs(b.apply(LAB), lifecycle.HELD)
        self.assertTrue(b.apply(DESK))
        b.port_cli.change = mock.Mock(side_effect=PowerError("lost reply"))
        self.assertFalse(b.apply(OFF))
        self.assertIs(b.apply(OFF), lifecycle.HELD)
        b.port_cli.change.assert_called_once()
        self.assertFalse(self.writes)

    def test_adoption_during_preflight_cancels_the_write(self):
        b = self.make()
        for transition in (b.adopted, b.forgotten):
            self.assertTrue(b.apply(DESK))
            with mock.patch.object(b.port_cli, "inspect", side_effect=lambda name: transition() or ACCESS):
                self.assertFalse(b.apply(LAB))
            self.assertIsNone(b.previous)
            self.assertTrue(b.first.held)
            self.assertIs(b.apply(LAB), lifecycle.HELD)
        self.assertFalse(self.writes)

    def test_bad_map_lag_and_missing_uplink(self):
        for oid, idx, bad in ((snmp.PORT_COLUMNS["oper"], "107", 2), (snmp.LAG_OF, "102", 555),
                              (snmp.PORT_COLUMNS["name"], "102", b"Gi3/0/9"), (snmp.PORT_COLUMNS["admin"], "102", 2),
                              (snmp.PORT_COLUMNS["descr"], "198", b"GigabitEthernet3/0/1")):
            self.tables = Switch()
            b = self.make()
            self.assertTrue(b.apply(DESK))
            self.tables.columns.setdefault(oid, {})[idx] = bad
            self.assertFalse(b.apply(LAB))
        self.assertFalse(self.writes)

    def test_combined_scope_and_mutual_exclusion(self):
        b = self.make(BOTH)
        self.assertEqual(b.offers, {"device-ssh", "poe", "vlan-access", "vlan-tagging"})
        self.assertTrue(b.apply(DESK + POWER))
        self.assertFalse(b.apply(LAB + POWER.replace("auto", "shutdown")))
        self.assertFalse(self.tables.writes or self.writes)
        self.assertTrue(b.apply(DESK + POWER))
        self.assertTrue(b.apply(LAB + POWER))
        self.assertTrue(b.apply(LAB + POWER.replace("auto", "shutdown")))
        self.assertTrue(b.apply(LAB + POWER))
        b.command(cycle())   # Port 1 may change profiles only.
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.tables.writes, [("GigabitEthernet3/0/2", "auto", "off"),
                                              ("GigabitEthernet3/0/2", "off", "auto")])

    def test_pinned_cycle_in_combined_mode_after_transient_hold(self):
        env = dict(multi.MULTI | LIVE, SNMP_PORTS="102,106,107,110", SNMP_UPLINK="4",
                   IOSXE_PORT_RULES="3:desk+lab", IOSXE_PORT_ADMIN="3")
        self.assertEqual(settings.validate(env), ([], []))
        self.tables = Switch([(1, "102", "1.8"), (2, "106", "1.3"), (3, "107", "1.5"), (4, "110", "1.6")])
        self.tables.columns.update({multi.BASE: {"63": 102, "65": 106}, multi.FDB: {multi.SECOND_KEY: 65},
                                    multi.KIND: {multi.SECOND_KEY: 3}})
        desk, lab = [s.replace("port.1.", "port.3.") for s in (DESK, LAB)]
        with open(os.path.join(self.tmp.name, "system_cfg.txt"), "w") as f:
            f.write(desk)
        with mock.patch("iosxe_poe.time.time", return_value=1900000000) as clock, mock.patch("iosxe_poe.time.sleep"):
            b = self.make(env)
            clock.return_value += 1
            cmd = dict(cycle(), port=2, server_time_in_utc=clock.return_value * 1000)
            b.command(cmd)
            self.assertFalse(self.tables.writes)
            with mock.patch.object(b, "_pending", return_value=True):
                self.assertFalse(b.apply(desk))
            self.assertTrue(b.apply(desk))
            self.assertTrue(b.apply(lab))
            b.command(cmd)
            b.command(cmd)
        self.assertEqual(self.tables.writes, multi.SECOND_WRITES)
        self.assertEqual([n for n, _ in self.writes], ["GigabitEthernet3/0/3"])

    def test_optical_identity_at_write_time(self):
        env = LIVE | config(copper=48) | dict(DEVICE_MODEL="US48PRO", IOSXE_PORT_RULES="51:desk+lab", IOSXE_PORT_ADMIN="51")
        for key, entries in interfaces(env).items():
            self.tables.columns[snmp.PORT_COLUMNS[key]] = entries
        b = self.make(env)
        self.assertTrue(b.apply(DESK.replace("port.1.", "port.51.")))
        self.assertTrue(b.apply(LAB.replace("port.1.", "port.51.")))
        self.assertEqual(self.writes[0][0], "TenGigabitEthernet3/1/3")
        self.tables.columns[snmp.PORT_COLUMNS["oper"]]["903"] = 1
        self.assertFalse(b.apply(DESK.replace("port.1.", "port.51.")))
        self.assertEqual(len(self.writes), 1)

    def test_encrypted_inform_replay_through_loopback_ssh(self):
        shell, loop = Shell(), Loop()
        self.addCleanup(loop.close)
        loop.run(shell.start())
        self.addCleanup(loop.stop, shell.server)
        env = dict(LIVE, HOME=self.tmp.name, USERPROFILE=self.tmp.name, USER="lab",
                   IOSXE_PORT_HOST_KEY=shell.key.get_fingerprint("sha256"))
        shell.name, shell.short = "GigabitEthernet3/0/1", "Gi3/0/1"
        with mock.patch.dict(os.environ, env, clear=True):
            b = iosxe_ports.IosXePortsBackend(self.tmp.name)
            b.client, b.port_cli.port = self.tables, shell.port
            start = dict(adopted=True, authkey="ab" * 16, cfgversion="old", system_cfg=LAB)
            steps = [{"inform": dict(_type="setparam", cfgversion=str(i), system_cfg=cfg)}
                     for i, cfg in enumerate((DESK, LAB, LAB, RESTORE), 1)]
            steps.append({"inform": {"_type": "noop"}})
            result = replay.replay(None, self, sequence=({"start": start}, steps), backend=b)
        self.assertEqual(result.informs[0]["cfgversion"], "?")
        self.assertEqual(result.informs[-1]["cfgversion"], "4", result.logs)
        self.assertEqual(shell.writes.count("switchport mode trunk"), 1)
        self.assertEqual(shell.writes.count("switchport mode access"), 1)
        self.assertEqual(shell.mode, "access")
        self.assertNotIn("write memory", shell.lines)

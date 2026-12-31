"""The settings check (agent/settings.py), the docs' settings table, the heartbeat and the image's health check."""

import importlib
import io
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import dragoman
import healthcheck
import settings

AGENT = os.path.join(tests.util.ROOT, "agent")
DOCS = os.path.join(tests.util.ROOT, "docs")
# A variable name read from the environment: os.environ["X"], os.environ.get("X"), env.get("X"), env["X"].
READ = re.compile(r"""\b(?:environ|env)(?:\.get\(|\[)\s*["']([A-Z][A-Z0-9_]+)["']""")
SIM = {"DEVICE_MAC": "74:83:c2:00:00:31"}
CISCO = dict(SIM, DEVICE_BACKEND="cisco", CISCO_HOST="192.0.2.10", CISCO_USER="admin", CISCO_PW="s3cret-value",
             CISCO_PORTS="Gi1/0/1-24,Te1/1/3-4", CISCO_UPLINK="25")


ROUTEROS = dict(SIM, DEVICE_BACKEND="routeros", ROUTEROS_HOST="192.0.2.10", ROUTEROS_USER="u", ROUTEROS_PW="s3cret-value",
                ROUTEROS_PORTS="ether1-24,sfp-sfpplus1-2")
JUNOS = dict(SIM, DEVICE_BACKEND="junos", JUNOS_HOST="192.0.2.10", JUNOS_USER="u", JUNOS_PW="s3cret-value",
             JUNOS_PORTS="ge-0/0/0-23,xe-0/1/0-3")
DELLOS6 = dict(SIM, DEVICE_BACKEND="dellos6", DELLOS6_HOST="192.0.2.10", DELLOS6_USER="u", DELLOS6_PW="s3cret-value")
FASTIRON = dict(SIM, DEVICE_BACKEND="fastiron", FASTIRON_HOST="192.0.2.10", FASTIRON_USER="u", FASTIRON_PW="s3cret-value")
EDGESWITCH = dict(SIM, DEVICE_BACKEND="edgeswitch", EDGESWITCH_HOST="192.0.2.10", EDGESWITCH_USER="u",
                  EDGESWITCH_PW="s3cret-value")
SG350 = dict(SIM, DEVICE_BACKEND="sg350", SG350_HOST="192.0.2.10", SG350_USER="u", SG350_PW="s3cret-value")
HORACO = dict(SIM, DEVICE_BACKEND="horaco", HORACO_HOST="192.0.2.10", HORACO_USER="u", HORACO_PW="s3cret-value")
SNMP = dict(SIM, DEVICE_BACKEND="snmp", SNMP_HOST="192.0.2.10", SNMP_COMMUNITY="s3cret-value")
NETGEAR = dict(SIM, DEVICE_BACKEND="netgear_nsdp", NETGEAR_NSDP_HOST="192.0.2.10", NETGEAR_NSDP_PW="s3cret-value",
               NETGEAR_NSDP_UPLINK="8")
MOBILITYEXPRESS = dict(SIM, DEVICE_BACKEND="mobilityexpress", DEVICE_MODEL="U7HD", MOBILITYEXPRESS_HOST="192.0.2.10",
                       MOBILITYEXPRESS_USER="u", MOBILITYEXPRESS_PW="s3cret-value", MOBILITYEXPRESS_AP="AP-North")


def read_names():
    names = {}
    for fn in sorted(os.listdir(AGENT)):
        if fn.endswith(".py") and fn != "settings.py":
            with open(os.path.join(AGENT, fn)) as fh:
                for name in READ.findall(fh.read()):
                    names.setdefault(name, fn)
    return names


class OtherBackends(unittest.TestCase):
    def test_good(self):
        for env in (ROUTEROS, JUNOS, dict(JUNOS, JUNOS_READ_ONLY="1", JUNOS_POE="1"), HORACO, dict(HORACO, HORACO_UPLINK="9"),
                    dict(HORACO, HORACO_UPLINK="9", HORACO_APPLY="1", HORACO_PROTECT="3,5-7"), FASTIRON, dict(FASTIRON, FASTIRON_PORTS="1/1/1-48,1/2/1-4"), EDGESWITCH, dict(EDGESWITCH, EDGESWITCH_PORTS="0/1-16"), DELLOS6, dict(DELLOS6, DELLOS6_PORTS="Gi1/0/1-48,Te1/0/1-2"), SG350, dict(SG350, SG350_PORTS="gi1-24,te1/0/1-4"), SNMP, dict(SNMP, SNMP_PORTS="1-24,49"), dict(JUNOS, FIRST_PUSH="hold"), NETGEAR, dict(NETGEAR, NETGEAR_NSDP_APPLY="1", NETGEAR_NSDP_PROTECT="3,5-7", NETGEAR_NSDP_PORT="63322", NETGEAR_NSDP_CLIENT_PORT="63331"), dict(NETGEAR, NETGEAR_NSDP_PW="x" * 19, NETGEAR_NSDP_UPLINK_CHASSIS_MAC="74:83:c2:12:34:56", NETGEAR_NSDP_UPLINK_PORT_ID="Port 2"), MOBILITYEXPRESS):
            self.assertEqual(settings.validate(env), ([], []))

    def test_bad(self):
        for env, word in ((dict(ROUTEROS, ROUTEROS_PORTS="ether1-"), "ROUTEROS_PORTS"),
                          (dict(JUNOS, JUNOS_PORTS="uplink"), "JUNOS_PORTS"),
                          (dict(ROUTEROS, ROUTEROS_UPLINK="27"), "ROUTEROS_UPLINK"),
                          (dict(ROUTEROS, ROUTEROS_PROTECT="1,27"), "ROUTEROS_PROTECT"),
                          (dict(ROUTEROS, ROUTEROS_PROTECT="ether1"), "ROUTEROS_PROTECT"),
                          (dict(ROUTEROS, ROUTEROS_READ_ONLY="1", ROUTEROS_APPLY="1"), "ROUTEROS_APPLY"),
                          (dict(ROUTEROS, ROUTEROS_READ_ONLY="1", ROUTEROS_ALLOW_REBOOT="1"), "ROUTEROS_ALLOW_REBOOT"),
                          (dict(ROUTEROS, ROUTEROS_READ_ONLY="1", ROUTEROS_POE="150"), "ROUTEROS_POE"),
                          (dict(JUNOS, JUNOS_READ_ONLY="1", JUNOS_APPLY="1"), "JUNOS_APPLY"),
                          (dict(JUNOS, JUNOS_READ_ONLY="1", JUNOS_ALLOW_REBOOT="1"), "JUNOS_ALLOW_REBOOT"),
                          (dict(JUNOS, JUNOS_UPLINK="29"), "JUNOS_UPLINK"), (dict(SNMP, SNMP_PORTS="24-1"), "SNMP_PORTS"),
                          (dict(SNMP, SNMP_PORTS="ge1"), "SNMP_PORTS"),
                          (dict(FASTIRON, FASTIRON_PORTS="ge1"), "FASTIRON_PORTS"),
                          (dict(DELLOS6, DELLOS6_PORTS="Gi1/0/9-1"), "DELLOS6_PORTS"), (dict(DELLOS6, DELLOS6_APPLY="1"), "DELLOS6_UPLINK"),
                          (dict(MOBILITYEXPRESS, MOBILITYEXPRESS_AP="AP North; reset"), "MOBILITYEXPRESS_AP"),
                          (dict(MOBILITYEXPRESS, DEVICE_MODEL="US24PRO2"), "DEVICE_MODEL"),
                          (dict(EDGESWITCH, EDGESWITCH_PORTS="1-16"), "EDGESWITCH_PORTS"),
                          (dict(SG350, SG350_PORTS="1-16"), "SG350_PORTS"), (dict(SG350, SG350_APPLY="1"), "SG350_UPLINK"),
                          (dict(JUNOS, DEVICE_FEATURES_OFF="stp"), "withhold"),
                          (dict(HORACO, DEVICE_FEATURES_OFF="stp"), "withhold"), (dict(HORACO, HORACO_APPLY="1"), "HORACO_UPLINK"),
                          (dict(HORACO, HORACO_APPLY="1", HORACO_UPLINK="9", HORACO_READ_ONLY="1"), "HORACO_READ_ONLY"),
                          (dict(HORACO, HORACO_PROTECT="0"), "HORACO_PROTECT"),
                          (dict((k, v) for k, v in NETGEAR.items() if k != "NETGEAR_NSDP_UPLINK"), "NETGEAR_NSDP_UPLINK"),
                          (dict(NETGEAR, NETGEAR_NSDP_PW=""), "NETGEAR_NSDP_PW"),
                          (dict(NETGEAR, NETGEAR_NSDP_PW=None), "NETGEAR_NSDP_PW"),
                          (dict(NETGEAR, NETGEAR_NSDP_PORT="70000"), "NETGEAR_NSDP_PORT"),
                          (dict(NETGEAR, NETGEAR_NSDP_CLIENT_PORT="0"), "NETGEAR_NSDP_CLIENT_PORT"),
                          (dict(NETGEAR, NETGEAR_NSDP_PROTECT="7-3"), "NETGEAR_NSDP_PROTECT"),
                          (dict(NETGEAR, NETGEAR_NSDP_PW="päss"), "NETGEAR_NSDP_PW"),
                          (dict(NETGEAR, NETGEAR_NSDP_PW="x" * 20), "NETGEAR_NSDP_PW"),
                          (dict(NETGEAR, NETGEAR_NSDP_UPLINK_CHASSIS_MAC="74:83:c2:12:34:56"),
                           "NETGEAR_NSDP_UPLINK_PORT_ID"),
                          (dict(NETGEAR, NETGEAR_NSDP_UPLINK_PORT_ID="Port 2"),
                           "NETGEAR_NSDP_UPLINK_CHASSIS_MAC"),
                          (dict(NETGEAR, DEVICE_FEATURES_OFF="stp"), "withhold"),
                          (dict(ROUTEROS, ROUTEROS_PASWORD="x"), "ROUTEROS_PASWORD")):
            errors = settings.validate(env)[0]
            self.assertEqual(len(errors), 1, errors)
            self.assertIn(word, errors[0])
            self.assertNotIn("s3cret", errors[0])


class IosXePoeSettings(unittest.TestCase):
    preview = dict(SNMP, IOSXE_POE_CONTROL="1", IOSXE_POE_PORTS="2,4", IOSXE_POE_MEMBER="2",
                   SNMP_PORTS="10101,10102,10103,10104,10105", SNMP_UPLINK="5", SNMP_POE="1")
    apply = dict(preview, IOSXE_POE_APPLY="1", IOSXE_POE_ACTIONS="cycle", IOSXE_POE_USER="poe", IOSXE_POE_PASSWORD="example",
                 IOSXE_POE_HOST_KEY="SHA256:" + "A" * 43)

    def test_explicit_opt_in_for_preview_and_again_for_writes(self):
        for name in ("IOSXE_POE_CONTROL", "IOSXE_POE_APPLY"):
            self.assertEqual(settings.BY_NAME[name].default, "0")
        self.assertEqual(settings.validate(self.preview), ([], []))
        self.assertEqual(settings.validate(self.apply), ([], []))
        for key in ("IOSXE_POE_CONTROL", "IOSXE_POE_MEMBER", "IOSXE_POE_PORTS", "SNMP_POE", "SNMP_PORTS",
                    "SNMP_UPLINK", "IOSXE_POE_ACTIONS", "IOSXE_POE_USER", "IOSXE_POE_PASSWORD", "IOSXE_POE_HOST_KEY"):
            with self.subTest(key):
                env = self.apply.copy()
                del env[key]
                self.assertIn(key, " ".join(settings.validate(env)[0]))

    def test_allowlist_map_and_pinning(self):
        bad = {"IOSXE_POE_PORTS": ("", "0", "1-3", "2,2", "02", "1, 2", "2,", "50"),
               "IOSXE_POE_MEMBER": ("0", "9", "02", "+1"), "IOSXE_POE_ACTIONS": ("all", "1", "auto"),
               "SNMP_PORTS": ("auto", "1-5", "0,2,3,4,5", "01,2,3,4,5", "1,2,3,4,4", "1,2,3,4,2147483648"),
               "SNMP_UPLINK": ("0", "53", "4"), "SNMP_POE": ("0",), "FIRST_PUSH": ("apply",),
               "IOSXE_POE_HOST_KEY": ("SHA256:" + "A" * 42, "a" * 43, "SHA256:" + "B" * 43,
                                      "SHA256:" + "A" * 43 + "=", "SHA256:" + "_" * 42 + "A"),
               "IOSXE_POE_REPIN": ("1",), "CISCO_REPIN": ("1",), "CATALYST_CONTROL": ("1",),
               "ARUBA1930_CONTROL": ("1",), "ARUBA1930_SAVE": ("1",), "ARUBA1930_WRITE_COMMUNITY": ("private",),
               "GS348T_CONTROL": ("1",), "CATALYST_SAVE": ("1",),
               "CATALYST_WRITE_COMMUNITY": ("private",), "GS348T_WRITE_COMMUNITY": ("private",)}
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    errors, _ = settings.validate(dict(self.apply, **{key: value}))
                    self.assertIn(key, " ".join(errors))
        env = dict(self.apply, SNMP_PORTS="201,202,203", SNMP_UPLINK="1")
        self.assertIn("IOSXE_POE_PORTS", " ".join(settings.validate(env)[0]))

    def test_password_is_never_printed(self):
        for value in (" example", "example\rsecret"):
            errors, _ = settings.validate(dict(self.apply, IOSXE_POE_PASSWORD=value))
            self.assertIn("IOSXE_POE_PASSWORD", " ".join(errors))
            self.assertNotIn("example", " ".join(errors))

    def test_ssh_password_cannot_be_the_cleartext_community_even_via_the_general_alias(self):
        for name in ("SNMP_COMMUNITY", "SWITCH_PASSWORD"):
            with self.subTest(name):
                env = self.apply.copy()
                del env["SNMP_COMMUNITY"]
                env[name] = env["IOSXE_POE_PASSWORD"]
                self.assertEqual(settings.envfile.general(env, settings.BY_NAME.__contains__), [])
                errors, warnings = settings.validate(env)
                self.assertIn("IOSXE_POE_PASSWORD", " ".join(errors))
                self.assertIn(name, " ".join(errors))
                self.assertNotIn(env["IOSXE_POE_PASSWORD"], " ".join(errors + warnings))

    def test_only_the_fresh_config_reaches_the_backend_after_a_restart(self):
        import iosxe_poe
        from tests import replay
        with mock.patch.object(replay.Backend, "skip_saved_config", iosxe_poe.IosXePoeBackend.skip_saved_config, create=True):
            result = replay.replay("config-change.jsonl", self)
        self.assertEqual([r["cfgversion"] for r in result.informs[:3]], ["?", "?", "6ae7eaa5899d21f6"])
        self.assertEqual(len(result.backend.applied), 1)
        self.assertIn("switch.port.8.name=Office AP", result.backend.applied[0])

    def test_snmp_factory_discards_a_pending_saved_config(self):
        import iosxe_poe
        state = {"adopted": True, "cfgversion": "old", "pending_cfg": {"cfgversion": "pending"}}
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, self.apply, clear=True), \
                mock.patch.multiple(dragoman, STATE_DIR=directory, AUTH=mock.Mock(), LEARN=mock.Mock(),
                                    load_state=lambda: state, save_state=mock.Mock(), logging=mock.MagicMock()), \
                mock.patch.object(os, "umask"), \
                mock.patch.object(iosxe_poe, "IosXePoeBackend", autospec=True) as factory, \
                mock.patch.object(dragoman.sshd, "start", side_effect=SystemExit):
            dragoman.save_text("system_cfg.txt", "old")
            backend = factory.return_value
            backend.keep.return_value = "old"
            backend.skip_saved_config = True
            with self.assertRaises(SystemExit):
                dragoman.main()
            factory.assert_called_once_with(directory, mac=dragoman.MAC)
            backend.apply.assert_not_called()
            self.assertEqual(state["cfgversion"], "?")
            self.assertNotIn("pending_cfg", state)


class Withholding(unittest.TestCase):
    CLASSES = {"routeros": "RouterOSBackend", "swos": "SwosBackend", "swos_full": "SwosFullBackend", "tplink": "TplinkBackend", "zyxel": "ZyxelBackend", "netgear_web": "NetgearWebBackend", "horaco": "HoracoBackend",
               "rtlplayground": "RtlPlaygroundBackend", "junos": "JunosBackend", "fastiron": "FastIronBackend", "dellos6": "DellOs6Backend",
               "edgeswitch": "EdgeSwitchBackend", "sg350": "SG350Backend", "snmp": "SnmpBackend", "gs348t": "GS348TBackend",
               "catalyst": "CatalystBackend", "aruba1930": "Aruba1930Backend", "iosxe_poe": "IosXePoeBackend", "sg200": "SG200Backend",
               "linuxbridge": "LinuxBridgeBackend"}

    def test_the_check_allows_what_each_backend_can_withhold(self):
        for name, cls in self.CLASSES.items():
            with self.subTest(name):
                optional = getattr(importlib.import_module(name), cls).optional
                self.assertEqual(settings.OPTIONAL.get(name, frozenset()), optional)

    def test_a_horaco_can_withhold_what_its_guide_names(self):
        off = "lacp,isolation,storm-control,egress-rate-limit,igmp-snooping"
        self.assertEqual(settings.validate(dict(HORACO, DEVICE_FEATURES_OFF=off)), ([], []))


class DocsMatchCode(unittest.TestCase):
    def test_every_variable_the_code_reads_is_a_setting(self):
        # Not for anybody to set: DRAGOMAN_VERSION is the image's own (Dockerfile), and pin.py only writes LOGNAME, for asyncssh.
        missing = {n: fn for n, fn in read_names().items() if n not in settings.BY_NAME and n not in ("DRAGOMAN_VERSION", "LOGNAME")}
        self.assertEqual(missing, {}, "add these to settings.SPEC, then run tools/env-table.py")

    def test_every_setting_is_read_by_the_code(self):
        self.assertEqual(sorted(set(settings.BY_NAME) - set(read_names())), [])
        with open(os.path.join(AGENT, "Dockerfile")) as fh:
            self.assertIn("ENV DRAGOMAN_VERSION=${VERSION}", fh.read())

    def test_names_are_unique_and_fit_the_prefixes(self):
        self.assertEqual(len(settings.BY_NAME), len(settings.SPEC))
        for s in settings.SPEC:
            self.assertIn(s.scope, settings.SCOPES)
            if not s.name.startswith(settings.PREFIXES):
                self.assertIn(s.name, ("INFORM_URL", "STATE_DIR", "FIRST_PUSH"))

    def test_deploy_doc_table_is_generated_from_spec(self):
        with open(os.path.join(DOCS, "deploy.md")) as fh:
            text = fh.read()
        block = text.split("<!-- env-table:start -->\n", 1)[1].split("<!-- env-table:end -->", 1)[0]
        self.assertEqual(block, settings.markdown_table(), "run python3 tools/env-table.py")

    def test_docs_name_only_real_settings(self):
        pattern = re.compile(r"`((?:FAKE|CISCO|ROUTEROS|HORACO|RTLP|JUNOS|FASTIRON|EDGESWITCH|DELLOS6|SG200|SG350|SNMP|ARUBA1930|IOSXE_POE|MOBILITYEXPRESS|LINUXBRIDGE|CONTROLLER|HEARTBEAT)_[A-Z0-9_]+)")
        paths = [os.path.join(DOCS, fn) for fn in os.listdir(DOCS) if fn.endswith(".md")]
        paths.append(os.path.join(tests.util.ROOT, "README.md"))
        for path in paths:
            with open(path) as fh:
                for name in pattern.findall(fh.read()):
                    self.assertTrue(name in settings.BY_NAME, f"{os.path.basename(path)} names {name}")

    def test_defaults_pass_their_own_checks(self):
        for s in settings.SPEC:
            if s.default and s.check and " " not in s.default:
                s.check(s.default)


def env_file(path):
    with open(path) as fh:
        return dict(l.strip().split("=", 1) for l in fh if l.strip() and not l.startswith("#"))


class Examples(unittest.TestCase):
    def test_example_settings_pass_the_check(self):
        examples = os.path.join(tests.util.ROOT, "examples")
        secrets = {"CISCO_USER": "admin"}
        for name in sorted(n for n in os.listdir(examples) if n.endswith(".env")):
            env = env_file(os.path.join(examples, name))
            secret = {s.name: "x" for s in settings.SPEC if s.secret and s.required and env["DEVICE_BACKEND"] in settings.SCOPES[s.scope].split(", ")}
            with self.subTest(name):
                self.assertEqual(settings.validate(env | secret | (secrets if env["DEVICE_BACKEND"] == "cisco" else {})), ([], []))
        self.assertEqual(set(env_file(os.path.join(examples, "secrets", "switch-a.env.example"))),
                         {"CISCO_USER", "CISCO_PW"})


class Validate(unittest.TestCase):
    def errors(self, env):
        return settings.validate(env)[0]

    def test_the_simulated_switch_needs_only_its_mac(self):
        self.assertEqual(settings.validate(SIM), ([], []))
        # No default: two agents left on one would be one device to the controller.
        self.assertEqual(settings.validate({}), (["DEVICE_MAC: required with DEVICE_BACKEND=sim"], []))

    def test_a_complete_catalyst_setup_passes(self):
        env = dict(CISCO, CISCO_APPLY="1", CISCO_UPLINK="26", CISCO_QOS_SOFTMAX="1200", CISCO_STP_MODE="mst",
                   FIRST_PUSH="hold", CONTROLLER_URL="https://192.0.2.1", CONTROLLER_API_KEY="k" * 20,
                   CONTROLLER_PIN="ab" * 32, TZ="UTC", PATH="/usr/bin")
        self.assertEqual(settings.validate(env), ([], []))

    def test_catalyst_needs_its_login_and_port_map(self):
        errs = self.errors(dict(SIM, DEVICE_BACKEND="cisco"))
        self.assertEqual(sorted(e.split(":")[0] for e in errs), ["CISCO_HOST", "CISCO_PORTS", "CISCO_PW", "CISCO_USER"])

    def test_flags_take_only_0_or_1(self):
        self.assertEqual(self.errors(dict(CISCO, CISCO_APPLY="true")), ["CISCO_APPLY='true': must be 0 or 1"])

    def test_numbers_choices_and_addresses(self):
        env = {"DEVICE_SSH_PORT": "70000", "DEVICE_BACKEND": "simulated", "DEVICE_MAC": "01:00:5e:00:00:01",
               "DEVICE_IP": "controller", "INFORM_URL": "controller:8080", "DEVICE_SYSID": "0xeb36",
               "HEARTBEAT_MAX_AGE": "5"}
        errs = "\n".join(self.errors(env))
        for name in ("DEVICE_SSH_PORT='70000': must be 1-65535",
                     "DEVICE_BACKEND='simulated': must be one of sim, cisco, cisco12, routeros, swos, swos_full, tplink, zyxel, netgear_web, horaco, rtlplayground, junos, fastiron, edgeswitch, dellos6, sg350, sg300, snmp, engenius, sg200, netgear_nsdp, edgeos, mobilityexpress",
                     "DEVICE_MAC='01:00:5e:00:00:01': is a multicast", "DEVICE_IP='controller': must be an IPv4",
                     "INFORM_URL='controller:8080'", "DEVICE_SYSID='0xeb36': must be a whole number",
                     "HEARTBEAT_MAX_AGE='5': must be at least 30"):
            self.assertIn(name, errs)
        self.assertIn("DEVICE_FEATURES='stp,routing': unknown features routing",
                      self.errors(dict(SIM, DEVICE_FEATURES="stp,routing"))[0])
        self.assertEqual(self.errors(dict(SIM, DEVICE_UPGRADE_SILENCE="7200")),
                         ["DEVICE_UPGRADE_SILENCE='7200': must be 0-3600"])
        self.assertEqual(self.errors(dict(CISCO, FIRST_PUSH="later")),
                         ["FIRST_PUSH='later': must be one of hold, apply"])

    def test_a_typo_is_an_error_with_a_hint(self):
        self.assertEqual(self.errors(dict(SIM, CISCO_APLY="1")),
                         ["CISCO_APLY: not a setting of this agent (did you mean CISCO_APPLY?)"])
        self.assertEqual(self.errors(dict(SIM, DEVICE_COLOUR="red")), ["DEVICE_COLOUR: not a setting of this agent"])

    def test_secret_values_are_never_shown(self):
        errs = self.errors(dict(CISCO, CISCO_PW=" s3cret-value "))
        self.assertEqual(errs, ["CISCO_PW: (hidden) has leading or trailing spaces"])
        self.assertNotIn("s3cret", "\n".join(errs))

    def test_empty_values(self):
        self.assertEqual(self.errors(dict(SIM, DEVICE_SSH_PORT="")),
                         ["DEVICE_SSH_PORT: set but empty; remove it to use the default (22)"])
        self.assertEqual(self.errors(dict(SIM, DEVICE_IP="", DEVICE_FEATURES="")), [])

    def test_other_backend_settings_only_warn(self):
        errs, warns = settings.validate(dict(SIM, CISCO_APPLY="1"))
        self.assertEqual((errs, warns), ([], ["CISCO_APPLY: ignored with DEVICE_BACKEND=sim"]))

    def test_port_map_uplink_and_softmax_use_the_backend_parsers(self):
        self.assertIn("bad port spec 'Fa0/1'", self.errors(dict(CISCO, CISCO_PORTS="Gi1/0/1-24,Fa0/1"))[0])
        self.assertEqual(self.errors(dict(CISCO, CISCO_UPLINK="27")),
                         ["CISCO_UPLINK=27: not a port in CISCO_PORTS (1-26)"])
        self.assertEqual(self.errors(dict(CISCO, CISCO_QOS_SOFTMAX="5000")),
                         ["CISCO_QOS_SOFTMAX='5000': CISCO_QOS_SOFTMAX 5000: IOS takes 100-1200"])
        self.assertEqual(self.errors(dict(CISCO, CISCO_QOS_SOFTMAX="max")),
                         ["CISCO_QOS_SOFTMAX='max': must be 100-1200 or default"])
        self.assertEqual(self.errors(dict(CISCO, CISCO_QOS_SOFTMAX="default", CISCO_UPLINK="0")), [])
        # Without an uplink 802.1X is not claimed (it would close whichever port is the way up): said at start.
        self.assertEqual(settings.validate(dict(CISCO, CISCO_UPLINK="0"))[1],
                         ["CISCO_UPLINK unset: 802.1X is not claimed (any port could be the uplink, which it must "
                          "never close)"])
        self.assertEqual(settings.validate(dict(CISCO, CISCO_UPLINK="0", DEVICE_FEATURES_OFF="dot1x"))[1], [])

    def test_netgear_nsdp_password_and_lldp_pair_validation(self):
        for password, problem in (("päss", "must be ASCII"), ("s3cret-value-1234567", "must be at most 19 characters")):
            errs = self.errors(dict(NETGEAR, NETGEAR_NSDP_PW=password))
            self.assertEqual(errs, [f"NETGEAR_NSDP_PW=(hidden): {problem}"])
            self.assertNotIn(password, "\n".join(errs))
        self.assertEqual(self.errors(dict(NETGEAR, NETGEAR_NSDP_PW="x" * 19)), [])
        chassis_only = dict(NETGEAR, NETGEAR_NSDP_UPLINK_CHASSIS_MAC="74:83:c2:12:34:56")
        port_only = dict(NETGEAR, NETGEAR_NSDP_UPLINK_PORT_ID="Port 2")
        for env in (chassis_only, port_only):
            errs = self.errors(env)
            self.assertEqual(len(errs), 1, errs)
            self.assertIn("NETGEAR_NSDP_UPLINK_CHASSIS_MAC", errs[0])
            self.assertIn("NETGEAR_NSDP_UPLINK_PORT_ID", errs[0])
        both = dict(NETGEAR, NETGEAR_NSDP_UPLINK_CHASSIS_MAC="74:83:c2:12:34:56",
                    NETGEAR_NSDP_UPLINK_PORT_ID="Port 2")
        self.assertEqual(self.errors(both), [])

    def test_rtlp_lldp_entries_are_checked(self):
        base = dict(SIM, DEVICE_BACKEND="rtlplayground", RTLP_HOST="192.0.2.10", RTLP_PW="x")
        self.assertEqual(settings.validate(dict(base, RTLP_LLDP="")), ([], []))
        self.assertEqual(settings.validate(dict(base, RTLP_LLDP="7=74:83:c2:12:34:56/46,4=74:83:c2:12:34:57")),
                         ([], []))
        self.assertEqual(settings.validate(dict(base, RTLP_LLDP="7=74:83:c2:12:34:56/46, 4=74:83:c2:12:34:57")),
                         ([], []))
        self.assertEqual(settings.validate(dict(base, RTLP_LLDP="7=74:83:c2:12:34:56/46 , 4=74:83:c2:12:34:57")),
                         ([], []))
        for bad in ("7", "0=74:83:c2:12:34:56", "49=74:83:c2:12:34:56", "7=not-a-mac",
                    "7=74:83:c2:12:34:56/0", "7=74:83:c2:12:34:56/1025"):
            errs = self.errors(dict(base, RTLP_LLDP=bad))
            self.assertEqual(len(errs), 1, (bad, errs))
            self.assertIn("RTLP_LLDP", errs[0])

    def test_an_epc_over_http_warns_and_cannot_be_pinned(self):
        epc = dict(DEVICE_BACKEND="engenius", DEVICE_MAC="02:00:00:00:00:01", INFORM_URL="http://192.0.2.1:8080/inform",
                   EPC_URL="http://192.0.2.2", EPC_EMAIL="a@example.com", EPC_PASSWORD="p")
        errs, warns = settings.validate(epc)
        self.assertEqual((errs, len(warns)), ([], 1))
        self.assertIn("clear text", warns[0])
        self.assertIn("EPC_TLS_PIN=1: not possible with an http:// EPC_URL", self.errors(dict(epc, EPC_TLS_PIN="1"))[0])
        self.assertEqual(settings.validate(dict(epc, EPC_URL="https://192.0.2.2", EPC_TLS_PIN="1")), ([], []))

    def test_controller_access_is_checked_whole(self):
        self.assertEqual(self.errors(dict(CISCO, CONTROLLER_URL="https://192.0.2.1", CONTROLLER_USER="admin")),
                         ["CONTROLLER_*: CONTROLLER_USER and CONTROLLER_PASS go together"])
        self.assertIn("SHA-256", self.errors(dict(CISCO, CONTROLLER_URL="https://192.0.2.1",
                                                  CONTROLLER_API_KEY="k", CONTROLLER_PIN="abc"))[0])
        errs, warns = settings.validate(dict(CISCO, CONTROLLER_SITE="lab"))
        self.assertEqual((errs, warns), ([], ["CONTROLLER_SITE: ignored without CONTROLLER_URL"]))


class CheckOrExit(unittest.TestCase):
    def test_exits_78_and_names_every_problem(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit) as cm:
            settings.check_or_exit(dict(SIM, STATE_DIR=tmp, DEVICE_CONSOLE="yes", CISCO_SAVE="1"), out=out)
        self.assertEqual(cm.exception.code, 78)
        self.assertEqual(out.getvalue().splitlines(), [
            "settings: warning: CISCO_SAVE: ignored with DEVICE_BACKEND=sim",
            "settings: error: DEVICE_CONSOLE='yes': must be 0 or 1",
            "settings: 1 error(s); the agent did not start (docs/deploy.md, \"Settings\")"])

    def test_passes_quietly_with_a_writable_state_dir(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            settings.check_or_exit(dict(SIM, STATE_DIR=os.path.join(tmp, "new")), out=out)
            self.assertEqual(os.listdir(os.path.join(tmp, "new")), [])
        self.assertEqual(out.getvalue(), "")

    def test_a_state_dir_it_makes_is_the_owners_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.umask(0o022)
            try:
                self.assertIsNone(settings.check_state_dir(os.path.join(tmp, "new", "state")))
            finally:
                os.umask(old)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(tmp, "new", "state")).st_mode), 0o700)

    @unittest.skipIf(not hasattr(os, "getuid") or os.getuid() == 0, "needs a non-root POSIX user")
    def test_an_unwritable_state_dir_stops_the_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o500)
            try:
                problem = settings.check_state_dir(tmp)
            finally:
                os.chmod(tmp, 0o700)
        self.assertIn("not writable by uid", problem)

    def test_the_agent_checks_before_its_modules_read_settings(self):
        # DEVICE_UPGRADE_SILENCE is parsed when oneoff is imported: the check must stop the start before that.
        with tempfile.TemporaryDirectory() as tmp:
            env = {"PATH": os.environ.get("PATH", ""), "STATE_DIR": tmp, "DEVICE_UPGRADE_SILENCE": "soon",
                   "PYTHONPATH": ""}
            run = subprocess.run([sys.executable, os.path.join(AGENT, "dragoman.py")], env=env, capture_output=True,
                                 text=True, timeout=60)
        self.assertEqual(run.returncode, 78, run.stderr)
        self.assertIn("settings: error: DEVICE_UPGRADE_SILENCE='soon': must be a whole number", run.stderr)
        self.assertNotIn("Traceback", run.stderr)


class Heartbeat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "heartbeat")

    def check(self, **env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, dict(STATE_DIR=self.tmp.name, **env)), mock.patch("sys.stdout", out):
            return healthcheck.main(), out.getvalue().strip()

    def test_beat_writes_the_last_outcome(self):
        with mock.patch.object(dragoman, "STATE_DIR", self.tmp.name):
            dragoman.beat("HTTP 200", 1700000000)
        with open(self.path) as fh:
            beat = json.load(fh)
        self.assertEqual((beat["inform"], beat["last_answered"]), ("HTTP 200", 1700000000))
        self.assertEqual(os.listdir(self.tmp.name), ["heartbeat"])

    def test_fresh_heartbeat_is_healthy_even_when_the_controller_is_silent(self):
        with mock.patch.object(dragoman, "STATE_DIR", self.tmp.name):
            dragoman.beat("no answer", None)
        code, line = self.check()
        self.assertEqual(code, 0)
        self.assertRegex(line, r"^loop \d+ s ago, last inform no answer, last answered never$")

    def test_a_problem_with_the_switch_is_unhealthy(self):
        # The loop runs, the controller answers, but the switch behind the agent is out of reach or refused.
        with mock.patch.object(dragoman, "STATE_DIR", self.tmp.name):
            dragoman.beat("not informing: switch unreachable", None, "192.0.2.1 unreachable for 700 s")
        code, line = self.check()
        self.assertEqual(code, 1)
        self.assertIn("PROBLEM: 192.0.2.1 unreachable for 700 s", line)

    def test_stale_or_missing_heartbeat_is_unhealthy(self):
        self.assertEqual(self.check()[0], 1)
        with mock.patch.object(dragoman, "STATE_DIR", self.tmp.name):
            dragoman.beat("HTTP 200", int(time.time()) - 400)
        old = time.time() - 400
        os.utime(self.path, (old, old))
        self.assertEqual(self.check()[0], 1)
        self.assertEqual(self.check(HEARTBEAT_MAX_AGE="600")[0], 0)


class Image(unittest.TestCase):
    def test_dockerfile_runs_the_agent_and_its_health_check(self):
        with open(os.path.join(AGENT, "Dockerfile")) as fh:
            text = fh.read()
        self.assertIn('CMD ["python", "dragoman.py"]', text)
        self.assertIn('CMD ["python", "healthcheck.py"]', text)
        self.assertRegex(text, r"FROM python:[\d.]+-slim-\w+@sha256:[0-9a-f]{64}")
        self.assertIn("USER 1000:1000", text)
        self.assertIn("--require-hashes", text)

    def test_requirements_are_pinned_with_hashes(self):
        with open(os.path.join(AGENT, "requirements.txt")) as fh:
            text = fh.read()
        pins = re.findall(r"^([a-z0-9-]+)==([\w.]+) \\$", text, re.M)
        self.assertEqual({p for p, _ in pins} >= {"asyncssh", "cryptography", "passlib"}, True)
        for name, _ in pins:
            block = text.split(f"{name}==", 1)[1].split("\n#", 1)[0]
            self.assertIn("--hash=sha256:", block, name)


class LogLines(unittest.TestCase):
    """What a switch says goes into the log as it came: the handlers' filter keeps each record on one line."""
    FORGED = "2026-12-30 03:00:00,000 translator: applied to 192.0.2.9, read back over a new connection"

    def lines(self, log):
        out = io.StringIO()
        handler = logging.StreamHandler(out)
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        handler.addFilter(dragoman.OneLine())
        logger = logging.getLogger("dragoman.test-lines")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        self.addCleanup(logger.removeHandler, handler)
        log(logger)
        return out.getvalue().splitlines()

    def test_a_model_name_with_a_line_break(self):
        lines = self.lines(lambda log: log.warning("zyxel: 192.0.2.9 is a %s, firmware %s", "GS1200-8\n" + self.FORGED + "\n", "V2.00"))
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith("is a GS1200-8\\n" + self.FORGED + "\\n, firmware V2.00"), lines)

    def test_an_error_text_with_a_line_break(self):
        for text in ("HTTP 400 no such command\n" + self.FORGED, "syntax error\r\n" + self.FORGED, "x\x1b[2J\x00\u2028" + self.FORGED):
            lines = self.lines(lambda log: log.info("routeros: read of %s failed (%s); reporting the last port table", "192.0.2.9", OSError(text)))
            self.assertEqual(len(lines), 1, text)
            self.assertFalse(any(not c.isprintable() for c in lines[0]))

    def test_other_text_and_a_traceback_stay_as_they_are(self):
        def log(logger):
            logger.info("port %d is %s (%s)", 3, "Büro – Süd", "100 %")
            try:
                raise ValueError("x")
            except ValueError:
                logger.exception("inform: answer %r not handled", "noop")
        lines = self.lines(log)
        self.assertTrue(lines[0].endswith(" port 3 is Büro – Süd (100 %)"))
        self.assertEqual((lines[2], lines[-1]), ("Traceback (most recent call last):", "ValueError: x"))

    def test_the_agent_puts_it_on_its_handlers(self):
        handler = logging.NullHandler()
        root = mock.Mock(handlers=[handler])
        with mock.patch.object(dragoman.logging, "basicConfig"), mock.patch.object(dragoman.logging, "getLogger", return_value=root), \
                mock.patch.object(dragoman.os, "umask", side_effect=SystemExit):
            self.assertRaises(SystemExit, dragoman.main)
        self.assertTrue(any(isinstance(f, dragoman.OneLine) for f in handler.filters))



if __name__ == "__main__":
    unittest.main()

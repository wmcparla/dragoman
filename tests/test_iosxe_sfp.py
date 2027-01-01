"""Synthetic 3850 IF-MIBs, including the extra Gi/Te rows for the same physical cages."""

import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401
import iosxe_poe
import iosxe_ports
import iosxe_sfp
import settings
import snmp
from iosxe_port_cli import Profile
from tests.test_snmp import Agent, cisco_poe

MIXED = "Gi3/1/1,Gi3/1/2,Te3/1/3,Te3/1/4"
GIGABIT = "Gi3/1/1,Gi3/1/2,Gi3/1/3,Gi3/1/4"
TEN = "Te3/1/1,Te3/1/2,Te3/1/3,Te3/1/4"


def config(copper=24, cages=MIXED):
    indices = [str(100 + n) for n in range(1, copper + 1)] + ["707", "603", "802", "701"]
    return dict(DEVICE_BACKEND="snmp", DEVICE_MAC="02:00:00:00:00:31", SNMP_HOST="127.0.0.1", SNMP_COMMUNITY="public",
                SNMP_PORTS=",".join(indices), SNMP_UPLINK=str(copper + 4), SNMP_POE="1", IOSXE_SFP_PORTS=cages)


def interfaces(env):
    ifs = {key: {} for key in snmp.PORT_COLUMNS}

    def add(i, name, speed=1000, oper=1):
        descr = name.replace("Gi", "GigabitEthernet").replace("Te", "TenGigabitEthernet")
        for key, value in dict(type=6, name=name.encode(), descr=descr.encode(), speed=speed, admin=1, oper=oper).items():
            ifs[key][i] = value

    indices = env["SNMP_PORTS"].split(",")
    for n, i in enumerate(indices[:-4], 1):
        add(i, f"Gi3/0/{n}")
    for n, (i, name) in enumerate(zip(indices[-4:], env["IOSXE_SFP_PORTS"].split(",")), 1):
        add(i, name, 10000 if n == 4 and name.startswith("Te") else 1000, 2 if n == 2 else 1)
        add(str(900 + n), ("Gi" if name.startswith("Te") else "Te") + name[2:], 0, 6)
    for n, name in enumerate(("Gi0/0", "Mgmt0", "Po1", "Vlan1", "Gi2/0/1", "Te4/1/4"), 1):
        add(str(n), name)
    return ifs


class Cages(unittest.TestCase):
    def test_smaller_copper_bank_cannot_shift_the_cages(self):
        env = config(copper=24)
        for field, name in (("name", b"Gi3/0/25"), ("descr", b"GigabitEthernet3/0/48")):
            ifs = interfaces(env)
            ifs[field]["155"] = name
            with self.assertRaises(ValueError):
                iosxe_sfp.from_env(env).validate(ifs)

    def backend(self, env, cls=snmp.SnmpBackend):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, env, clear=True):
            return cls(tmp.name)

    def test_explicit_map_only(self):
        self.assertIsNone(iosxe_sfp.from_env({}))
        self.assertIsNone(iosxe_sfp.from_env({"IOSXE_SFP_PORTS": ""}))
        env = config()
        for cages in ("Gi3/1/1", "Gi3/1/1-4", MIXED + ",Te3/1/5", MIXED.replace("Gi3/1/2", "Te3/1/1"),
                      MIXED.replace("Gi3/1/2", "Gi3/0/2"), MIXED.replace("Te3/1/3", "Te2/1/3"),
                      MIXED.replace("Te3/1/3", "Gi3/1/3"), MIXED.replace("3/1/", "9/1/"),
                      MIXED.replace("Te3/1/4", "Te3/1/4.1"), MIXED + "\n"):
            with self.subTest(cages=cages), self.assertRaises(ValueError):
                iosxe_sfp.from_env(dict(env, IOSXE_SFP_PORTS=cages))
        for indices in ("auto", "101-124,707,603,802,701", config(25)["SNMP_PORTS"],
                        *(env["SNMP_PORTS"].replace("603", bad) for bad in ("707", "01", "0", "2147483648"))):
            with self.subTest(indices=indices), self.assertRaisesRegex(ValueError, "SNMP_PORTS"):
                iosxe_sfp.from_env(dict(env, SNMP_PORTS=indices))
        for overrides in (dict(SNMP_UPLINK="29"), dict(GS348T_CONTROL="1"), dict(CATALYST_CONTROL="1"), dict(ARUBA1930_CONTROL="1"),
                          dict(IOSXE_POE_MEMBER="2"), dict(IOSXE_POE_PORTS="1,25")):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                iosxe_sfp.from_env({**env, **overrides})

    def test_all_native_profiles_over_snmp(self):
        for copper, cages in ((24, MIXED), (48, TEN), (48, GIGABIT)):
            with self.subTest(copper=copper, cages=cages):
                env = config(copper, cages)
                mib = {f"{snmp.PORT_COLUMNS[k]}.{i}": v for k, table in interfaces(env).items() for i, v in table.items()}
                # A spurious PSE -> entity mapping for a cage must not give that cage power controls.
                mib.update(cisco_poe())
                mib[f"{snmp.ALIAS}.1002.0"] = f"{snmp.IF}.1.707"
                mib[f"{snmp.IFX}.6.802"] = 5_000_000_000
                # LLDP's management port number coincides with a mapped ifIndex.
                for local, name in ((101, b"Gi0/0"), (61, cages.split(",")[2].encode())):
                    mib[f"{snmp.LLDP}.3.7.1.3.{local}"] = name
                    mib[f"{snmp.LLDP}.4.1.1.4.0.{local}.1"] = 4
                    mib[f"{snmp.LLDP}.4.1.1.5.0.{local}.1"] = bytes.fromhex("02000000000a")
                agent = Agent(mib)
                self.addCleanup(agent.sock.close)
                b = self.backend(dict(env, SNMP_PORT=str(agent.port)))
                self.addCleanup(b.client._reset_socket)
                b.tick()
                rows = b.table()
                self.assertEqual(b.ports, env["SNMP_PORTS"].split(","))
                self.assertEqual(len(rows), copper + 4)
                self.assertTrue(all(row["media"] == "GE" for row in rows[:-4]))
                self.assertEqual([r["name"] for r in rows[-4:]], cages.split(","))
                self.assertEqual([r["port_idx"] for r in rows if r["is_uplink"]], [copper + 4])
                self.assertEqual([n["local_port_idx"] for n in b.lldp()], [copper + 3])
                self.assertEqual(set(b.poe_ports()), {1})
                self.assertEqual(set(b.poe_status()), {1})
                self.assertEqual(rows[-2]["rx_bytes"], 5_000_000_000)
                self.assertEqual([r["speed"] for r in rows[-4:]], [1000, 0, 1000, 1000 if cages == GIGABIT else 10000])
                for row in rows[-4:]:
                    expected = ("SFP", 1048608) if row["name"].startswith("Gi") else ("SFP+", 1048928)
                    self.assertEqual((row["media"], row["speed_caps"]), expected)
                    self.assertEqual(row["sfp_found"], row["up"])
                    self.assertFalse(row["autoneg"])

    def test_wrong_identity_never_shifts_remaining_ports_or_uses_stale_names(self):
        env = config()
        b = self.backend(env)
        ifs = interfaces(env)
        columns = {oid: ifs[k] for k, oid in snmp.PORT_COLUMNS.items()}
        with mock.patch.object(b.client, "walk", side_effect=columns.get):
            del ifs["type"]["101"]
            with self.assertRaises(snmp.SnmpError):
                b._ports()
            self.assertFalse(b.ports)
            ifs["type"]["101"] = 6
            b._ports()
            self.assertEqual(b.sfp.interface(24), "GigabitEthernet3/0/24")
            self.assertEqual(b.sfp.interface(25), "GigabitEthernet3/1/1")
            self.assertEqual(b.sfp.interface(27), "TenGigabitEthernet3/1/3")
            for n in (0, -1, 29, True):
                with self.assertRaises(ValueError):
                    b.sfp.interface(n)
            for key, index, value in (("type", "802", 53), ("name", "101", b"Gi0/0"), ("name", "707", b"Gi2/1/1"),
                                      ("descr", "802", b"GigabitEthernet3/1/3"), ("name", "701", b"Te3/1/4.2"),
                                      ("descr", "603", b"GigabitEthernet3/0/2"), ("name", "999", b"Gi3/0/5"),
                                      ("descr", "999", b"TenGigabitEthernet3/1/4"), ("name", "999", b"TenGigabitEthernet3/1/3"),
                                      ("oper", "903", 1), ("oper", "903", None)):
                with self.subTest(key=key, index=index), mock.patch.dict(ifs[key], {index: value}):
                    with self.assertRaises(snmp.SnmpError):
                        b.read_config()
            b._ports()
            self.assertEqual(b.ports, env["SNMP_PORTS"].split(","))

    def test_poe_backend_limits_allowed_ports_to_copper(self):
        env = dict(config(), IOSXE_POE_CONTROL="1", IOSXE_POE_MEMBER="3", IOSXE_POE_PORTS="24")
        b = self.backend(env, iosxe_poe.IosXePoeBackend)
        self.assertEqual(b.sfp.copper, 24)
        self.assertEqual(b.allowed, {24})
        with self.assertRaisesRegex(ValueError, "IOSXE_POE_PORTS"):
            self.backend(dict(env, IOSXE_POE_PORTS="25"), iosxe_poe.IosXePoeBackend)

    def test_settings_and_combined_writer_recheck_the_same_map(self):
        self.assertEqual(settings.validate(config()), ([], []))
        env = dict(config(), IOSXE_POE_CONTROL="1", IOSXE_POE_MEMBER="3", IOSXE_POE_PORTS="24",
                   IOSXE_PORT_CONTROL="1", IOSXE_PORT_MEMBER="3", IOSXE_PORT_PROFILES="edge:11",
                   IOSXE_PORT_RULES="25:edge,27:edge")
        self.assertEqual(settings.validate(env), ([], []))
        for changes in (dict(IOSXE_PORT_MEMBER="4", IOSXE_POE_MEMBER="4"), dict(SNMP_PORTS="auto"),
                        dict(IOSXE_SFP_PORTS="Gi3/1/1-4"), dict(IOSXE_POE_PORTS="26")):
            with self.subTest(changes=changes):
                self.assertTrue(settings.validate({**env, **changes})[0])
        b = self.backend(env, iosxe_ports.IosXePortsWithPower)
        self.assertEqual(b._interface(25), "GigabitEthernet3/1/1")
        self.assertEqual(b._interface(27), "TenGigabitEthernet3/1/3")
        ifs = interfaces(env)
        columns = {oid: ifs[k] for k, oid in snmp.PORT_COLUMNS.items()}
        profiles = {n: Profile(True, 11, frozenset()) for n in (25, 27)}
        with mock.patch.object(b.client, "walk", side_effect=lambda oid: columns.get(oid, {})):
            b._verify_map(profiles)
            ifs["oper"]["903"] = 1
            with self.assertRaises(snmp.SnmpError):
                b._verify_map(profiles)

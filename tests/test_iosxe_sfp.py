"""Synthetic 3850 IF-MIBs, including the extra Gi/Te rows for the same physical cages."""

import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401
import iosxe_sfp
import settings
import snmp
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
    member = env["IOSXE_SFP_PORTS"][2]
    for n, i in enumerate(indices[:-4], 1):
        add(i, f"Gi{member}/0/{n}")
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

    def backend(self, env):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, env, clear=True):
            return snmp.SnmpBackend(tmp.name)

    def test_explicit_map_only(self):
        self.assertIsNone(iosxe_sfp.from_env({}))
        self.assertIsNone(iosxe_sfp.from_env({"IOSXE_SFP_PORTS": ""}))
        env = config()
        self.assertEqual(settings.validate(env), ([], []))
        for cages in ("Gi3/1/1", "Gi3/1/1-4", MIXED + ",Te3/1/5", MIXED.replace("Gi3/1/2", "Te3/1/1"),
                      MIXED.replace("Gi3/1/2", "Gi3/0/2"), MIXED.replace("Te3/1/3", "Te2/1/3"),
                      MIXED.replace("Te3/1/3", "Gi3/1/3"), MIXED.replace("3/1/", "0/1/"), MIXED.replace("3/1/", "10/1/"),
                      MIXED.replace("Te3/1/4", "Te3/1/4.1"), MIXED + "\n"):
            with self.subTest(cages=cages), self.assertRaises(ValueError):
                iosxe_sfp.from_env(dict(env, IOSXE_SFP_PORTS=cages))
        for indices in ("auto", "101-112,112-123,707,603,802,701", "101-124,707,603,802,124",
                        "101-124,124-121,707,603,802,701", "0101-124,707,603,802,701", "101-0124,707,603,802,701",
                        "101-124,707,603,2147483647-2147483648", config(25)["SNMP_PORTS"],
                        *(env["SNMP_PORTS"].replace("603", bad) for bad in ("707", "01", "0", "2147483648"))):
            with self.subTest(indices=indices), self.assertRaisesRegex(ValueError, "SNMP_PORTS"):
                iosxe_sfp.from_env(dict(env, SNMP_PORTS=indices))
        for overrides in (dict(SNMP_UPLINK="29"), dict(GS348T_CONTROL="1"), dict(CATALYST_CONTROL="1"), dict(ARUBA1930_CONTROL="1")):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                iosxe_sfp.from_env({**env, **overrides})

    def test_ranges_on_member_nine(self):
        env = config(cages=MIXED.replace("3/1/", "9/1/"))
        ifs = interfaces(env)
        ranged = dict(env, SNMP_PORTS="101-124,707,603,802,701")
        self.assertEqual(settings.validate(ranged), ([], []))
        b = self.backend(ranged)
        columns = {oid: ifs[k] for k, oid in snmp.PORT_COLUMNS.items()}
        with mock.patch.object(b.client, "walk", side_effect=columns.get):
            b._ports()
            self.assertEqual(b.ports, env["SNMP_PORTS"].split(","))
            self.assertEqual(b.sfp.interface(28), "TenGigabitEthernet9/1/4")
            ifs["name"]["124"] = b"Gi1/0/24"
            with self.assertRaises(snmp.SnmpError):
                b._ports()

    def test_oversized_range_rejected_before_expansion(self):
        with mock.patch.object(snmp, "pick") as pick:
            with self.assertRaisesRegex(ValueError, "SNMP_PORTS"):
                iosxe_sfp.from_env(dict(config(), SNMP_PORTS="1-2147483647"))
            pick.assert_not_called()

    def test_all_native_profiles_over_snmp(self):
        for copper, cages in ((24, MIXED), (48, TEN), (48, GIGABIT)):
            with self.subTest(copper=copper, cages=cages):
                env = config(copper, cages)
                ifs = interfaces(env)
                mib = {f"{snmp.PORT_COLUMNS[k]}.{i}": v for k, table in ifs.items() for i, v in table.items()}
                # A spurious PSE -> entity mapping for a cage must not label the cage as a powered port.
                mib.update(cisco_poe())
                mib[f"{snmp.ALIAS}.1002.0"] = f"{snmp.IF}.1.707"
                mib[f"{snmp.IFX}.6.802"] = 5_000_000_000
                # LLDP's management port number coincides with a mapped ifIndex.
                # An unused Gi/Te alias must not be matched by number either.
                alias = ifs["name"]["903"]
                for local, name in ((101, b"Gi0/0"), (102, alias), (61, cages.split(",")[2].encode())):
                    mib[f"{snmp.LLDP}.3.7.1.3.{local}"] = name
                    mib[f"{snmp.LLDP}.4.1.1.4.0.{local}.1"] = 4
                    mib[f"{snmp.LLDP}.4.1.1.5.0.{local}.1"] = bytes.fromhex("02000000000a")
                agent = Agent(mib)
                self.addCleanup(agent.sock.close)
                b = self.backend(dict(env, SNMP_PORT=str(agent.port)))
                self.addCleanup(b.client._reset_socket)
                self.assertTrue(b.read_only)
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
            ifs["type"]["101"] = 117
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

    def test_settings_reject_ambiguous_or_incompatible_maps(self):
        for override in (dict(SNMP_PORTS="auto"), dict(IOSXE_SFP_PORTS="Gi3/1/1-4"),
                         dict(CATALYST_CONTROL="1"), dict(SNMP_UPLINK="29")):
            with self.subTest(override=override):
                errors, _ = settings.validate({**config(), **override})
                self.assertTrue(any("IOSXE_SFP_PORTS" in error for error in errors))

"""Changing a Netgear GS348T (agent/gs348t.py) against a small SNMP agent that behaves as the real one did."""

import os
import socket
import tempfile
import threading
import unittest
from unittest import mock

import tests.util
import gs348t
import portcfg
import snmp
from snmp import D1D, D1Q, IF, IFX
from tests.test_snmp import key

N = 52


def mib():
    m = {f"{snmp.UPTIME}.0": 1, f"{gs348t.DESCR}.0": b"GS348T"}
    for i in range(1, 62):
        m |= {
            f"{IF}.2.{i}": b"x",
            f"{IF}.3.{i}": 6 if i <= N else 161,
            f"{IF}.7.{i}": 1,
            f"{IF}.8.{i}": 1,
            f"{IFX}.1.{i}": b"g%d" % i,
            f"{IFX}.15.{i}": 1000,
            f"{IFX}.18.{i}": b"",
            f"{D1D}.1.4.1.2.{i}": i,
            f"{D1Q}.5.1.1.{i}": 1,
            f"{gs348t.LAG_OF}.{i}": 0,
        }
    for v, e, u in ((1, 'fffffffffffff000', 'fffffffffffff7f8'), (4089, '0' * 16, '0' * 16)):
        m |= {
            f"{gs348t.EGRESS}.{v}": bytes.fromhex(e),
            f"{gs348t.UNTAGGED}.{v}": bytes.fromhex(u),
            f"{gs348t.ROW}.{v}": 1,
        }
    return m


class Switch(threading.Thread):
    """GetBulk and Set, from the shape of the real tables."""

    def __init__(self, m, bad=lambda o, n: None):
        super().__init__(daemon=True)
        self.m = m
        self.sets = []
        self.bad = bad
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                data, peer = self.sock.recvfrom(65535)
            except OSError:
                return
            _, body, _ = snmp.read_tlv(data, 0)
            _, com, pdu = snmp.items(body)
            num, _, bulk, binds = snmp.items(pdu[1])
            err = 0
            late = None
            out = b""
            if pdu[0] == 0xA3:
                if com[1] != b"write":
                    continue
                for _, b in snmp.items(binds[1]):
                    (_, o), (t, v) = snmp.items(b)
                    o = snmp.text_oid(o)
                    val = snmp.value(t, v)
                    self.sets.append((o, val))
                    act = self.bad(o, len(self.sets))
                    if act == "error":
                        err = 5
                        break
                    if act == "ignore":
                        continue
                    vid = o.rpartition(".")[2]
                    if o.startswith(gs348t.ROW + "."):
                        if val == 4:
                            self.m |= {
                                f"{gs348t.ROW}.{vid}": 1,
                                f"{gs348t.EGRESS}.{vid}": bytes(8),
                                f"{gs348t.UNTAGGED}.{vid}": bytes(8),
                            }
                        elif val == 6:
                            [self.m.pop(f"{t_}.{vid}") for t_ in (gs348t.ROW, gs348t.EGRESS, gs348t.UNTAGGED)]
                    elif o.startswith(gs348t.EGRESS + "."):
                        late = (vid, val)
                    else:
                        self.m[o] = val
                if late:  # as the real one: whoever joins is untagged, whatever this write says
                    k, uk = f"{gs348t.EGRESS}.{late[0]}", f"{gs348t.UNTAGGED}.{late[0]}"
                    old, new, u = (int.from_bytes(x) for x in (self.m[k], late[1], self.m[uk]))
                    self.m[k] = late[1]
                    self.m[uk] = ((u & ~(old & ~new)) | (new & ~old)).to_bytes(8)
                out = binds[1]
            else:
                if com[1] != b"public":
                    continue
                _, b = next(snmp.items(binds[1]))
                after = key(snmp.text_oid(next(snmp.items(b))[1]))
                n = snmp.value(*bulk)
                f = sorted((key(o), o, v) for o, v in self.m.items() if key(o) > after)[:n]
                out = b"".join(
                    snmp.tlv(0x30, snmp.ber_oid(o) + (snmp.tlv(4, v) if isinstance(v, bytes) else snmp.ber_int(v)))
                    for _, o, v in f
                )
                if len(f) < n:
                    out += snmp.tlv(0x30, snmp.ber_oid("1.3.9") + snmp.tlv(0x82, b""))
            self.sock.sendto(
                snmp.tlv(
                    0x30,
                    snmp.ber_int(1)
                    + snmp.tlv(4, com[1])
                    + snmp.tlv(0xA2, snmp.tlv(2, num[1]) + snmp.ber_int(err) + snmp.ber_int(0) + snmp.tlv(0x30, out)),
                ),
                peer,
            )


def cfg(ports=None, vlans=(1, 20)):
    """All ports untagged in 1 and tagged in the others, but for {port: {key: value}}; key "access" is an access VLAN."""
    t = ["switch.stp.status=enabled"] + [f"switch.port.{n}.opmode=switch" for n in range(1, 53)]    # as the controller: a line for every port
    for k, v in enumerate(vlans, 1):
        t += [
            f"switch.vlan.{k}.id={v}",
            f"switch.vlan.{k}.status=enabled",
            f"switch.vlan.{k}.mode={'untagged' if v==1 else 'tagged'}",
        ]
    for n, p in (ports or {}).items():
        for a, b in p.items():
            if a == "access":
                t += [f"switch.port.{n}.pvid={b}"] + [
                    f"switch.vlan.{k}.port.{n}.mode={'untagged' if v==b else 'exclude'}" for k, v in enumerate(vlans, 1)
                ]
            else:
                t.append(f"switch.port.{n}.{a}={b}")
    return "\n".join(t)


class T(unittest.TestCase):
    def make(self, bad=lambda o, n: None, m=None, **env):
        self.sw = Switch(m or mib(), bad)
        self.addCleanup(self.sw.sock.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        e = mock.patch.dict(
            os.environ,
            {
                "SNMP_HOST": "127.0.0.1",
                "SNMP_PORT": str(self.sw.port),
                "SNMP_COMMUNITY": "public",
                "SNMP_UPLINK": "48",
                "GS348T_APPLY": "1",
                "GS348T_WRITE_COMMUNITY": "write",
                **env,
            },
        )
        e.start()
        self.addCleanup(e.stop)
        for k, v in (("CONFIRM", 1.5),):
            p = mock.patch.object(gs348t, k, v)
            p.start()
            self.addCleanup(p.stop)
        b = gs348t.GS348TBackend(d.name)
        b.first.release()
        return b

    def test_access_port_and_trunks(self):
        b = self.make()
        self.assertIs(b.apply(cfg({5: {"access": 20}})), True)
        live = b.read_config()
        self.assertEqual((live.ports[5].native, live.ports[5].tagged), (20, frozenset()))
        self.assertEqual((live.ports[48].native, live.ports[48].tagged), (1, frozenset({20})))
        e, u = (int.from_bytes(self.sw.m[f"{t}.1"]) for t in (gs348t.EGRESS, gs348t.UNTAGGED))
        self.assertEqual(u & 0xFFF, 0x7F8)
        self.assertFalse(e & gs348t.bit(8, 5))
        self.assertTrue(e & gs348t.bit(8, 6))
        n = len(self.sw.sets)
        self.assertIs(b.apply(cfg({5: {"access": 20}})), True)
        self.assertEqual(len(self.sw.sets), n)  # settled
        self.assertIs(b.apply(cfg()), True)
        self.assertEqual(b.read_config().ports[5], portcfg.Port(tagged=frozenset({20})))  # and back

    def test_junk_does_not_break_off_a_change(self):
        """A packet from somebody who forges the switch's address, before each answer to a write."""
        b = self.make()
        send = self.sw.sock.sendto
        self.sw.sock = mock.Mock(wraps=self.sw.sock, sendto=lambda data, peer: (send(b"\x30\x05", peer), send(data, peer)))
        self.assertIs(b.apply(cfg({5: {"access": 20}})), True)
        self.assertEqual(b.read_config().ports[5].native, 20)

    def test_a_write_the_switch_refuses_is_an_error(self):
        b = self.make(bad=lambda o, n: "error")
        with self.assertRaisesRegex(snmp.SnmpError, "SNMP error 5"):
            b.writer.set([(f"{IF}.7.5", snmp.ber_int(1))])

    def test_never_without_a_vlan(self):
        """Port 5 is in some VLAN, and port 48 in VLAN 1 untagged, after every single write."""
        b = self.make()
        bad = []

        def look(o, n):
            m = self.sw.m
            e = {v: int.from_bytes(m[f"{gs348t.EGRESS}.{v}"]) for v in (1, 20) if f"{gs348t.EGRESS}.{v}" in m}
            if not any(x & gs348t.bit(8, 5) for x in e.values()) or not e[1] & int.from_bytes(
                m[f"{gs348t.UNTAGGED}.1"]
            ) & gs348t.bit(8, 48):
                bad.append(o)

        self.sw.bad = look
        self.assertIs(b.apply(cfg({5: {"access": 20}})), True)
        self.assertIs(b.apply(cfg()), True)
        self.assertEqual(bad, [])

    def test_name_and_state(self):
        b = self.make()
        self.assertIs(b.apply(cfg({7: {"name": "Printer", "status": "disabled"}}, (1,))), True)
        self.assertEqual(self.sw.sets, [(f"{gs348t.ALIAS}.7", b"Printer"), (f"{gs348t.ADMIN}.7", 2)])
        self.assertIs(b.apply(cfg({}, (1,))), True)
        self.assertEqual((self.sw.m[f"{gs348t.ALIAS}.7"], self.sw.m[f"{gs348t.ADMIN}.7"]), (b"", 1))

    def test_refusals(self):
        m = mib()
        m[f"{gs348t.LAG_OF}.9"] = 54
        for c, env, tables in (
            (cfg({48: {"status": "disabled"}}), {}, None),
            (cfg({48: {"access": 20}}), {}, None),
            (cfg({3: {"access": 20}}), {"GS348T_PROTECT": "1-4"}, None),
            (cfg({n: {"access": 20} for n in range(1, 10)}), {}, None),
            (cfg({3: {"access": 20}}), {}, m),
            (cfg({}, (1, 4089)), {}, None),
            (cfg({}, (20,)), {}, None),
        ):
            b = self.make(m=tables, **env)
            before = dict(self.sw.m)
            self.assertIs(b.apply(c), False)
            self.assertEqual(self.sw.sets, [])
            self.assertEqual(self.sw.m, before)

    def test_dry_run_and_hold_send_nothing(self):
        b = self.make(GS348T_APPLY="0")
        with self.assertLogs("dragoman.snmp") as l:
            self.assertIs(b.apply(cfg({5: {"access": 20}})), True)
        self.assertIn("would send: port 5: untagged VLAN 20", "\n".join(l.output))
        self.assertEqual(self.sw.sets, [])
        b = self.make()
        b.first.adopted()
        self.assertNotEqual(b.apply(cfg({5: {"access": 20}})), True)
        self.assertEqual(self.sw.sets, [])

    def test_undone_when_refused_or_ignored(self):
        for how in ("error", "ignore"):
            b = self.make(lambda o, n: how if o.startswith(gs348t.PVID + ".") else None)
            before = dict(self.sw.m)
            self.assertIs(b.apply(cfg({5: {"access": 20}})), False)
            self.assertEqual(self.sw.m, before)

    def test_every_failure_point_is_undone(self):
        for at in range(1, 9):
            b = self.make(lambda o, n: "error" if n == at else None)
            before = dict(self.sw.m)
            r = b.apply(cfg({5: {"access": 20, "name": "x", "status": "disabled"}}))
            self.assertTrue(r is True or self.sw.m == before, (at, r))

    def saves(self, status=3, bad=lambda o, n: None):
        """A switch with the save command, whose status then reads `status`; (result, log, writes to Netgear's own branch)."""
        b = self.make(
            lambda o, n: self.sw.m.update({f"{gs348t.SAVED}.0": status}) if o == f"{gs348t.SAVE}.0" else bad(o, n),
            mib() | {f"{gs348t.SAVE}.0": 2, f"{gs348t.SAVED}.0": 1},
        )
        with self.assertLogs("dragoman.snmp") as l:
            result = b.apply(cfg({5: {"access": 20, "name": "x", "status": "disabled"}}))
        return result, "\n".join(l.output), [s for s in self.sw.sets if s[0].startswith("1.3.6.1.4.1.")]

    def test_a_confirmed_change_is_saved_last_and_once(self):
        result, said, own = self.saves()
        self.assertIs(result, True)
        self.assertIn("translator: saved on", said)
        # nothing else in Netgear's branch, ever: .3.2 is a factory reset, .3.10 a restart
        self.assertEqual(own, [("1.3.6.1.4.1.4526.11.1.3.1.0", 1)])
        self.assertEqual(self.sw.sets[-1], own[0])

    def test_a_failed_save_is_said_and_undoes_nothing(self):
        for status, words in ((4, "reports that it failed"), (2, "still saving"), (1, "not started")):
            result, said, _ = self.saves(status)
            self.assertIsNone(result)  # not reported as applied: the controller shows Provisioning
            self.assertIn("NOT SAVED", said)
            self.assertIn(words, said)
            self.assertEqual(self.sw.m[f"{gs348t.PVID}.5"], 20)

    def test_a_failed_save_is_tried_again_until_it_works_and_then_never(self):
        status = 4

        def on(o, n):
            if o == f"{gs348t.SAVE}.0":
                self.sw.m[f"{gs348t.SAVED}.0"] = status

        b = self.make(on, mib() | {f"{gs348t.SAVE}.0": 2, f"{gs348t.SAVED}.0": 1})
        saves = lambda: sum(o == f"{gs348t.SAVE}.0" for o, _ in self.sw.sets)
        want = cfg({5: {"access": 20}})
        self.assertIsNone(b.apply(want))
        n = len(self.sw.sets)
        self.assertIs(b._reconcile(drift=True), True)  # the minute check does not hurry it
        self.assertEqual(saves(), 1)
        again = gs348t.GS348TBackend(os.path.dirname(b.saved))  # a restarted agent still knows
        status = 3
        self.assertIs(again.apply(want), True)
        self.assertEqual((saves(), len(self.sw.sets)), (2, n + 1))  # the save alone, no change sent twice
        self.assertIs(again.apply(want), True)
        self.assertEqual(saves(), 2)

    def test_an_undone_change_is_not_saved(self):
        result, _, own = self.saves(bad=lambda o, n: "error" if o.startswith(gs348t.PVID + ".") else None)
        self.assertIs(result, False)
        self.assertEqual(own, [])

    def test_a_half_changed_config_is_never_saved(self):
        broken = True

        def on(o, n):
            nonlocal failed
            if o == f"{gs348t.SAVE}.0":
                self.sw.m[f"{gs348t.SAVED}.0"] = 3
                return None
            failed = broken and (failed or o.startswith(gs348t.PVID + "."))
            return "error" if failed else None  # from the PVID on every write fails, also those of the undo

        failed = False
        b = self.make(on, mib() | {f"{gs348t.SAVE}.0": 2, f"{gs348t.SAVED}.0": 1})
        saves = lambda: sum(o == f"{gs348t.SAVE}.0" for o, _ in self.sw.sets)
        before, want = dict(self.sw.m), cfg({5: {"access": 20}})
        self.assertIsNone(b.apply(want))
        self.assertNotEqual(self.sw.m, before)  # half changed
        b._reconcile(drift=True)  # the minute check, too soon for another repair
        self.assertEqual(saves(), 0)
        self.assertFalse(os.path.exists(b.saved))
        broken = False
        b._repair_t = 0
        self.assertIs(b._reconcile(drift=True), False)  # port 5 is untagged in two VLANs: not touched, nor saved
        self.assertEqual(saves(), 0)
        self.sw.m.clear()
        self.sw.m.update(before)  # a restart brings the saved config back
        self.assertIs(b.apply(want), True)  # sent again, read back, and only now saved
        self.assertEqual((saves(), self.sw.m[f"{gs348t.PVID}.5"]), (1, 20))
        self.assertTrue(os.path.exists(b.saved))

    def test_a_switch_without_the_save_command(self):
        b = self.make()
        with self.assertLogs("dragoman.snmp") as l:
            self.assertIs(b.save(), True)  # said once, never held against the config
        self.assertIn("no save command", "\n".join(l.output))
        self.assertEqual(self.sw.sets, [])
        self.assertTrue(os.path.exists(b.saved))

    def test_another_switch_is_never_written_to(self):
        for descr in (b"GS348TP", b"GS348PP", b"XGS348T", b"GS724Tv4", b"", None):
            tables = mib() | {f"{gs348t.SAVE}.0": 2, f"{gs348t.SAVED}.0": 1, f"{gs348t.DESCR}.0": descr}
            if descr is None:
                del tables[f"{gs348t.DESCR}.0"]
            for config in (cfg({5: {"access": 20}}), cfg({}, (1,))):  # one to push, one that matches and is only saved
                with self.subTest(descr=descr), self.assertLogs("dragoman.snmp") as l:
                    self.assertIsNot(self.make(m=tables).apply(config), True)
                    self.assertEqual(self.sw.sets, [])
                    self.assertIn("does not say that it is a GS348T", "\n".join(l.output))
        for descr in ("GS348T", "Netgear GS348T, 1.0.0.43", "gs348t-smart"):
            self.assertEqual(gs348t.stranger(descr, ""), "")
        self.assertEqual(gs348t.stranger("Smart Switch", gs348t.MODEL), "")
        self.assertIn("4526.100.4.5 ", gs348t.stranger("Smart Switch", "1.3.6.1.4.1.4526.100.4.5"))

    def test_known_by_its_object_id(self):
        oid = snmp.read_tlv(snmp.ber_oid(gs348t.MODEL), 0)[1]
        b = self.make(m=mib() | {f"{gs348t.DESCR}.0": b"Smart Switch", f"{gs348t.OBJECT}.0": oid})
        self.assertIs(b.apply(cfg({5: {"access": 20}})), True)

    def test_another_switch_is_refused_before_anything_is_tried(self):
        for apply, words in (("0", "would be REFUSED: the switch does not say"), ("1", "NOT SENT to 127.0.0.1: the switch does not say")):
            with self.subTest(apply=apply), self.assertLogs("dragoman") as l:
                self.make(m=mib() | {f"{gs348t.DESCR}.0": b"GS348TP"}, GS348T_APPLY=apply).apply(cfg({5: {"access": 20}}))
            self.assertIn(words, "\n".join(l.output))

    def test_a_switch_swapped_after_the_start(self):
        b = self.make()
        self.assertIs(b.apply(cfg({5: {"access": 20}})), True)
        n, self.sw.m[f"{gs348t.DESCR}.0"] = len(self.sw.sets), b"GS724Tv4"
        self.assertIs(b.apply(cfg()), False)
        self.assertEqual(len(self.sw.sets), n)

    def test_the_uplink_keeps_its_tagged_vlans(self):
        b = self.make()
        self.assertIs(b.apply(cfg()), True)  # adding VLAN 20 to it is fine
        n = len(self.sw.sets)
        for config in (cfg({}, (1,)), cfg({48: {"access": 1}})):  # the network deleted, and the port narrowed
            with self.assertLogs("dragoman.snmp") as l:
                self.assertIs(b.apply(config), False)
            self.assertIn("would lose the tagged VLANs [20]", "\n".join(l.output))
        self.assertEqual(len(self.sw.sets), n)
        self.assertIs(b.apply(cfg({5: {"access": 1}})), True)  # any other port may lose it

    def test_managed_untagged_the_uplink_may_lose_tagged_vlans(self):
        b = self.make(GS348T_MGMT_VLAN="untagged")
        self.assertIs(b.apply(cfg()), True)
        self.assertIs(b.apply(cfg({}, (1,))), True)  # the network deleted
        self.assertNotIn(20, b.read_config().ports[48].tagged)
        n = len(self.sw.sets)
        self.assertIs(b.apply(cfg({48: {"access": 20}})), False)  # its untagged VLAN still stays
        self.assertEqual(len(self.sw.sets), n)

    def test_managed_in_a_tagged_vlan_the_uplink_keeps_that_one(self):
        b = self.make(GS348T_MGMT_VLAN="20")
        with self.assertLogs("dragoman.snmp") as l:  # the uplink does not carry it yet: the setting is wrong
            self.assertIs(b.apply(cfg({5: {"access": 20}})), False)
        self.assertIn("does not carry VLAN 20", "\n".join(l.output))
        self.assertEqual(self.sw.sets, [])
        b.mgmt = ""
        self.assertIs(b.apply(cfg({}, (1, 20, 30))), True)
        b.mgmt, n = "20", len(self.sw.sets)
        with self.assertLogs("dragoman.snmp") as l:
            self.assertIs(b.apply(cfg({}, (1, 30))), False)
        self.assertIn("would lose VLAN 20", "\n".join(l.output))
        self.assertEqual(len(self.sw.sets), n)
        self.assertIs(b.apply(cfg({}, (1, 20))), True)  # another one may go

    def test_an_uplink_without_a_link(self):
        b = self.make(m=mib() | {f"{IF}.8.48": 2})
        with self.assertLogs("dragoman.snmp") as l:
            self.assertIs(b.apply(cfg({5: {"access": 20}})), False)
        self.assertIn("has no link", "\n".join(l.output))
        self.assertEqual(self.sw.sets, [])

    def test_needs_settings(self):
        for e in ({"GS348T_WRITE_COMMUNITY": ""}, {"SNMP_UPLINK": "0"}, {"GS348T_MGMT_VLAN": "5000"}, {"GS348T_MGMT_VLAN": "x"}):
            with self.assertRaises(ValueError):
                self.make(**e)


if __name__ == "__main__":
    unittest.main()

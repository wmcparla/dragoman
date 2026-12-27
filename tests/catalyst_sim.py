"""A Catalyst with classic IOS as an SNMP agent that takes changes, from the definitions in Cisco's MIBs; no real switch's
answers. Port 1 (Gi1/0/1) is the uplink, a trunk with every VLAN; 2 is in VLAN 4 with voice VLAN 3; 3 is a trunk for VLANs 1 and 3; 4 and 5
are in VLAN 1; 6 and 7 are a port-channel. VLANs 1, 3 and 4."""
import socket
import threading

import tests.util  # noqa: F401
import catalyst
import snmp
from snmp import ACCESS_VLAN, D1D, IF, IFX, TRUNK, VOICE_VLAN

EVERY = [b"\x7f" + b"\xff" * 127, b"\xff" * 128, b"\xff" * 128, b"\xff" * 127 + b"\xfe"]
VLANS = (1, 3, 4)


def key(oid):
    return tuple(map(int, oid.split(".")))


def mib():
    m = {f"{snmp.UPTIME}.0": 1, f"{catalyst.OBJECT}.0": "1.3.6.1.4.1.9.1.1208",
         f"{catalyst.DESCR}.0": b"Cisco IOS Software, C2960X Software (C2960X-UNIVERSALK9-M), Version 15.2(7)E14, RELEASE SOFTWARE (fc6)"}
    for v in (*VLANS, 1002):
        m |= {f"{snmp.VTP_VLANS}.2.1.{v}": 1, f"{snmp.VTP_VLANS}.3.1.{v}": 2 if v == 1002 else 1}
    for n in range(1, 8):
        i, trunk = 10100 + n, n in (1, 3, 6, 7)
        m |= {f"{IF}.2.{i}": b"GigabitEthernet1/0/%d" % n, f"{IF}.3.{i}": 6, f"{IF}.7.{i}": 1, f"{IF}.8.{i}": 1, f"{IFX}.1.{i}": b"Gi1/0/%d" % n,
              f"{IFX}.15.{i}": 1000, f"{IFX}.18.{i}": b"", f"{D1D}.1.4.1.2.{n}": i, f"{VOICE_VLAN}.{i}": 3 if n == 2 else 4096,
              f"{TRUNK}.3.{i}": 4, f"{TRUNK}.5.{i}": 1, f"{TRUNK}.13.{i}": 1 if trunk else 4, f"{TRUNK}.14.{i}": 1 if trunk else 2,
              f"{catalyst.GROUP}.{i}": 5001 if n > 5 else i}
        low = catalyst.bitmaps((1, 3)) if n == 3 else EVERY
        m |= {f"{TRUNK}.{c}.{i}": low[k] for k, c in enumerate(snmp.TRUNK_VLANS)}
        if not trunk:
            m[f"{ACCESS_VLAN}.{i}"] = 4 if n == 2 else 1
    return m


def poe():
    """PoE on ports 1 to 5, whose rows start at 1.3 as on a 3560V2: 2 gives power "static" and powers a device, as 4 does on "auto"; 5 is on
    `power inline never`."""
    m = {f"{snmp.MAIN_PSE}.2.1": 370}
    for n in range(1, 6):
        row, mode = f"1.{n + 2}", {2: 2, 5: 4}.get(n, 1)
        m |= {f"{catalyst.POWER}.{row}": mode, f"{snmp.CISCO_PSE}.6.{row}": 30000, f"{snmp.CISCO_PSE}.9.{row}": 6400 if n in (2, 4) else 0,
              f"{snmp.CISCO_PSE}.11.{row}": 1000 + n, f"{snmp.ALIAS}.{1000 + n}.0": f"{IF}.1.{10100 + n}",
              f"{snmp.PSE}.3.{row}": 2 if mode == 4 else 1, f"{snmp.PSE}.6.{row}": 3 if n in (2, 4) else 1, f"{snmp.PSE}.10.{row}": 1}
    return m


class Switch(threading.Thread):
    """`sets` are the changes taken; `bad(oid, value)` may say "error" or "ignore". `answers` are more communities, for reading."""

    def __init__(self, m=None, bad=lambda o, v: None, answers=None):
        super().__init__(daemon=True)
        self.m, self.bad, self.sets, self.answers = m or mib(), bad, [], answers or {}
        self.access = {o.rpartition(".")[2]: v for o, v in self.m.items() if o.startswith(ACCESS_VLAN + ".")}
        self.slow = 0       # that many tries fail before a port that stopped being a trunk takes an access VLAN
        self.saves = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.start()

    def change(self, o, v):
        """The error status, 0 for none."""
        table, _, i = o.rpartition(".")
        act = self.bad(o, v)
        if act == "error":
            return 5
        self.sets.append((o, v))
        if act == "ignore":
            return 0
        if table == ACCESS_VLAN:
            if self.slow:
                self.slow -= 1
                return 12
            if o not in self.m:
                return 12       # a trunk has no row here
            if f"{snmp.VTP_VLANS}.2.1.{v}" not in self.m:
                return 10
            self.access[i] = v
        if table == f"{TRUNK}.13":
            trunk = v in (1, 5)
            self.m[f"{TRUNK}.14.{i}"] = 1 if trunk else 2
            self.m.pop(f"{ACCESS_VLAN}.{i}", None)
            if not trunk:
                self.m[f"{ACCESS_VLAN}.{i}"] = self.access.get(i, 1)
        if table == f"{catalyst.COPY}.14":
            self.saves.append(dict(self.m))
            self.m[f"{catalyst.COPY}.10.{i}"] = 3
            return 0
        self.m[o] = v
        return 0

    def run(self):
        while True:
            try:
                data, peer = self.sock.recvfrom(65535)
            except OSError:
                return
            _, body, _ = snmp.read_tlv(data, 0)
            _, com, pdu = snmp.items(body)
            num, _, bulk, binds = snmp.items(pdu[1])
            error, out, who = 0, b"", com[1].decode()
            if pdu[0] == 0xA3:
                if who != "write":
                    continue
                for _, b in snmp.items(binds[1]):
                    (_, o), (t, v) = snmp.items(b)
                    error = error or self.change(snmp.text_oid(o), snmp.value(t, v))
                out = binds[1]
            else:
                view = {"public": self.m, "write": self.m, **self.answers}.get(who)
                if view is None:
                    continue
                after = key(snmp.text_oid(next(snmp.items(next(snmp.items(binds[1]))[1]))[1]))
                found = sorted((key(o), o, v) for o, v in list(view.items()) if key(o) > after)[:snmp.value(*bulk)]
                size = 0
                for _, o, v in found:
                    size += 40 + (len(v) if isinstance(v, bytes) else 8)
                    if size > 1400 and out:     # as many as fit in a packet, as a real agent
                        break
                    out += snmp.tlv(0x30, snmp.ber_oid(o) + (
                        snmp.tlv(4, v) if isinstance(v, bytes) else snmp.ber_oid(v) if isinstance(v, str) else snmp.ber_int(v)))
                else:
                    if len(found) < snmp.value(*bulk):
                        out += snmp.tlv(0x30, snmp.ber_oid("1.3.9") + snmp.tlv(0x82, b""))
            self.sock.sendto(snmp.tlv(0x30, snmp.ber_int(1) + snmp.tlv(4, com[1]) + snmp.tlv(0xA2, snmp.tlv(2, num[1]) + snmp.ber_int(
                error) + snmp.ber_int(0) + snmp.tlv(0x30, out))), peer)

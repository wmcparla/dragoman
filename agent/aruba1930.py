"""Lets UniFi change an HPE Aruba Instant On 1930 over SNMPv2c: the snmp backend with a write side (docs/aruba1930.md).

Changes VLANs per port (untagged, tagged, or tagged-only), port on or off, port names, and with SNMP_POE=1 also PoE on or off
and power cycles. Switched on with ARUBA1930_CONTROL=1. It then only logs what it would change (dry run) until
ARUBA1930_APPLY=1 as well.

Built from empirical probes on a JL686A (48p Gigabit CL4 PoE 4p SFP+ 370W) running InstantOn_1930_3.0.0.0 (12):
  - VLAN bitmaps are 127 bytes wide; trailing bits hold TRK1..TRK16 (1000..1015) and are preserved untouched.
  - Creating a VLAN requires Name, Egress, Forbidden, Untagged and RowStatus=4 in one SET PDU.
  - A port may never be untagged in two VLANs at once (errorStatus=8): widen egress, clear old untagged, set new untagged,
    move PVID, then narrow old egress.
  - ifAlias accepts at most 64 bytes.
  - Non-LAG ports report dot3adAggPortAttachedAggID equal to their own ifIndex, not 0.
  - Saving copies running-config to startup-config via re-rooted RADLAN rlCopy (1.3.6.1.4.1.11.2.87.2.1.*) synchronously
    (~3.3 s), so ARUBA1930_SAVE=0 by default during bring-up and save uses a single-try 60 s timeout.
"""

import json
import logging
import os
import random
import re
import socket
import time

import backend
import capabilities
import polled
import portcfg
import snmp
from gs348t import ADMIN, ALIAS, DESCR, OBJECT, GS348TBackend, Writer, bit, gauge, integer, octets
from snmp import D1Q, LAG_OF, PSE, SnmpBackend, SnmpError, ber_int, ber_oid, tlv

log = logging.getLogger("dragoman.snmp")

NAME, EGRESS, FORBIDDEN, UNTAGGED, ROW, PVID = (*[f"{D1Q}.3.1.{n}" for n in (1, 2, 3, 4, 5)], f"{D1Q}.5.1.1")
POWER = f"{PSE}.3"                                # pethPsePortAdminEnable: 1 true (on), 2 false (off)
POE_ON, POE_OFF = 1, 2
# Re-rooted RADLAN-COPY-MIB (rlCopy). Only local runningConfig(2) -> local startupConfig(3) is ever written.
COPY_FREE = "1.3.6.1.4.1.11.2.87.3.0"             # rlCopyFreeHistoryIndex
COPY = "1.3.6.1.4.1.11.2.87.2.1"                  # rlCopyEntry
# Re-rooted HPE-HWENVIROMENT / ENTITY-SENSOR-MIB / HPE-SENSORENTMIB (hpe-env_mib.mib, hpe-sensor.mib).
ENV = "1.3.6.1.4.1.11.2.83"
FAN_DESCR, FAN_STATE = f"{ENV}.1.1.1.2", f"{ENV}.1.1.1.3"
PSU_DESCR, PSU_STATE = f"{ENV}.1.2.1.2", f"{ENV}.1.2.1.3"
SENSOR_TYPE, SENSOR_VALUE, SENSOR_OPER = f"{ENV}.2.1.1.1.1", f"{ENV}.2.1.1.1.4", f"{ENV}.2.1.1.1.5"
SENSOR_MAX = f"{ENV}.3.1.2"                       # rlEnvPhySensorMaxValue (C)
FAN_TEMP = f"{ENV}.5.1.1.2"                       # rlEnvFanDataTemp (unit temperature, C)
ENV_STATES = {1: "normal", 2: "warning", 3: "critical", 4: "shutdown", 5: "notPresent", 6: "notFunctioning",
              7: "notAvailable", 8: "backingUp", 9: "readingFailed"}
# Re-rooted HPE-MNG / HPE-LBD-MIB (hpe-mng.mib, hpe-lbd.mib).
CPU_ENABLE = "1.3.6.1.4.1.11.2.1.6"               # rlCpuUtilEnable (1 = true)
CPU_1M = "1.3.6.1.4.1.11.2.1.8"                   # rlCpuUtilDuringLastMinute (0..100; 101 = not measured)
LBD_ENABLE = "1.3.6.1.4.1.11.2.127.1"             # rlLbdEnable (1 = true)
LBD_ADMIN = "1.3.6.1.4.1.11.2.127.4.1.1"          # rlLbdPortAdminStatus (1 = enabled, 2 = disabled)
LBD_OPER = "1.3.6.1.4.1.11.2.127.4.1.2"           # rlLbdPortOperStatus (1 = inactive, 2 = active, 3 = loopDetected)
# Re-rooted HPE-INTERFACES-MIB (hpe-interfaces.mib). Note: swIfSpeedAdminMode uses Mbps on 3.4.3.0 (0 = auto),
# not bps as the MIB description states.
SW_DUPLEX = "1.3.6.1.4.1.11.2.43.1.1.3"           # swIfDuplexAdminMode (1 = none, 2 = half, 3 = full)
SW_SPEED = "1.3.6.1.4.1.11.2.43.1.1.15"           # swIfSpeedAdminMode (Mbps; 0 = auto)
SW_AUTONEG = "1.3.6.1.4.1.11.2.43.1.1.16"         # swIfSpeedDuplexAutoNegotiation (1 = enabled, 2 = disabled)
FORCED_SPEEDS = {10, 100, 1000}                   # verified Mbps values for copper ports (10G SFP+ not yet probed)
# Re-rooted HPE-MACMULTICAST-MIB (hpe-macmulticast.mib).
IGMP_ENABLE = "1.3.6.1.4.1.11.2.55.2.2"           # rlIgmpSnoopEnable (1 = true, 2 = false)
IGMP_QUERIER_GLOBAL = "1.3.6.1.4.1.11.2.55.2.13"  # rlIgmpSnoopQuerierEnable (1 = true, 2 = false)
IGMP_QUERIER_VLAN = "1.3.6.1.4.1.11.2.55.2.12.1.2"  # rlIgmpSnoopQuerierAdminEnable.<vlan> (4094 rows -> use GET)
IGMP_VLAN_ENABLE = "1.3.6.1.4.1.11.2.55.5.5.1.3.1"  # rlIgmpMldSnoopVlanEnable.ipv4.<vlan> (4094 rows -> use GET)
CONFIRM = 20                                      # seconds to wait for a change to read back
SAVE_TIMEOUT = 60                                 # seconds: synchronous flash save (~3.3 s on JL686A)
SAVE_EVERY = 300                                  # seconds between retries of a failed save
CYCLE = 5                                         # seconds without power in a power cycle
NAME_MAX = 64                                     # ifAlias fails with errorStatus=8 at 128


def stranger(descr, oid):
    """Why the switch with this sysDescr and sysObjectID must not be written to; "" for an Aruba Instant On 1930."""
    if oid == snmp.ARUBA1930_OID and re.search(r"\b1930\b", descr):
        return ""
    return (f"the switch does not say that it is an Aruba Instant On 1930, but {descr[:80]!r} (sysDescr), "
            f"{oid or 'nothing'} (sysObjectID)")


def is_sfp(ifs, i):
    """True for SFP+ cages (matching SnmpBackend.read_state), which keep auto-neg=2 and are left untouched."""
    mbps = ifs.get("speed", {}).get(i, 0)
    name = snmp.label(ifs.get("name", {}).get(i)) or snmp.label(ifs.get("descr", {}).get(i))
    return mbps >= 10000 or bool(re.search(r"sfp|ten|xg|10g", name, re.I))


DYNAMIC_OFFERS = frozenset({"overheating", "loop-protection", "igmp-snooping", "port-speed"})


class Raw:
    """What the switch runs, as read: {VLAN: (egress, untagged)}, PVIDs, admin states, names, LAG members, PoE admin."""

    def __init__(self, walk, ports, base, pse=None, get=None, copper=None):
        egress, plain = walk(EGRESS), walk(UNTAGGED)
        sizes = {len(v) for v in (*egress.values(), *plain.values())}
        if len(sizes) != 1 or set(egress) != set(plain):
            raise SnmpError("the VLAN tables are incomplete")
        self.size = sizes.pop()
        self.vlans = {int(v): (int.from_bytes(egress[v]), int.from_bytes(plain[v])) for v in egress}
        port_of = {i: p for p, i in base.items()}
        if any(i not in port_of or not 1 <= port_of[i] <= self.size * 8 for i in ports):
            raise SnmpError("a port is missing from the bridge port table")
        self.index = {n: i for n, i in enumerate(ports, 1)}            # UniFi port -> ifIndex
        self.bridge = {n: port_of[i] for n, i in self.index.items()}   # UniFi port -> bridge port
        pvid, admin, alias, lag = walk(PVID), walk(ADMIN), walk(ALIAS), walk(LAG_OF)
        try:
            self.pvid = {n: pvid[str(p)] for n, p in self.bridge.items()}
            self.on = {n: admin[i] == 1 for n, i in self.index.items()}
        except KeyError as exc:
            raise SnmpError(f"port {exc} is missing from a table") from None
        self.alias = {n: alias.get(i) or b"" for n, i in self.index.items()}
        # Non-LAG ports on Instant On 1930 report their own ifIndex, not 0.
        self.lag = sorted(n for n, i in self.index.items() if lag.get(i, 0) not in (0, int(i)))
        self.pse = dict(pse or {})
        power = walk(POWER) if self.pse else {}
        self.poe = {n: power[k] for n, k in self.pse.items() if k in power}
        lbd_on = walk(LBD_ENABLE).get("0") == 1
        lbd_admin = walk(LBD_ADMIN) if lbd_on else {}
        self.lbd = {n: lbd_admin[i] == 1 for n, i in self.index.items() if i in lbd_admin}
        autoneg, spd, dup = walk(SW_AUTONEG), walk(SW_SPEED), walk(SW_DUPLEX)
        self.autoneg = {n: autoneg[i] for n, i in self.index.items() if i in autoneg}
        self.speed = {
            n: (int(spd[i]), dup.get(i, 3) != 2) if autoneg.get(i) == 2 and isinstance(spd.get(i), int) and spd[i] > 0 else None
            for n, i in self.index.items()
            if i in autoneg and i in spd and (copper is None or n in copper)
            and not (autoneg.get(i) == 2 and spd.get(i) == 0)
        }
        # Targeted GET for IGMP snooping (the per-VLAN tables contain all 4094 VLANs).
        self.igmp = None
        self.querier_global = None
        self.snoop = None
        if get is not None:
            vids = sorted(self.vlans)
            oids = [f"{IGMP_ENABLE}.0"] + [f"{IGMP_VLAN_ENABLE}.{v}" for v in vids]
            got = get(oids)
            if got.get(f"{IGMP_ENABLE}.0") in (1, 2):
                self.igmp = got[f"{IGMP_ENABLE}.0"] == 1
                self.querier_global = None
                # Querier settings are left untouched (UniFi sends igmp_querier_status=false without igmp-snooping-advanced).
                self.snoop = frozenset((v, False) for v in vids if got.get(f"{IGMP_VLAN_ENABLE}.{v}") == 1)

    def same(self, other):
        return all(getattr(self, k) == getattr(other, k)
                   for k in ("vlans", "pvid", "on", "alias", "poe", "lbd", "autoneg", "speed", "igmp", "snoop"))


def target(want, raw):
    """{VLAN: (egress, untagged)} for `want`. Bits that are not one of our ports (TRK1..16, CPU) stay untouched."""
    ours = sum(bit(raw.size, p) for p in raw.bridge.values())
    out = {v: [e & ~ours, u & ~ours] for v, (e, u) in raw.vlans.items()}
    for v in want.vlans:
        out.setdefault(v, [0, 0])
    for n, p in want.ports.items():
        b = bit(raw.size, raw.bridge[n])
        for v in p.tagged | ({p.native} if p.native is not None else set()):
            out[v][0] |= b
        if p.native is not None:
            out[p.native][1] |= b
    # Keep any unsettled untagged bits for ports outside the VLAN (not our ports' membership).
    for v, (_, u) in raw.vlans.items():
        out[v][1] |= u & ours & ~raw.vlans[v][0] & ~out[v][0]
    return {v: tuple(x) for v, x in out.items()}


def moves(raw, old, new, old_pvid, new_pvid):
    """Exact Instant On 1930 VLAN transition order:
      1. Create new VLANs with Name, Egress, Forbidden, Untagged and RowStatus=4 in one SET PDU.
      2. Widen Egress so every port is in its new VLANs before leaving old ones.
      3. Clear departing Untagged bits (the switch forbids a port untagged in two VLANs at once, errorStatus=8).
      4. Set incoming Untagged bits.
      5. Move PVID (Gauge32) for ports whose untagged VLAN changed.
      6. Narrow Egress for ports leaving old VLANs."""
    ours = sum(bit(raw.size, p) for p in raw.bridge.values())
    zero = (0).to_bytes(raw.size)
    ops, now = [], {v: [e, u] for v, (e, u) in old.items()}
    for v in sorted(set(new) - set(old)):
        ops.append((f"VLAN {v}: create", [
            (f"{NAME}.{v}", octets(f"VLAN {v}".encode())),
            (f"{EGRESS}.{v}", octets(zero)),
            (f"{FORBIDDEN}.{v}", octets(zero)),
            (f"{UNTAGGED}.{v}", octets(zero)),
            (f"{ROW}.{v}", integer(4)),
        ]))
        now[v] = [0, 0]
    # 2. Widen Egress
    for v, (e, _) in sorted(new.items()):
        wide = now[v][0] | e
        if wide != now[v][0]:
            ops.append((f"VLAN {v}: add members", [(f"{EGRESS}.{v}", octets(wide.to_bytes(raw.size)))]))
            now[v][0] = wide
    # 3. Clear departing Untagged bits (keep non-our bits and bits remaining untagged in v)
    for v, (_, u) in sorted(new.items()):
        cleared = now[v][1] & (u | ~ours)
        if cleared != now[v][1]:
            ops.append((f"VLAN {v}: clear departing untagged", [(f"{UNTAGGED}.{v}", octets(cleared.to_bytes(raw.size)))]))
            now[v][1] = cleared
    # 4. Set incoming Untagged bits
    for v, (_, u) in sorted(new.items()):
        added = now[v][1] | (u & ours)
        if added != now[v][1]:
            ops.append((f"VLAN {v}: set untagged", [(f"{UNTAGGED}.{v}", octets(added.to_bytes(raw.size)))]))
            now[v][1] = added
    # 5. Move PVID
    for n in sorted(new_pvid):
        if new_pvid[n] is not None and new_pvid[n] != old_pvid[n]:
            ops.append((f"port {n}: untagged VLAN {new_pvid[n]}", [(f"{PVID}.{raw.bridge[n]}", gauge(new_pvid[n]))]))
    # 6. Narrow Egress
    for v, (e, u) in sorted(new.items()):
        if (now[v][0], now[v][1]) != (e, u):
            binds = []
            if now[v][0] != e:
                binds.append((f"{EGRESS}.{v}", octets(e.to_bytes(raw.size))))
            if now[v][1] != u:
                binds.append((f"{UNTAGGED}.{v}", octets(u.to_bytes(raw.size))))
            ops.append((f"VLAN {v}: remove old members", binds))
            now[v] = [e, u]
    return ops


def state_op(raw, n, on):
    return f"port {n}: {'on' if on else 'off'}", [(f"{ADMIN}.{raw.index[n]}", integer(1 if on else 2))]


def name_op(raw, n, name):
    return f"port {n}: name {name.decode('ascii', 'replace')!r}", [(f"{ALIAS}.{raw.index[n]}", octets(name))]


def poe_op(raw, n, mode):
    return f"port {n}: PoE {'off' if mode == POE_OFF else 'on'}", [(f"{POWER}.{raw.pse[n]}", integer(mode))]


def lbd_op(raw, n, on):
    return f"port {n}: loop protection {'on' if on else 'off'}", [(f"{LBD_ADMIN}.{raw.index[n]}", integer(1 if on else 2))]


def speed_ops(raw, n, want):
    """Force (mbps, full) or restore auto (None) on `n`. Separate SETs match verified JL686A swIfTable ordering:
    clear speed/duplex while auto-neg is still disabled (the switch returns SNMP error 10 if auto-neg=1 first)."""
    i = raw.index[n]
    if want is None:
        return [
            (f"port {n}: speed clear", [(f"{SW_SPEED}.{i}", integer(0))]),
            (f"port {n}: duplex full", [(f"{SW_DUPLEX}.{i}", integer(3))]),
            (f"port {n}: speed auto", [(f"{SW_AUTONEG}.{i}", integer(1))]),
        ]
    mbps, full = want
    return [
        (f"port {n}: auto-neg off", [(f"{SW_AUTONEG}.{i}", integer(2))]),
        (f"port {n}: speed {mbps}", [(f"{SW_SPEED}.{i}", integer(mbps))]),
        (f"port {n}: duplex {'full' if full else 'half'}", [(f"{SW_DUPLEX}.{i}", integer(3 if full else 2))]),
    ]


def igmp_ops(old_igmp, old_snoop, want_igmp, want_snoop, vlans):
    """Sync global and per-VLAN IGMP snooping toggles (querier settings stay under switch control)."""
    ops = []
    want_on = {v for v, _ in want_snoop}
    old_on = {v for v, _ in old_snoop}
    if want_igmp != old_igmp:
        ops.append((f"IGMP snooping: {'on' if want_igmp else 'off'}", [(f"{IGMP_ENABLE}.0", integer(1 if want_igmp else 2))]))
    for v in sorted(vlans):
        if (v in want_on) != (v in old_on):
            ops.append((f"VLAN {v}: IGMP snooping {'on' if v in want_on else 'off'}",
                        [(f"{IGMP_VLAN_ENABLE}.{v}", integer(1 if v in want_on else 2))]))
    return ops


def operations(want, raw):
    ops = moves(raw, raw.vlans, target(want, raw), raw.pvid, {n: p.native for n, p in want.ports.items()})
    for n, p in want.ports.items():
        if portcfg.clean_name(snmp.label(raw.alias[n])) != p.name:
            ops.append(name_op(raw, n, (p.name or "").encode()))
        if p.enabled != raw.on[n]:
            ops.append(state_op(raw, n, p.enabled))
        if n in raw.poe and p.poe is not None and p.poe != (raw.poe[n] == POE_ON):
            ops.append(poe_op(raw, n, POE_ON if p.poe else POE_OFF))
        if n in raw.lbd and p.loop != raw.lbd[n]:
            ops.append(lbd_op(raw, n, p.loop))
        if n in raw.speed and p.speed != raw.speed[n]:
            ops += speed_ops(raw, n, p.speed)
    if None not in (raw.igmp, raw.snoop, want.igmp, want.snoop):
        ops += igmp_ops(raw.igmp, raw.snoop, want.igmp, want.snoop, set(raw.vlans) | set(want.vlans))
    return ops


def restore(now, raw):
    """From what the switch runs `now` back to `raw`. VLANs made since then are deleted last."""
    made = sorted(set(now.vlans) - set(raw.vlans))
    ops = moves(raw, now.vlans, {**raw.vlans, **{v: (0, 0) for v in made}}, now.pvid, raw.pvid)
    ops += [name_op(raw, n, raw.alias[n]) for n in raw.alias if raw.alias[n] != now.alias[n]]
    ops += [state_op(raw, n, raw.on[n]) for n in raw.on if raw.on[n] != now.on[n]]
    ops += [poe_op(raw, n, raw.poe[n]) for n in raw.poe if n in now.poe and raw.poe[n] != now.poe[n]]
    ops += [lbd_op(raw, n, raw.lbd[n]) for n in raw.lbd if n in now.lbd and raw.lbd[n] != now.lbd[n]]
    # A copper port whose change stopped halfway reads auto-neg 2, speed 0: it is not in now.speed, as an SFP+ port is not.
    for n in raw.speed:
        if n in now.autoneg and (raw.autoneg[n], raw.speed[n]) != (now.autoneg[n], now.speed.get(n)):
            ops += speed_ops(raw, n, raw.speed[n])
    if None not in (raw.igmp, raw.snoop, now.igmp, now.snoop):
        ops += igmp_ops(now.igmp, now.snoop, raw.igmp, raw.snoop, set(raw.vlans))
    return ops + [(f"VLAN {v}: delete again", [(f"{ROW}.{v}", integer(6))]) for v in made]


def refusals(want, live, raw, uplink, up, protect, most, mgmt=""):
    """Why `want` must not be sent, in words; empty when it may be."""
    if uplink not in want.ports:
        return ["SNMP_UPLINK does not name the uplink port"]
    if no := portcfg.no_link(uplink, up, "SNMP_UPLINK"):
        return no
    out, w, have = [], want.ports[uplink], live.ports[uplink]
    if not w.enabled:
        out.append(f"port {uplink} is the uplink and would be turned off")
    if w.native != have.native:
        out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {have.native} to {w.native}")
    if w.speed != have.speed:
        out.append(f"port {uplink} is the uplink and its forced speed would change")
    lost = have.tagged - w.tagged
    if mgmt == "untagged":
        pass
    elif mgmt:
        if int(mgmt) not in have.tagged | ({have.native} if have.native is not None else set()):
            out.append(f"port {uplink} is the uplink and does not carry VLAN {mgmt} (ARUBA1930_MGMT_VLAN), so the switch is not "
                       "managed in it")
        elif int(mgmt) in lost:
            out.append(f"port {uplink} is the uplink and would lose VLAN {mgmt}, which the agent reaches the switch through "
                       "(ARUBA1930_MGMT_VLAN)")
    elif lost:
        out.append(f"port {uplink} is the uplink and would lose the tagged VLANs {sorted(lost)}, one of which may be the one the "
                   "agent reaches the switch through. Say which one is with ARUBA1930_MGMT_VLAN, or take them off that port on "
                   "the switch yourself")
    out += portcfg.powerless(want, live, uplink)
    out += portcfg.protected(want, live, protect, "ARUBA1930_PROTECT")
    changed = {n: (p, live.ports[n]) for n, p in want.ports.items() if p != live.ports[n]}
    lag_hit = sorted(set(changed) & set(raw.lag))
    if lag_hit:
        out.append(f"ports {lag_hit} are in a link aggregation, which this does not support")
    odd_hit = sorted(n for n in changed if live.ports[n].odd)
    if odd_hit:
        out.append(f"ports {odd_hit} have a VLAN setup UniFi cannot express: change them on the switch first")
    cut = [n for n, (p, h) in changed.items()
           if (p.native, p.enabled, p.poe, p.speed) != (h.native, h.enabled, h.poe, h.speed)]
    if len(cut) > most:
        out.append(f"{len(cut)} ports would change their untagged VLAN, state or PoE at once; the limit is {most} "
                   "(ARUBA1930_MAX_PORTS)")
    return out


def read_env(walk):
    """Read UniFi environment fields and fan/PSU fault strings from re-rooted rlEnv tables."""
    types = walk(SENSOR_TYPE)
    values, opers, limits = (walk(SENSOR_VALUE), walk(SENSOR_OPER), walk(SENSOR_MAX)) if types else ({}, {}, {})
    temps = [
        (int(values[k]), int(limits[k]) if isinstance(limits.get(k), int) and limits[k] > 0 else 0)
        for k, kind in types.items()
        if kind == 8 and opers.get(k) == 1 and isinstance(values.get(k), int)   # 8=celsius, 1=ok
    ]
    unit_temps = [int(v) for v in walk(FAN_TEMP).values() if isinstance(v, int) and v > 0]
    fan_descr, fan_states = walk(FAN_DESCR), walk(FAN_STATE)
    psu_descr, psu_states = walk(PSU_DESCR), walk(PSU_STATE)
    out = {}
    if unit_temps or temps:
        out["has_temperature"] = True
        out["general_temperature"] = max(unit_temps) if unit_temps else max(v for v, _ in temps)
        out["overheating"] = any(limit > 0 and v >= limit for v, limit in temps)
    if any(s != 5 for s in fan_states.values()):   # 5 = notPresent
        out["has_fan"] = True
    # UniFi's inform has no field for failed fans or PSUs, so report them via log warnings.
    alerts = []
    for label_prefix, descr, states in (("fan", fan_descr, fan_states), ("psu", psu_descr, psu_states)):
        for k, st in sorted(states.items()):
            if st not in (1, 5):                   # 1=normal, 5=notPresent
                name = snmp.label(descr.get(k)) or f"{label_prefix} {k}"
                alerts.append(f"{name}: {ENV_STATES.get(st, f'state {st}')}")
    return out, alerts


def read_cpu(walk):
    """Return {"cpu": "<pct>"} from rlCpuUtilDuringLastMinute when measurement is enabled and in 0..100."""
    if walk(CPU_ENABLE).get("0") != 1:
        return {}
    val = walk(CPU_1M).get("0")
    return {"cpu": str(val)} if isinstance(val, int) and 0 <= val <= 100 else {}


def get_oids(client, oids):
    """Targeted SNMPv2c GetRequest (0xA0) in chunks of 32 OIDs, reusing `client`'s unconnected UDP socket."""
    out = {}
    end_all = client.end or time.monotonic() + snmp.READ_TIME
    for start in range(0, len(oids), 32):
        chunk = oids[start:start + 32]
        names = b"".join(tlv(0x30, ber_oid(o) + tlv(5, b"")) for o in chunk)
        number = random.randrange(1, 1 << 31)
        pkt = tlv(0x30, ber_int(1) + tlv(4, client.community.encode()) +
                  tlv(0xA0, ber_int(number) + ber_int(0) + ber_int(0) + tlv(0x30, names)))
        answered = False
        for _ in range(snmp.TRIES):
            if time.monotonic() > end_all:
                raise TimeoutError(f"the switch's tables take longer than {snmp.READ_TIME} s")
            sock = client._socket()
            try:
                sock.sendto(pkt, client._peer)
                end = min(end_all, time.monotonic() + snmp.TIMEOUT)
                while (left := end - time.monotonic()) > 0:
                    sock.settimeout(left)
                    try:
                        data, sender = sock.recvfrom(65535)
                    except TimeoutError:
                        client._reset_socket()
                        break
                    if sender == client._peer and (got := snmp.response(data, number)) is not None:
                        out.update((o, v) for o, v in got if v is not None)
                        answered = True
                        break
            except OSError:
                client._reset_socket()
            if answered:
                break
        if not answered:
            if time.monotonic() > end_all:
                raise TimeoutError(f"the switch's tables take longer than {snmp.READ_TIME} s")
            raise ConnectionError("no SNMP answer (address, community, or the switch's SNMP access list)")
    return out


class ArubaWriter(Writer):
    """Writer reusing one connected UDP socket (avoids Docker Desktop NAT drops) with single-try long-timeout saves."""

    def __init__(self, host, port, community):
        super().__init__(host, port, community)
        self._sock = None

    def _socket(self):
        if self._sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(self.address)
            self._sock = sock
        return self._sock

    def _reset_socket(self):
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _packet(self, binds):
        number = random.randrange(1, 1 << 31)
        body = b"".join(tlv(0x30, ber_oid(o) + v) for o, v in binds)
        pdu = tlv(0xA3, ber_int(number) + ber_int(0) + ber_int(0) + tlv(0x30, body))
        return number, tlv(0x30, ber_int(1) + tlv(4, self.community.encode()) + pdu)

    def set(self, binds):
        number, packet = self._packet(binds)
        for _ in range(snmp.TRIES):
            sock = self._socket()
            try:
                sock.send(packet)
                end = time.monotonic() + snmp.TIMEOUT
                while (left := end - time.monotonic()) > 0:
                    sock.settimeout(left)
                    try:
                        if snmp.response(sock.recv(65535), number) is not None:
                            return
                    except TimeoutError:
                        self._reset_socket()
                        break
            except OSError:
                self._reset_socket()
        raise ConnectionError("no answer to a change (write community, or its access list on the switch)")

    def set_once(self, binds, timeout=SAVE_TIMEOUT):
        number, packet = self._packet(binds)
        sock = self._socket()
        try:
            end = time.monotonic() + timeout
            sock.send(packet)
            while (left := end - time.monotonic()) > 0:
                sock.settimeout(left)
                try:
                    if snmp.response(sock.recv(65535), number) is not None:
                        return
                except TimeoutError:
                    break
        except OSError:
            self._reset_socket()
            raise
        raise ConnectionError("no answer to save request")


class Aruba1930Backend(GS348TBackend):
    """The SNMP write flow (read back every change, undo on mismatch) tailored to Aruba Instant On 1930."""

    def __init__(self, state_dir, mac=None):
        SnmpBackend.__init__(self, state_dir, mac, os.environ.get("ARUBA1930_APPLY", "0") == "1")
        self.protect = portcfg.port_numbers(os.environ.get("ARUBA1930_PROTECT", ""))
        self.most = int(os.environ.get("ARUBA1930_MAX_PORTS", "8"))
        self.mgmt = os.environ.get("ARUBA1930_MGMT_VLAN", "")
        if self.mgmt not in ("", "untagged") and not 1 <= int(self.mgmt) <= 4094:
            raise ValueError("ARUBA1930_MGMT_VLAN must be untagged or a VLAN number, 1-4094")
        self.saving = os.environ.get("ARUBA1930_SAVE", "0") == "1"
        self.limits["max_vlan_count"] = 256
        community = os.environ.get("ARUBA1930_WRITE_COMMUNITY", "")
        if self.apply_enabled and (not community or community == "CHANGE_ME"):
            raise ValueError("ARUBA1930_APPLY=1 needs ARUBA1930_WRITE_COMMUNITY")
        if not self.uplink:
            raise ValueError("ARUBA1930_CONTROL=1 needs SNMP_UPLINK, the port toward the gateway")
        self.writer = ArubaWriter(self.host, self.client.address[1], community) if self.apply_enabled else None
        self._raw, self._save_t, self._stranger = None, 0, "the switch has not said what it is"
        self._want = self._live = None
        self._has_temp = self._has_lbd = self._has_igmp = self._has_speed = False
        self._env_alerts, self._loop_ports = [], []
        self.saved = os.path.join(state_dir, "aruba1930-saved")
        self._journal = os.path.join(state_dir, "aruba1930-note.json")
        try:
            with open(self._journal) as fh:
                self._note = dict(json.load(fh))
        except (OSError, ValueError, TypeError):
            self._note = {}
        self._hold_if_new()
        log.info("Aruba 1930 control: VLANs, port on/off%s and names; %s", ", PoE" if self.poe else "",
                 "APPLY ON: changes are sent to the switch" if self.apply_enabled else "dry run: changes are only logged")

    @property
    def offers(self):
        return (self.features
                | ({"poe"} if self.poe else set())
                | ({"overheating"} if self._has_temp else set())
                | ({"loop-protection"} if self._has_lbd else set())
                | ({"igmp-snooping"} if self._has_igmp else set())
                | ({"port-speed"} if self._has_speed else set()))

    def _copper_ports(self):
        return {n for n, i in enumerate(self.ports, 1) if not is_sfp(self._ifs, i)}

    def capabilities(self):
        return capabilities.inform_fields(self.offers - {"poe"}, **self.limits)

    @snmp.in_time
    def read_state(self):
        rows, sys_info, lldp, _ = super().read_state()
        sys_info = {**sys_info, **read_cpu(self._extra)}
        env, alerts = read_env(self._extra)
        self._has_temp = bool(env.get("has_temperature"))
        if alerts != self._env_alerts:
            if alerts:
                log.info("WARNING: %s hardware: %s", self.host, ", ".join(alerts))
            elif self._env_alerts:
                log.info("snmp: %s hardware sensors are normal again", self.host)
            self._env_alerts = alerts
        lbd_on = self._extra(LBD_ENABLE).get("0") == 1
        oper = self._extra(LBD_OPER) if lbd_on else {}
        self._has_lbd = bool(oper)
        self._has_igmp = self._extra(IGMP_ENABLE).get("0") in (1, 2)
        sw_autoneg, sw_speed, copper = self._extra(SW_AUTONEG), self._extra(SW_SPEED), self._copper_ports()
        self._has_speed = any(i in sw_autoneg and i in sw_speed and not (sw_autoneg.get(i) == 2 and sw_speed.get(i) == 0)
                              for n, i in enumerate(self.ports, 1) if n in copper)
        self._hold_if_new(probed=True)
        if lbd_on:
            looped = sorted(n for n, i in enumerate(self.ports, 1) if oper.get(i) == 3)
            if looped != self._loop_ports:
                if looped:
                    log.info("WARNING: %s loop detected on ports %s", self.host, looped)
                elif self._loop_ports:
                    log.info("snmp: %s loop protection cleared on ports %s", self.host, self._loop_ports)
                self._loop_ports = looped
        return rows, sys_info, lldp, env

    def _write_note(self, **change):
        """Atomic state journal: active power-cycle ports ("cycle") and previously offered features ("offers")."""
        self._note = {k: v for k, v in {**self._note, **change}.items() if v is not None}
        with open(os.open(self._journal + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(self._note, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(self._journal + ".tmp", self._journal)

    def _hold_if_new(self, probed=False):
        """Hold the next config when a new controllable feature appears. Never drop dynamically probed offers at
        start-up (before the first read), so a plain restart does not re-hold an already-running switch."""
        seen = set(self._note.get("offers", self.features))
        new = set(self.offers) - seen - {"overheating"}
        if new and not self.first.held:
            log.info("snmp: new for the controller: %s. Its config is held until it matches %s", ", ".join(sorted(new)), self.host)
            self.first.forgotten()
        keep = (seen & DYNAMIC_OFFERS) if not probed else set()
        updated = sorted(set(self.offers) | keep)
        if self._note.get("offers") != updated:
            self._write_note(offers=updated)

    def adopt_guard(self, login, url=None):
        return self.first.refusal(login, url, "ARUBA1930_APPLY") if self.apply_enabled else None

    @snmp.in_time
    def read_config(self):
        self._live = None
        self._stranger = "the switch has not said what it is"
        descr, oid = self.client.walk(DESCR).get("0"), self.client.walk(OBJECT).get("0")
        self._stranger = stranger(snmp.label(descr), snmp.text_oid(oid) if oid else "")
        live = SnmpBackend.read_config(self)
        base = self._bridge()
        if self.poe:
            self._read_poe(base)
        self._raw = Raw(self.client.walk, self.ports, base, self._poe_keys if self.poe else None,
                        get=lambda oids: get_oids(self.client, oids), copper=self._copper_ports())
        self._has_lbd = bool(self._raw.lbd)
        self._has_igmp = self._raw.igmp is not None
        self._has_speed = bool(self._raw.speed)
        self._hold_if_new(probed=True)
        live = live._replace(
            igmp=self._raw.igmp,
            snoop=self._raw.snoop,
            ports={
                n: p._replace(
                    poe=self._raw.poe[n] == POE_ON if n in self._raw.poe else p.poe,
                    loop=self._raw.lbd.get(n, p.loop),
                    speed=self._raw.speed.get(n, p.speed),
                )
                for n, p in live.ports.items()
            },
        )
        self._live = live
        return live

    def fit(self, want, notes):
        want, live = SnmpBackend.fit(self, want, notes), self._live
        asked = dict(line.partition("=")[::2] for line in (self._cfg or "").split("\n"))
        modes = backend.poe_modes(asked, [n for n, p in live.ports.items() if p.poe is not None and f"switch.port.{n}.poe" in asked])
        igmp_want, snoop_want = want.igmp, want.snoop
        if self._has_igmp:
            # Leave switch IGMP state alone if cached system_cfg predates SW_IGMP_SNOOPING.
            if any(re.fullmatch(r"switch\.vlan\.[0-9]+\.igmp_snooping", k) for k in asked):
                snooping = []
                for k, v in asked.items():
                    m = re.fullmatch(r"switch\.vlan\.([0-9]+)\.id", k)
                    if not m or asked.get(f"switch.vlan.{m[1]}.status", "enabled") != "enabled":
                        continue
                    vid = portcfg.ascii_int(v, 1, 4094)
                    if vid is not None and asked.get(f"switch.vlan.{m[1]}.igmp_snooping") == "true":
                        snooping.append((vid, False))
                igmp_want, snoop_want = bool(snooping), frozenset(snooping)
            else:
                igmp_want, snoop_want = live.igmp, live.snoop
        ports = {}
        for n, p in want.ports.items():
            have = live.ports[n]
            # Keep PoE unchanged for disabled ports or non-PoE SFP+ ports.
            poe_want = modes[n] == "auto" if modes.get(n) in ("auto", "off") and p.enabled and have.poe is not None else have.poe
            loop_want = (asked.get(f"switch.port.{n}.keepalive") == "enabled") if self._has_lbd else have.loop
            speed_want = have.speed
            if n in self._raw.speed:
                if asked.get(f"switch.port.{n}.autoneg") == "disabled" and asked.get(f"switch.port.{n}.speed"):
                    req_spd = portcfg.ascii_int(asked[f"switch.port.{n}.speed"], 1, 10 ** 6)
                    if req_spd in FORCED_SPEEDS:
                        speed_want = (req_spd, asked.get(f"switch.port.{n}.duplex") != "disabled")
                        notes[:] = [note for note in notes if f"port {n}: forced speed" not in note]
                else:
                    speed_want = None
            ports[n] = p._replace(name=(p.name or "")[:NAME_MAX].rstrip() or None, poe=poe_want, loop=loop_want,
                                  speed=speed_want)
        if self._has_lbd:
            notes[:] = [note for note in notes if "loop protection" not in note]
        self._want = want._replace(ports=ports, igmp=igmp_want, snoop=snoop_want)
        return self._want

    def refused(self, want, live):
        if self._stranger:
            return [self._stranger]
        up = {n for n, i in enumerate(self.ports, 1) if self._ifs["oper"].get(i) == 1}
        return refusals(want, live, self._raw, self.uplink, up, self.protect, self.most, self.mgmt)

    def _operations(self, want, raw):
        return operations(want, raw)

    def _restore(self, now, raw):
        return restore(now, raw)

    # --- power cycle ------------------------------------------------------------------------------------------------
    def power_cycle(self, port):
        why = "a dry run" if not self.apply_enabled else "the first config is held" if self.first.held else \
            "the uplink" if port == self.uplink else "in ARUBA1930_PROTECT" if port in self.protect else ""
        if not why:
            try:
                self.read_config()
                state = self._raw.poe.get(port)
                why = self._stranger or ("no PoE there, or it is off" if state != POE_ON else
                                         "in a link aggregation" if port in self._raw.lag else "")
            except polled.ERRORS as exc:
                why = str(exc)
        if why:
            log.info("power-cycle port %d: not done (%s)", port, why)
            return
        # Journal before cutting power so an agent crash mid-cycle restores power on restart.
        self._write_note(cycle={**self._note.get("cycle", {}), str(port): POE_ON})
        try:
            self._set([(f"{POWER}.{self._raw.pse[port]}", integer(POE_OFF))])
            log.info("power-cycle port %d: power off for %d s", port, CYCLE)
            time.sleep(CYCLE)
        except polled.ERRORS as exc:
            log.info("power-cycle port %d: %s", port, exc)
        self._power_back()

    def _power_back(self):
        """Restore PoE on every port left in the power-cycle journal. True when none remains."""
        for port, mode in list(self._note.get("cycle", {}).items()):
            try:
                if not self.writer:
                    raise SnmpError("ARUBA1930_APPLY is 0")
                self.read_config()
                key = self._raw.pse[int(port)]
                self._set([(f"{POWER}.{key}", integer(mode))])
                if self.client.walk(POWER).get(key) != mode:
                    raise SnmpError("it does not read back")
            except (*polled.ERRORS, KeyError) as exc:
                log.info("WARNING: port %s may be without PoE after a power cycle (%s); trying again", port, exc)
                return False
            left = {k: v for k, v in self._note["cycle"].items() if k != port}
            self._write_note(cycle=left or None)
            log.info("power-cycle port %s: power is on again", port)
        return True

    def tick(self):
        if self._note.get("cycle"):
            self._power_back()
        super().tick()

    def unsettled(self):
        return not self._power_back()

    def save(self):
        """With ARUBA1930_SAVE=1 saves running-config to startup-config via re-rooted RADLAN rlCopy. False: try again later."""
        left = "ARUBA1930_SAVE is 0; Save Configuration on the switch saves them"
        if self.saving:
            try:
                if self._stranger:
                    raise SnmpError(f"nothing is saved: {self._stranger}")
                row = self.client.walk(COPY_FREE.rpartition(".")[0]).get("0")
                if not isinstance(row, int) or row < 1:
                    row = random.randrange(1, 10000)
                self.writer.set_once([
                    (f"{COPY}.3.{row}", integer(1)),    # rlCopySourceLocation = local
                    (f"{COPY}.7.{row}", integer(2)),    # rlCopySourceFileType = runningConfig
                    (f"{COPY}.8.{row}", integer(1)),    # rlCopyDestinationLocation = local
                    (f"{COPY}.12.{row}", integer(3)),   # rlCopyDestinationFileType = startupConfig
                    (f"{COPY}.17.{row}", integer(4)),   # rlCopyRowStatus = createAndGo
                ], timeout=SAVE_TIMEOUT)
                left = ""
            except polled.ERRORS as exc:
                left = str(exc)
        if left:
            log.info("%sthe settings of %s are not saved (%s): a restart of the switch loses them",
                     "WARNING: " if self.saving else "", self.host, left)
            if self.saving:
                return False
        else:
            log.info("translator: saved on %s", self.host)
        with open(self.saved, "w") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S\n"))
        return True

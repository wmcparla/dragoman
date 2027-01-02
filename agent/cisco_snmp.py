"""The Cisco backend's optional SNMPv2c reader. CISCO_PORTS remains the port map."""

import re

import cisco_telemetry
import snmp

ENGINE_TIME = "1.3.6.1.6.3.10.2.1.3"     # SNMP-FRAMEWORK-MIB, seconds
SUFFIX = {"bytes": "octets", "unicast": "unicast-pkts", "broadcast": "broadcast-pkts",
          "multicast": "multicast-pkts", "dropped": "discards", "errors": "errors"}
STAT = {f"{way}_{field}": f"{direction}-{suffix}" for way, direction in (("rx", "in"), ("tx", "out"))
        for field, suffix in SUFFIX.items()}


class Telemetry:
    def __init__(self, host, port, community, names):
        self.client = snmp.Client(host, port, community)
        self.links = cisco_telemetry.LinkWatch()
        self.names = tuple(names)
        if not self.names or len(set(self.names)) != len(self.names):
            raise snmp.SnmpError("CISCO_PORTS: expected distinct interface names")
        self.aliases = {}
        for name in self.names:
            short = name.replace("TenGigabitEthernet", "Te").replace("GigabitEthernet", "Gi")
            self.aliases[short] = self.aliases[name] = name

    def _indices(self):
        """Resolve each configured port again after a reboot or stack change. Require both names to agree."""
        types, names, descriptions = (self.client.walk(snmp.PORT_COLUMNS[k]) for k in ("type", "name", "descr"))
        found = {}
        for i in names.keys() | descriptions.keys():
            name = self.aliases.get(snmp.label(names.get(i)))
            descr = snmp.label(descriptions.get(i))
            if name is None and descr not in self.aliases:
                continue
            if (not name or name != descr or name in found or types.get(i) not in snmp.ETHERNET
                    or not re.fullmatch(r"[1-9][0-9]{0,9}", i) or int(i) > 2147483647):
                raise snmp.SnmpError(f"inconsistent or ambiguous IF-MIB identity at ifIndex {i}")
            found[name] = i
        for name in self.names:
            if name not in found:
                raise snmp.SnmpError(f"missing {name} in IF-MIB")
        return found

    @snmp.in_time
    def interfaces(self):
        """All configured interfaces, or a failed poll. Missing state must never look like a link down."""
        indices = self._indices()
        walk = self.client.walk
        admin, oper, speed = (walk(snmp.PORT_COLUMNS[k]) for k in ("admin", "oper", "speed"))
        changed, mtu = walk(f"{snmp.IF}.9"), walk(f"{snmp.IF}.4")
        counters = snmp.read_counters(walk)
        out = {}
        for name in self.names:
            i = indices[name]
            a, o, rate = admin.get(i), oper.get(i), speed.get(i, 0)
            stats = {STAT[k]: column[i] for k, column in counters.items() if i in column}
            # Exclude testing and unknown. A missing optic or a lower layer down is a known down state.
            if (a not in (1, 2) or o not in (1, 2, 6, 7) or (o == 1 and (a != 1 or not rate))
                    or any(type(v) is not int or not 0 <= v <= 0xffffffff for v in (rate, changed.get(i, 0), mtu.get(i, 0)))
                    or any(type(v) is not int or not 0 <= v < 2**64 for v in stats.values())):
                raise snmp.SnmpError(f"invalid or missing IF-MIB state for {name}")
            out[name] = {
                "up": o == 1, "admin_up": a == 1, "last_change": changed.get(i, 0),
                "speed": rate if o == 1 else None, "speed_bps": rate * 1_000_000,
                "full_duplex": True, "flowctrl": False, "mtu": mtu.get(i, 0), "flaps": 0,
                "stats": stats,
            }
        return out

    @snmp.in_time
    def macs(self):
        indices = self._indices()
        base = {int(p): str(i) for p, i in self.client.walk(f"{snmp.D1D}.1.4.1.2").items()}

        def complete(table, late):
            if table and not base:
                raise snmp.SnmpError("missing bridge port map")
            if late or len(table) > snmp.MAX_ROWS:
                raise snmp.SnmpError("incomplete forwarding table")

        learned, _ = snmp.bridge_macs(self.client, base, complete)
        return {name: learned[i] for name, i in indices.items() if i in learned}

    @snmp.in_time
    def lldp(self):
        chassis = self.client.walk(f"{snmp.LLDP}.4.1.1.5")
        if not chassis:
            return []
        self._indices()
        # LLDP port numbers need not be ifIndexes or bridge ports. Match local ids by verified name only.
        ports = {name: n for n, name in enumerate(self.names, 1)}
        walk = self.client.walk
        kinds, remote = walk(f"{snmp.LLDP}.4.1.1.4"), walk(f"{snmp.LLDP}.4.1.1.7")
        local, descr = walk(f"{snmp.LLDP}.3.7.1.3"), walk(f"{snmp.LLDP}.4.1.1.8")
        out = []
        for key, raw in chassis.items():
            number = key.split(".")[1]
            idx = ports.get(self.aliases.get(snmp.label(local.get(number))))
            chassis_id = snmp.chassis_mac(kinds.get(key), raw)
            if idx and chassis_id:
                out.append(snmp.lldp_row(idx, chassis_id, remote.get(key, b""), descr.get(key)))
        return out

    @snmp.in_time
    def stats(self):
        return snmp.cisco_stats(self.client.walk)

    @snmp.in_time
    def uptime(self):
        # sysUpTime rolls over after 497 days. A false reboot here can trigger a configuration push.
        values = self.client.walk(ENGINE_TIME)
        seconds = values.get("0")
        if len(values) != 1 or type(seconds) is not int or not 0 <= seconds <= 2147483647:
            raise snmp.SnmpError("missing or invalid snmpEngineTime.0")
        return seconds

    def environment(self):
        return {}

    def transceivers(self):
        return {}

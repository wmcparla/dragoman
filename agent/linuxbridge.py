"""Show a Linux bridge from a read-only file produced by tools/linuxbridge-snapshot.py (docs/linuxbridge.md)."""

import json
import logging
import os
import re
import stat
import time

import polled
import portcfg

log = logging.getLogger("dragoman.linuxbridge")
MAX_BYTES = 4 * 1024 * 1024
MAX_AGE = 60
MAC = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")


def unicast(mac):
    return isinstance(mac, str) and MAC.fullmatch(mac) and int(mac[:2], 16) & 1 == 0 and mac != "00:00:00:00:00:00"


def fresh(captured):
    return -15 <= time.time() - captured <= MAX_AGE


def snapshot(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("expected a regular snapshot file")
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("bridge snapshot too large")
    return json.loads(data)


def number(n):
    if type(n) is not int or n < 0:
        raise ValueError("expected a non-negative integer in the bridge snapshot")
    return n


def addresses(entries, ports, uplink, native, own):
    """No clients on the uplink. A MAC learned on two VLANs retains both entries."""
    found = {name: set() for name in ports}
    for entry in entries:
        port, mac, tag = entry["port"], entry["mac"], entry["vlan"]
        if port not in found:
            raise ValueError("unknown port in the forwarding table")
        if port == uplink or not unicast(mac) or mac.lower() in own:
            continue
        if tag is None:
            if native is None:
                continue
            tag = native
        if not 1 <= number(tag) <= 4094:
            raise ValueError("invalid VLAN in the bridge snapshot")
        found[port].add((mac.lower(), tag))
    return {name: [{"mac": mac, "vlan": tag, "static": False} for mac, tag in sorted(macs)]
            for name, macs in found.items()}


def neighbours(entries, live, own):
    out = []
    for entry in entries:
        idx, mac = live.get(entry["port"]), entry["chassis"]
        if not idx or not unicast(mac) or mac.lower() in own:
            continue
        port, descr = entry["id"], entry["descr"]
        if not isinstance(port, str) or not 1 <= len(port) <= 255 or not port.isprintable():
            continue
        if not isinstance(descr, str) or not descr.isprintable():
            descr = ""
        out.append({"local_port_idx": idx, "local_port_name": f"Port {idx}", "chassis_id": mac.upper(),
                    "port_id": port, "port_descr": descr[:255], "is_wired": True})
    return out


def physical(idx, name, link, macs):
    up, enabled, speed = link["up"], link["enabled"], number(link["speed"])
    if type(up) is not bool or type(enabled) is not bool or up != bool(speed) or up and not enabled:
        raise ValueError("inconsistent link state in the bridge snapshot")
    if up and link["duplex"] not in ("full", "half"):
        raise ValueError("unknown duplex on a live port")
    counters = {f"{side}_{key}": number(link["stats"][side][key])
                for side in ("rx", "tx") for key in ("bytes", "packets", "errors", "dropped")}
    return polled.row(idx, name, up, speed, sfp=False, full_duplex=link["duplex"] == "full", enable=enabled,
                      macs=macs if up else (), counters=counters)


class LinuxBridgeBackend(polled.PolledBackend):
    label, docs = "linuxbridge", "docs/linuxbridge.md"
    features = frozenset({"device-ssh"})
    read_only = True

    def __init__(self, state_dir, mac=None):
        env = os.environ
        self.path = env.get("LINUXBRIDGE_SNAPSHOT", "/run/linuxbridge/snapshot.json")
        super().__init__(state_dir, mac, self.path, env["LINUXBRIDGE_PORTS"].split(","), int(env["LINUXBRIDGE_UPLINK"]),
                         False, False, "")
        self.expected = env["LINUXBRIDGE_CHASSIS"].lower()
        self.own = {(mac or "").lower(), self.expected}
        self.native = int(env["LINUXBRIDGE_NATIVE_VLAN"]) if "LINUXBRIDGE_NATIVE_VLAN" in env else None
        self.captured = None

    def read_state(self):
        sample = snapshot(self.path)
        captured = number(sample["captured"])
        if not fresh(captured):
            raise ValueError("bridge snapshot too old or in the future")
        if not isinstance(sample["fdb"], list) or not isinstance(sample["neighbors"], list):
            raise ValueError("expected a forwarding table and a neighbour list")
        links = sample["ports"]
        if set(links) != set(self.ports):
            raise ValueError("bridge members differ from LINUXBRIDGE_PORTS")
        if any(link.get("chassis") != self.expected for link in links.values()):
            raise ValueError("local LLDP identity differs from LINUXBRIDGE_CHASSIS")
        clients = addresses(sample["fdb"], self.ports, self.ports[self.uplink - 1], self.native, self.own)
        rows = [physical(i, name, links[name], clients[name]) for i, name in enumerate(self.ports, 1)]
        live = {row["name"]: row["port_idx"] for row in rows if row["up"]}
        peers = neighbours(sample["neighbors"], live, self.own)
        uptime = number(sample["uptime"])
        self.chassis, self.captured = self.expected, captured
        return rows, {"uptime": uptime}, peers, {}

    def tick(self):
        before = self.captured
        super().tick()
        if self.captured is not None and before == self.captured:
            self.table_stale = True

    def offline(self):
        # A stopped collector leaves a perfectly readable file. Never keep sending that reading indefinitely.
        return super().offline() or (self.captured is not None and not fresh(self.captured))

    def problem(self):
        if self.offline():
            return "no current Linux bridge snapshot: not informing"
        return None

    def read_config(self):
        return portcfg.Config({p["port_idx"]: portcfg.Port(enabled=p["enable"]) for p in self.table()})

    def apply(self, system_cfg):
        # Like the SG200, compare only what we know. Never seed the controller or write to the bridge.
        want, _ = portcfg.parse(system_cfg, len(self.ports))
        for i, port in self.read_config().ports.items():
            if want.ports[i].enabled != port.enabled:
                log.info("linuxbridge: port %d is %s, left as it is (read-only)", i, "enabled" if port.enabled else "disabled")
        return True

    def push(self, want, live):
        raise AssertionError("the Linux bridge backend is read-only")

    def reboot(self, reply):
        return False

"""Show a Linux bridge over a restricted SSH command (docs/linuxbridge.md)."""

import asyncio
import json
import logging
import os
import re
import stat

import asyncssh

import polled
import portcfg

log = logging.getLogger("dragoman.linuxbridge")
MAX_BYTES = 4 * 1024 * 1024
TIMEOUT = 30
FDB_PORT_MAX = 1024    # as in the collector: a port with more learned addresses is shown without clients
MAC = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")


def unicast(mac):
    return isinstance(mac, str) and MAC.fullmatch(mac) and (int(mac[:2], 16) & 1) == 0 and mac != "00:00:00:00:00:00"


def private_key(path):
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) not in (0o400, 0o600) or info.st_size > 65536:
                raise ValueError("expected an owner-only key file")
            return asyncssh.import_private_key(f.read(65536))
    except (OSError, ValueError, asyncssh.Error):
        raise ValueError("check LINUXBRIDGE_KEY_FILE (unencrypted SSH key, mode 0400 or 0600)") from None


def number(n):
    if type(n) is not int or n < 0:
        raise ValueError("expected a non-negative integer in the bridge snapshot")
    return n


def addresses(entries, ports, uplink, native, own):
    """{port: clients} and the ports with more than FDB_PORT_MAX entries, which get none.

    No clients on the uplink. A MAC learned on two VLANs retains both entries."""
    found, seen = {name: set() for name in ports}, dict.fromkeys(ports, 0)
    for entry in entries:
        port, mac, tag = entry["port"], entry["mac"], entry["vlan"]
        if port not in found:
            raise ValueError("unknown port in the forwarding table")
        seen[port] += 1
        if port == uplink or not unicast(mac) or mac.lower() in own:
            continue
        if tag is None:
            if native is None:
                continue
            tag = native
        if not 1 <= number(tag) <= 4094:
            raise ValueError("invalid VLAN in the bridge snapshot")
        found[port].add((mac.lower(), tag))
    over = {name for name, n in seen.items() if n > FDB_PORT_MAX}
    return {name: [{"mac": mac, "vlan": tag, "static": False} for mac, tag in sorted(macs) if name not in over]
            for name, macs in found.items()}, over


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
    up, enabled, speed = link["up"], link["enabled"], link.get("speed")
    if type(speed) is not int or speed < 0 or (up and not speed):
        raise ValueError(f"{name}: unknown speed")
    if type(up) is not bool or type(enabled) is not bool or up != bool(speed) or (up and not enabled):
        raise ValueError(f"{name}: inconsistent link state in the bridge snapshot")
    if up and link.get("duplex") not in ("full", "half"):
        raise ValueError(f"{name}: unknown duplex on a live port")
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
        super().__init__(state_dir, mac, env["LINUXBRIDGE_HOST"], env["LINUXBRIDGE_PORTS"].split(","),
                         int(env["LINUXBRIDGE_UPLINK"]), False, env.get("LINUXBRIDGE_REPIN", "0") == "1", "LINUXBRIDGE_REPIN")
        self.port = int(env.get("LINUXBRIDGE_PORT", "22"))
        self.user = env["LINUXBRIDGE_USER"]
        self.key = private_key(env.get("LINUXBRIDGE_KEY_FILE", "/run/secrets/linuxbridge"))
        self.expected = env["LINUXBRIDGE_CHASSIS"].lower()
        self.own = {(mac or "").lower(), self.expected}
        self.native = int(env["LINUXBRIDGE_NATIVE_VLAN"]) if "LINUXBRIDGE_NATIVE_VLAN" in env else None
        self.cut = set()    # ports shown without clients, because they learned too many addresses

    async def _snapshot(self):
        # A dedicated key, no agent or user SSH config. The host forces the collector, whatever command is requested.
        async with asyncio.timeout(TIMEOUT), self.pins.ssh(
                self.host, self.port, username=self.user, client_keys=[self.key], config=None, agent_path=None,
                preferred_auth="publickey", disable_trivial_auth=True, agent_forwarding=False) as conn:
            proc = await conn.create_process("dragoman-linuxbridge", request_pty=False, encoding=None, stderr=asyncssh.DEVNULL)
            proc.stdin.write_eof()
            data = bytearray()
            while chunk := await proc.stdout.read(65536):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError("bridge snapshot too large")
            await proc.wait_closed()
            if proc.exit_status != 0:
                raise ValueError("the Linux bridge collector failed (docs/linuxbridge.md)")
            return json.loads(data)

    def read_state(self):
        try:
            sample = asyncio.run(self._snapshot())
        except asyncssh.Error as exc:
            raise ConnectionError(f"bridge SSH: {type(exc).__name__}") from None
        except TimeoutError:
            raise TimeoutError("Linux bridge read timed out") from None
        if not isinstance(sample["fdb"], list) or not isinstance(sample["neighbors"], list):
            raise ValueError("expected a forwarding table and a neighbour list")
        links = sample["ports"]
        if set(links) != set(self.ports):
            raise ValueError("bridge members differ from LINUXBRIDGE_PORTS")
        if any(link.get("chassis") != self.expected for link in links.values()):
            raise ValueError("local LLDP identity differs from LINUXBRIDGE_CHASSIS")
        cut = sample.get("fdb_cut", [])    # ports the collector left out of the table; older collectors do not say
        if not isinstance(cut, list) or any(name not in self.ports for name in cut):
            raise ValueError("unknown port among those left out of the forwarding table")
        uplink = self.ports[self.uplink - 1]
        clients, over = addresses(sample["fdb"], self.ports, uplink, self.native, self.own)
        cut = (over | set(cut)) - {uplink}
        rows = [physical(i, name, links[name], clients[name]) for i, name in enumerate(self.ports, 1)]
        live = {row["name"]: row["port_idx"] for row in rows if row["up"]}
        peers = neighbours(sample["neighbors"], live, self.own)
        uptime = number(sample["uptime"])
        self.chassis = self.expected
        if cut != self.cut:
            for name in sorted(cut - self.cut):
                log.info("WARNING: linuxbridge: %s has learned more than %d addresses: its clients are not shown "
                         "(docs/linuxbridge.md)", name, FDB_PORT_MAX)
            for name in sorted(self.cut - cut):
                log.info("linuxbridge: the clients on %s are shown again", name)
            self.cut = cut
        return rows, {"uptime": uptime}, peers, {}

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

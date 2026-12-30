#!/usr/bin/env python3
"""Print one private reading of a Linux bridge for the linuxbridge backend (docs/linuxbridge.md).

Run on the bridge host. Only the Python standard library, iproute2, sysfs and an existing lldpd are needed.
"""

import argparse
import collections
import json
from pathlib import Path
import subprocess
import sys

NET = Path("/sys/class/net")
UPTIME = Path("/proc/uptime")
ROOT_LIMIT = "4"    # seconds; less than read() waits
FDB_PORT_MAX = 1024    # learned addresses listed for one port; a port with more has none listed


def read(*argv):
    # sudo itself may stall before it starts timeout. Popen's context manager would then wait
    # without a limit for a process we may not signal. Keep its pipes separate from SSH.
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with proc.stdout, proc.stderr:
        try:
            data, error = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except PermissionError:
                pass
            raise
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, stderr=error)
    return json.loads(data)


def linkinfo(links, name):
    return links.get(name, {}).get("linkinfo", {})


def members(links, bridge, owner=""):
    """The ports of one plain bridge, or of a bridge over VLAN interfaces for the same tag."""
    info = linkinfo(links, bridge)
    kind = info.get("info_kind", "unknown kind")
    if kind != "bridge" or info.get("info_data", {}).get("vlan_filtering") != 0:
        raise ValueError(f"{owner}{bridge} ({kind}): expected a bridge with vlan_filtering off")
    return [name for name, link in links.items() if link.get("master") == bridge]


def vlan(link):
    info = link.get("linkinfo", {})
    return info.get("info_kind") == "vlan"


def port_map(links, bridge, ports):
    """(bridge, member) -> (physical port, tag). Follow the lower link even when a VLAN interface was renamed."""
    mapping = {(bridge, name): (name, None) for name in ports}
    # The host takes a VLAN interface's tag on its port before the base bridge sees it. In a VRF it is routed.
    tagged = {link["master"]: name for name, link in links.items()
              if vlan(link) and link.get("link") in ports and link.get("master")
              and linkinfo(links, link["master"]).get("info_kind") != "vrf"}
    for br, owned in tagged.items():
        tags = {}
        for name in members(links, br, f"{owned} in "):
            link = links[name]
            if not vlan(link) or link.get("link") not in ports:
                raise ValueError(f"VLAN bridge {br} includes an unrelated port, {name}")
            data = link["linkinfo"]["info_data"]
            tags[name] = f"{data['protocol']} {data['id']}"
            if data["protocol"] != "802.1Q" or len(set(tags.values())) != 1 or not 1 <= data["id"] <= 4094:
                raise ValueError(f"expected one 802.1Q tag in VLAN bridge {br}, not {tags}")
            mapping[br, name] = link["link"], data["id"]
    return mapping


def learned(entries, mapping, local):
    for entry in entries:
        if not entry.get("master") or entry.get("state") in ("static", "permanent") or "self" in entry.get("flags", []):
            continue
        key = entry["master"], entry["ifname"]
        if key not in mapping or entry["mac"].lower() in local:
            continue
        port, tag = mapping[key]
        if entry.get("vlan", tag) != tag:
            raise ValueError("unexpected VLAN in the forwarding table")
        yield {"port": port, "mac": entry["mac"], "vlan": tag}


def capped(fdb):
    """The table without the ports that learned more than FDB_PORT_MAX addresses, and the names of those ports.

    Any device on a port can fill the table. Its port then loses its client list; the reading and the other ports stay."""
    count = collections.Counter(entry["port"] for entry in fdb)
    cut = sorted(port for port, n in count.items() if n > FDB_PORT_MAX)
    return [entry for entry in fdb if entry["port"] not in cut], cut


def link_value(path, convert=str):
    # Let the agent reject the reading with the port name. It discards the collector's stderr.
    try:
        return convert(path.read_text().strip())
    except (OSError, ValueError):
        return None


def physical(link):
    path = NET / link["ifname"]
    if link["link_type"] != "ether" or not (path / "device").exists() or link["linkinfo"].get("info_kind"):
        raise ValueError(f"expected physical Ethernet ports on the base bridge, not {link['ifname']}")
    up = "LOWER_UP" in link["flags"] and "UP" in link["flags"]
    return {"enabled": "UP" in link["flags"], "up": up, "stats": link["stats64"],
            "speed": link_value(path / "speed", int) if up else 0,
            "duplex": link_value(path / "duplex") if up else "unknown"}


def lldp_command(path, sudo):
    """Run the timer as root so it can stop a privileged LLDP query."""
    return ["sudo", "-n", "--", "/usr/bin/timeout", ROOT_LIMIT, path] if sudo else [path]


def lldp(cli, table):
    return read(*cli, "-f", "json0", "show", table)["lldp"][0].get("interface", [])


def chassis(row):
    ident = row["chassis"][0]["id"][0]
    return ident["value"].lower() if ident["type"] in ("mac", "local") else None


def snapshot(bridge, cli):
    links = {link["ifname"]: link for link in read("ip", "-j", "-d", "-s", "link", "show")}
    ports = {name: physical(links[name]) for name in members(links, bridge)}
    mapping = port_map(links, bridge, ports)
    local = {link["address"].lower() for link in links.values() if link.get("address")}
    try:
        fdb, cut = capped(list(learned(read("bridge", "-j", "fdb", "show"), mapping, local)))
    except subprocess.TimeoutExpired:    # a table too long to print in read()'s time: no port has its clients listed
        fdb, cut = [], sorted(ports)
    for row in lldp(cli, "interfaces"):
        if row["name"] in ports:
            ports[row["name"]]["chassis"] = chassis(row)
    if not ports or not all(port.get("chassis") for port in ports.values()):
        raise ValueError("expected an LLDP chassis ID on every physical port")
    peers = []
    for row in lldp(cli, "neighbors"):
        if row["name"] in ports and row["via"] == "LLDP":
            port = row["port"][0]
            peers.append({"port": row["name"], "chassis": chassis(row), "id": port["id"][0]["value"],
                          "descr": port.get("descr", [{}])[0].get("value", "")})
    uptime = int(float(UPTIME.read_text().split()[0]))
    return {"uptime": uptime, "ports": ports, "fdb": fdb, "fdb_cut": cut, "neighbors": peers}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bridge", help="base bridge, e.g. br0")
    parser.add_argument("--lldpcli", default="lldpcli", help="path to lldpcli")
    parser.add_argument("--sudo-lldp", action="store_true", help="use sudo -n for the two lldpcli reads only")
    args = parser.parse_args()
    if args.sudo_lldp and not Path(args.lldpcli).is_absolute():
        parser.error("--sudo-lldp needs an absolute --lldpcli path")
    try:
        print(json.dumps(snapshot(args.bridge, lldp_command(args.lldpcli, args.sudo_lldp))))
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError) as exc:
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            sys.stderr.buffer.write(exc.stderr)
        sys.exit(f"Cannot read the Linux bridge: {exc}")

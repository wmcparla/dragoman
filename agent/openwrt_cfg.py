"""The parts of UniFi's system_cfg the OpenWrt translators read (docs/protocol.md, "What arrives for each change").

Pure parsing, no switch: cisco.parse_cfg reads the same keys for the Catalyst, but sits in a module that imports its
SSH and RESTCONF code, so this one carries its own.
"""

import re


def parse(text):
    """system_cfg text -> {"vlans": {index: {"id", "mode", "status"}}, "ports": {idx: {key: value, "vlan_modes":
    {vlan index: mode}}}, "stp_status", "stp_version", "stp_priority"}. Disabled VLANs are left out."""
    kv = {}
    for line in text.split("\n"):
        k, sep, v = line.partition("=")
        if sep:
            kv[k.strip()] = v.strip()
    vlans = {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.vlan\.(\d+)\.(id|mode|status)", k)
        if m:
            vlans.setdefault(int(m.group(1)), {})[m.group(2)] = v
    vlans = {i: d for i, d in vlans.items() if d.get("status", "enabled") == "enabled" and d.get("id")}
    ports = {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.port\.(\d+)\.([\w.\-]+)", k)
        if m:
            ports.setdefault(int(m.group(1)), {})[m.group(2)] = v
        m = re.fullmatch(r"switch\.vlan\.(\d+)\.port\.(\d+)\.mode", k)
        if m:
            ports.setdefault(int(m.group(2)), {}).setdefault("vlan_modes", {})[int(m.group(1))] = v
    return {"vlans": vlans, "ports": ports, "stp_status": kv.get("switch.stp.status"),
            "stp_version": kv.get("switch.stp.version"), "stp_priority": kv.get("switch.stp.priority")}

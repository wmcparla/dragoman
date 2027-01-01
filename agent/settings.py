"""Every environment variable the agent reads, checked before it starts (docs/deploy.md, "Settings").

SPEC is the one list of settings: name, default, which backend reads it, how its value is checked and what it does.
dragoman.py calls check_or_exit() before anything else, so a wrong value stops the agent with one line per
problem and exit code 78 (EX_CONFIG) instead of a traceback, or a flag that silently stays off. The settings table
in docs/deploy.md is generated from SPEC (tools/env-table.py) and tests/test_settings.py fails when the table, SPEC
and the variables the code reads disagree.

Values of secret settings are never printed, not even in an error.
"""

import ipaddress
import os
import re
import sys
import urllib.parse
from typing import Callable, NamedTuple, Optional

import capabilities
import discover
import envfile
import iosxe_sfp
import portcfg

EX_CONFIG = 78   # sysexits.h: configuration error
# A variable with one of these prefixes that is not in SPEC is a typo or a leftover, never ignored silently.
PREFIXES = ("DEVICE_", "SWITCH_", "PLC_", "CISCO_", "CISCO12_", "ROUTEROS_", "SWOS_", "TPLINK_", "ZYXEL_", "HORACO_", "RTLP_", "JUNOS_", "FASTIRON_", "EDGESWITCH_", "DELLOS6_", "SG200_", "SG300_", "SG350_", "SNMP_", "EDGEOS_", "GS348T_", "CATALYST_", "IOSXE_", "ARUBA1930_", "EPC_", "NETGEAR_", "MOBILITYEXPRESS_", "LINUXBRIDGE_", "CONTROLLER_", "HEARTBEAT_")


class Setting(NamedTuple):
    name: str
    default: Optional[str]      # None: no default (unset means off, or required for its backend)
    scope: str                  # "all", "real" (all but sim), a backend's name, or "image" (its health check)
    check: Optional[Callable]   # value -> None, or raises ValueError with the reason; None: any non-empty text
    doc: str
    secret: bool = False
    required: bool = False      # required when its backend runs
    empty_ok: bool = False      # the code reads an empty value as unset
    found: str = ""             # required, but discover.py can find it: what the docs' table says instead


# --- value checks ------------------------------------------------------------------------------------------------

def flag(v):
    if v not in ("0", "1"):
        raise ValueError("must be 0 or 1")


def choice(*options):
    def check(v):
        if v not in options:
            raise ValueError(f"must be one of {', '.join(options)}")
    return check


def integer(lo=None, hi=None):
    def check(v):
        try:
            n = int(v)
        except ValueError:
            raise ValueError("must be a whole number") from None
        if (lo is not None and n < lo) or (hi is not None and n > hi):
            raise ValueError(f"must be {lo}-{hi}" if hi is not None else f"must be at least {lo}")
    return check


def mgmt_vlan(v):
    if v != "untagged" and not (re.fullmatch("[0-9]{1,4}", v) and 1 <= int(v) <= 4094):
        raise ValueError("must be untagged or a VLAN number, 1-4094")


def number(lo=0):
    def check(v):
        try:
            n = float(v)
        except ValueError:
            raise ValueError("must be a number") from None
        if n != n or n < lo:
            raise ValueError(f"must be a number of at least {lo}")
    return check


def inform_url(v):
    try:
        parts = urllib.parse.urlsplit(v)
        parts.port   # raises ValueError for a bad port
    except ValueError as exc:
        raise ValueError(f"is not a URL ({exc})") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("must be http://<controller>:8080/inform")
    if parts.username is not None or parts.query or parts.fragment:
        raise ValueError("must not carry a login, query or fragment")


def mac(v):
    if not re.fullmatch(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", v):
        raise ValueError("must be six hex bytes separated by colons, e.g. 74:83:c2:12:34:56")
    if int(v[:2], 16) & 1:
        raise ValueError("is a multicast address; a device MAC has the low bit of its first byte clear")


def ipv4(v):
    try:
        ipaddress.IPv4Address(v)
    except ValueError:
        raise ValueError("must be an IPv4 address") from None


def host(v):
    if any(c.isspace() for c in v) or "/" in v:
        raise ValueError("must be a host name or address")


def features(v):
    unknown = sorted(set(f for f in v.split(",") if f) - set(capabilities.FEATURES))
    if unknown:
        raise ValueError(f"unknown features {', '.join(unknown)} (known: {', '.join(sorted(capabilities.FEATURES))})")


def ap_name(v):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", v):
        raise ValueError("must be 1-32 letters, digits, dots, dashes or underscores")


def port_list(v):
    portcfg.expand_ports(v)


def rtlp_lldp(v):
    for item in v.split(","):
        item = item.strip()
        if not item:
            continue
        port, sep, rest = item.partition("=")
        port = port.strip()
        if not sep or not (port.isdigit() and 1 <= int(port) <= 48):
            raise ValueError("must be port=mac[/port] entries separated by commas, e.g. 7=74:83:c2:12:34:56/46")
        addr, slash, remote = rest.partition("/")
        mac(addr.strip())
        remote = remote.strip()
        if slash and remote and not (remote.isdigit() and 1 <= int(remote) <= 1024):
            raise ValueError("the remote port after / must be 1-1024")


def cisco_ports(v):
    # The backend's own parser says the rest, below: importing it reads settings that are not checked yet.
    for part in v.split(","):
        if not re.fullmatch(r"(Gi|Te)\d+/\d+/\d+(-\d+)?", part.strip()):
            raise ValueError(f"bad port spec {part!r}; expected e.g. Gi1/0/1-24,Te1/1/3-4")


def routeros_ports(v):
    portcfg.expand_ports(v, bare=True)


def linuxbridge_ports(v):
    ports = v.split(",")
    if (len(set(ports)) != len(ports) or len(ports) < 2 or
            any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", p) for p in ports)):
        raise ValueError("list at least two distinct interface names, e.g. eth0,eth1")


def port_numbers(v):
    portcfg.port_numbers(v)


def nsdp_password(v):
    try:
        v.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("must be ASCII") from None
    if len(v) > 19:
        raise ValueError("must be at most 19 characters")


def index_list(v):
    if v != "auto" and not re.fullmatch(r"[0-9]{1,10}(-[0-9]{1,10})?(,[0-9]{1,10}(-[0-9]{1,10})?)*", v):
        raise ValueError("must be auto, or interface numbers like 1-24,49-52")
    for part in v.split(",") if v != "auto" else ():
        lo, _, hi = part.partition("-")
        if not int(lo) <= int(hi or lo) < int(lo) + 128:
            raise ValueError(f"{part} is not a rising range of at most 128 interfaces")


def iosxe_poe_ports(v):
    if not re.fullmatch(r"[1-9][0-9]?(,[1-9][0-9]?)*", v):
        raise ValueError("list each port separately, e.g. 2,5")
    ports = portcfg.port_numbers(v)
    if len(ports) != len(v.split(",")) or max(ports) > 48:
        raise ValueError("must be distinct copper port numbers from 1 to 48")


def iosxe_poe_cycle_target(v):
    from iosxe_poe import CycleTarget
    CycleTarget.parse(v)


def ssh_fingerprint(v):
    # OpenSSH prints 32 bytes in unpadded base64. The last character has only four data bits.
    if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]", v):
        raise ValueError("must be an OpenSSH SHA256 fingerprint, including SHA256:")


def ssh_login_field(v):
    if not v.isprintable():
        raise ValueError("must not contain control characters")


def icx_list(v):
    if v != "auto":
        import fastiron
        fastiron.expand(v)


def sg300_ports(v):
    """The 300 series' own port numbers, as a list like "1-8,10"."""
    if v != "auto":
        import sg300_cli
        sg300_cli.expand_ports(v)


def cisco_port_list(v):
    if v != "auto":
        import cisco12
        cisco12.expand_ports(v)


def edgeswitch_list(v):
    if v != "auto":
        import edgeswitch
        edgeswitch.expand(v)


def dellos6_list(v):
    if v != "auto":
        portcfg.expand_ports(v)


def sg350_list(v):
    if v != "auto":
        import sg350
        sg350.expand(v)


def readable_file(v):
    if not os.path.isfile(v) or not os.access(v, os.R_OK):
        raise ValueError("is not a readable file in the container (mount it)")


# --- the settings ------------------------------------------------------------------------------------------------

SPEC = [
    # Where and what
    Setting("INFORM_URL", "http://controller:8080/inform", "all", inform_url,
            "The controller's inform URL, `http://<controller>:8080/inform`."),
    Setting("STATE_DIR", "/state", "all", None,
            "Where the agent keeps its key, the controller's config texts, its message log, the heartbeat and the "
            "switch's pinned identity. Mount a volume here; it must be writable by the container's user (uid 1000)."),
    Setting("DEVICE_BACKEND", "sim", "all", choice("sim", "cisco", "cisco12", "routeros", "swos", "swos_full", "tplink", "zyxel", "netgear_web", "horaco", "rtlplayground", "junos", "fastiron", "edgeswitch", "dellos6", "sg350", "sg300", "snmp", "engenius", "sg200", "netgear_nsdp", "edgeos",
                                             "mobilityexpress", "linuxbridge", "homeplug"),
            "`sim` (a simulated switch with made-up traffic), `cisco` (a Catalyst on IOS-XE, `docs/cisco.md`), `cisco12` (a Catalyst on classic IOS 12.2 over SSH, `docs/cisco12.md`), `routeros` (a "
            "MikroTik, `docs/routeros.md`), `swos` (a MikroTik on SwOS Lite, `docs/swos.md`), "
            "`swos_full` (a MikroTik on full SwOS, `docs/swos_full.md`), "
            "`homeplug` (a read-only powerline pair, `docs/homeplug.md`), "
            "`tplink` (a TP-Link Easy Smart, `docs/tplink.md`), `zyxel` (a Zyxel GS1200, `docs/zyxel.md`), "
            "`netgear_web` (a Netgear GS308Ev4, `docs/netgear_web.md`), `horaco` (a Horaco or the same switch under another brand, "
            "`docs/horaco.md`), `rtlplayground` (an RTL8372 or RTL8373 switch on RTLPlayground, `docs/rtlplayground.md`), "
            "`junos` (a Juniper EX or QFX, `docs/junos.md`), `fastiron` (a Brocade or Ruckus ICX, `docs/fastiron.md`), "
            "`edgeswitch` (a Ubiquiti EdgeSwitch, `docs/edgeswitch.md`), `dellos6` (a Dell N-Series, `docs/dellos6.md`), `sg200` (an eight-port Cisco SG200, read-only, "
            "`docs/sg200.md`), `sg350` (a Cisco of the 350 and 550 series, "
            "`docs/sg350.md`), `sg300` (a Cisco 300 series on firmware 1.x over SSH, read-only, `docs/sg300.md`), `linuxbridge` (a Linux bridge, read-only, `docs/linuxbridge.md`), `snmp` (TP-Link Omada, Netgear "
            "and others, read-only by default, `docs/snmp.md`), `netgear_nsdp` (a Netgear "
            "ProSAFE Plus over NSDP, `docs/netgear-nsdp.md`) or `mobilityexpress` (an access point of a Cisco Mobility Express, "
            "`docs/mobilityexpress.md`), `edgeos` (an EdgeRouter, presented to the controller as a UniFi gateway, read-only, `docs/edgeos.md`)."),
    Setting("SWITCH_TYPE", None, "general", None,
            "Instead of `DEVICE_BACKEND`, with the four below: general names for the chosen switch's own settings "
            "(\"Settings in a file\", above).", empty_ok=True),
    Setting("SWITCH_HOST", None, "general", None, "For its `..._HOST`.", empty_ok=True),
    Setting("SWITCH_USER", None, "general", None, "For its `..._USER`.", empty_ok=True),
    Setting("SWITCH_PASSWORD", None, "general", None, "For its `..._PW`, or `SNMP_COMMUNITY`.", secret=True, empty_ok=True),
    Setting("SWITCH_UPLINK", None, "general", None, "For its `..._UPLINK`.", empty_ok=True),
    Setting("DEVICE_MAC", None, "all", mac,
            "The device's identity. Use a Ubiquiti OUI (recent Protect releases refuse other prefixes and Network "
            "may follow) with the low three bytes derived from something stable, e.g. a hash of the switch's "
            "serial. A new MAC is a new device: the controller adopts it again. Two agents with one MAC are one "
            "device to the controller, so there is no default. Left out, the agent makes one at its first start and keeps "
            "it, on most backends (`docs/setup.md`, \"What dragoman finds itself\").", required=True, found="made by the agent, or required"),
    Setting("DEVICE_MODEL", "US24PRO", "all", None,
            "The UniFi model code it poses as (`docs/testing.md` has tested choices). It also picks the bootloader, board "
            "revision and manufacturer reported (`docs/protocol.md`, \"Hardware identity\")."),
    Setting("DEVICE_MODEL_DISPLAY", "USW-Pro-24-PoE", "all", None, "The model's display name."),
    Setting("DEVICE_SYSID", "0", "all", integer(0),
            "The catalog's `systemIdHexadecimal` for the model, as a decimal number; `0` leaves it out."),
    Setting("DEVICE_VERSION", "8.0.8.17876", "all", None, "The firmware version it reports."),
    Setting("DEVICE_HOSTNAME", "lab-sw01", "all", None, "Initial device name, until the controller names it."),
    Setting("DEVICE_IP", None, "all", ipv4,
            "The address to report when the controller cannot reach the container's own (bridge networking); "
            "publish the adoption SSH port there (`docs/deploy.md`, \"Networking\").", empty_ok=True),
    Setting("DEVICE_SSH_PORT", "22", "all", integer(1, 65535),
            "The port of the agent's SSH server, which a controller's SSH adoption reaches on port 22 of "
            "`DEVICE_IP`. Below 1024 the container needs `net.ipv4.ip_unprivileged_port_start=0`."),
    # Lifecycle
    Setting("DEVICE_FEATURES_OFF", None, "all", features,
            "Features the backend honours but must not claim, a comma list of `capabilities.FEATURES` names: the "
            "controller then offers and sends nothing for them, and the switch's own setting is left alone. The "
            "Catalyst can withhold `lldp-med`, `egress-rate-limit`, `loop-protection`, `dot1x`, `l3-routing`, "
            "`acl-ip` and `igmp-snooping` (with `igmp-snooping-advanced`) (`docs/cisco.md`, \"Withheld features\"); the "
            "MikroTik, ICX and EdgeSwitch `igmp-snooping`; a Horaco `lacp`, `isolation`, `storm-control`, `egress-rate-limit` "
            "and `igmp-snooping`; a Dell those of `docs/dellos6.md`, \"What it sets\"; the others nothing.",
            empty_ok=True),
    Setting("FIRST_PUSH", "hold", "real", choice("hold", "apply"),
            "`hold`: the controller's first config after an adoption is applied only once it matches the switch; "
            "`apply`: as it comes (`docs/seed.md`)."),
    Setting("DEVICE_FORGET_ON_REJECT", "0", "all", flag,
            "`0`: a run of empty-body HTTP 400s on the adopted key (a Forget whose setdefault never arrived) is only "
            "logged; `1` puts the agent back on the default key, pending. Anyone who can answer the informs can send "
            "such 400s and then adopt the agent, so set `1` only on a network you trust (`docs/protocol.md`, "
            "\"Lifecycle\")."),
    Setting("DEVICE_CONSOLE", "0", "all", flag,
            "`1` turns on the SSH console (the backend's CLI for a login with the site's device credentials). The "
            "controller's debug console does not use it (`docs/protocol.md`, \"Device SSH\")."),
    Setting("DEVICE_ACCEPT_UPGRADE", "0", "all", flag,
            "`1` makes a firmware upgrade look done: silent for `DEVICE_UPGRADE_SILENCE` seconds, then the new "
            "version (`docs/protocol.md`). Nothing is installed."),
    Setting("DEVICE_UPGRADE_SILENCE", "90", "all", integer(0, 3600),
            "Seconds of silence for an accepted upgrade (the heartbeat goes on meanwhile)."),
    Setting("DEVICE_CFG_HISTORY", "0", "all", integer(0, 10000),
            "How many of the controller's past config texts to keep under `STATE_DIR/cfg/`, secrets redacted, for "
            "comparing versions; `0` keeps none (older copies are deleted at start). The current config is always "
            "kept, whole, in `system_cfg.txt` (an access point's without the Wi-Fi passwords)."),
    Setting("HEARTBEAT_MAX_AGE", "300", "image", integer(30),
            "The health check fails when the agent's loop has not written its heartbeat for this many seconds."),
    # Controller REST access (seeding)
    Setting("CONTROLLER_URL", None, "real", None,
            "Optional REST access to the controller, to write the switch's own port settings into its device record "
            "after an adoption (`docs/seed.md`): `https://<console>` or a self-hosted controller's "
            "`https://<host>:8443`.", empty_ok=True),
    Setting("CONTROLLER_API_KEY", None, "real", None,
            "A UniFi OS console's API key; or `CONTROLLER_USER` + `CONTROLLER_PASS`. Keep it in an env file.",
            secret=True, empty_ok=True),
    Setting("CONTROLLER_USER", None, "real", None, "A self-hosted controller's local admin.", empty_ok=True),
    Setting("CONTROLLER_PASS", None, "real", None, "That admin's password. Keep it in an env file.",
            secret=True, empty_ok=True),
    Setting("CONTROLLER_SITE", "default", "real", None, "The site's short name.", empty_ok=True),
    Setting("CONTROLLER_CA", None, "real", readable_file,
            "A PEM file in the container to verify the controller's certificate with.", empty_ok=True),
    Setting("CONTROLLER_PIN", None, "real", None,
            "Instead of a CA: the SHA-256 fingerprint of the controller's certificate (a UniFi OS console's own "
            "self-signed one).", empty_ok=True),
    Setting("CONTROLLER_INSECURE", "0", "real", flag, "`1` skips the certificate check (a self-signed lab controller)."),
    # Simulated backend
    Setting("DEVICE_COPPER_PORTS", "24", "sim", integer(0, 64), "Copper ports, numbered first."),
    Setting("DEVICE_SFP_PORTS", "2", "sim", integer(0, 16), "SFP+ cages after them; the last port is the uplink."),
    Setting("DEVICE_COPPER_MEDIA", "GE", "sim", None, "Copper port media: `GE`, or `2P5GE` for 2.5G."),
    Setting("DEVICE_COPPER_CAPS", "1048623", "sim", integer(0),
            "Copper `speed_caps` bitmap (`1048687` for 2.5G, as a USW Flex 2.5G reports)."),
    Setting("DEVICE_COPPER_SPEED", "1000", "sim", integer(10, 100000), "Copper link speed in Mbit/s."),
    Setting("DEVICE_CLIENTS", "0", "sim", integer(0, 4096), "This many made-up clients on its connected ports."),
    Setting("DEVICE_FEATURES", "the Catalyst's", "sim", features,
            "What it claims to the controller, a comma list of `capabilities.FEATURES` names (default: what the "
            "Catalyst backend honours; empty claims nothing).", empty_ok=True),
    Setting("DEVICE_POE_PORTS", "all copper ports", "sim", integer(0, 64),
            "PoE on the first this many copper ports (`0` for none)."),
    Setting("DEVICE_POE_CAPS", "35", "sim", integer(0, 255),
            "Their `poe_caps` bits (35: 802.3af, at and bt type 3; add 4 for passive 24 V, 8 for passthrough)."),
    Setting("DEVICE_POE_BUDGET", "400", "sim", integer(0, 10000), "The PoE budget in watts."),
    Setting("DEVICE_POE_CYCLE", "5", "sim", number(0), "Seconds a power cycle cuts a port's power."),
    Setting("DEVICE_STACK_UNITS", "1", "sim", integer(1, 4),
            "Experimental: `2`-`4` makes it report a stack of that many units, each with the port and PoE settings above "
            "(`docs/protocol.md`, \"Stacking\"; UniFi Network 10.6.109 made a switch stack of two simulated units, no "
            "hardware involved)."),
    # Catalyst backend
    Setting("CISCO_HOST", None, "cisco", host, "The Catalyst's management address.", required=True),
    Setting("CISCO_USER", None, "cisco", None, "Its login (privilege 15).", required=True),
    Setting("CISCO_PW", None, "cisco", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("CISCO_PORTS", None, "cisco", cisco_ports,
            "Port map, UniFi port 1 first, e.g. `Gi1/0/1-24,Te1/1/3-4`. Left out: the ports the switch says it has "
            "(`docs/setup.md`, \"What dragoman finds itself\").", required=True, found="found on the switch"),
    Setting("CISCO_APPLY", "0", "cisco", flag,
            "`1` applies the translated config; `0` only logs the commands it would send."),
    Setting("CISCO_SAVE", "0", "cisco", flag,
            "`1` runs `write memory` after every push IOS took without an error; `0` changes the running config "
            "only."),
    Setting("CISCO_UPLINK", None, "cisco", integer(0),
            "UniFi port number of the uplink (unset or `0`: the port the agent takes it to be). DHCP snooping "
            "trusts only this port (or its port-channel) and stays off without it; 802.1X is not claimed without "
            "it (it never closes the uplink). Never power-cycled.",
            empty_ok=True),
    Setting("CISCO_REQUIRE_UPLINK", "1", "cisco", flag,
            "`1` stops the informs while the uplink is down (`CISCO_UPLINK`'s port, or every port without it), so "
            "the controller shows the switch disconnected, as a real one with its uplink unplugged; `0` keeps "
            "informing (a bench switch managed only out of band)."),
    Setting("CISCO_STP_MODE", "rapid-pvst", "cisco", choice("rapid-pvst", "mst"),
            "`mst` runs one tree with UniFi's RSTP switches (`docs/cisco.md`)."),
    Setting("CISCO_QOS_SOFTMAX", None, "cisco", None,
            "`100`-`1200` sets `qos queue-softmax-multiplier`, `default` resets it, unset leaves it alone; 1200 "
            "stops a 3850's microburst drops behind a 10G uplink (`docs/cisco.md`).", empty_ok=True),
    Setting("CISCO_RADIUS_VRF", None, "cisco", None,
            "The VRF the switch sends 802.1X's RADIUS requests from, e.g. `Mgmt-vrf` for a Catalyst managed through "
            "Gi0/0 (unset: the global routing table). The servers come from the controller (`docs/cisco.md`, "
            "\"802.1X\").", empty_ok=True),
    Setting("CISCO_RADIUS_SOURCE", None, "cisco", None,
            "The source interface of those requests, e.g. `GigabitEthernet0/0` (unset: IOS chooses).", empty_ok=True),
    Setting("CISCO_VERIFY_MIN", "10", "cisco", number(0),
            "Minutes between drift checks of the running config; `0` turns them off."),
    Setting("CISCO_STALE_MAX", "600", "cisco", integer(1),
            "Seconds of failed RESTCONF reads after which the agent stops informing (the controller shows the "
            "switch disconnected) and the health check fails, until a read works again (`docs/cisco.md`, "
            "\"Identity pinning\")."),
    Setting("CISCO_REPIN", "0", "cisco", flag,
            "`1` replaces the pinned TLS certificate and SSH host key with what the switch presents next, once per "
            "start (after replacing or resetting a switch); unset it afterwards."),
    Setting("CISCO_ALLOW_RELOAD", "0", "cisco", flag, "`1` lets the controller's Restart reload the switch."),
    Setting("CISCO_POWERCYCLE_BOUNCE", "0", "cisco", flag,
            "`1` turns a PoE power-cycle into a link bounce on a switch without PoE."),
    Setting("CISCO_POWERCYCLE_PAUSE", "5", "cisco", number(0), "Seconds the bounced port stays down."),
    # MikroTik backend
    Setting("ROUTEROS_HOST", None, "routeros", host, "The switch's management address.", required=True),
    Setting("ROUTEROS_PORT", "443", "routeros", integer(1, 65535), "The port of its HTTPS service (`www-ssl`)."),
    Setting("ROUTEROS_USER", None, "routeros", None, "Its login (`docs/routeros.md` has the group it needs).",
            required=True),
    Setting("ROUTEROS_PW", None, "routeros", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("ROUTEROS_PORTS", None, "routeros", routeros_ports,
            "Port map, UniFi port 1 first, e.g. `ether1-24,sfp-sfpplus1-2`. Left out: the ports of the bridge, as the switch "
            "has them (`docs/routeros.md`, \"What it finds itself\").", required=True, found="found on the switch"),
    Setting("ROUTEROS_BRIDGE", "bridge", "routeros", None, "The bridge those ports are in."),
    Setting("ROUTEROS_APPLY", "0", "routeros", flag, "`1` applies the translated config; `0` only logs what differs."),
    Setting("ROUTEROS_READ_ONLY", "0", "routeros", flag,
            "`1` only shows the switch: nothing is ever sent that could change it, the controller is offered no switch "
            "feature, and its config is ignored (`docs/routeros.md`, \"Read-only\")."),
    Setting("ROUTEROS_READ_EVERY", "0", "routeros", integer(0, 300),
            "Seconds between readings of the switch, for one with a slow CPU; `0` reads it before every inform."),
    Setting("ROUTEROS_UPLINK", None, "routeros", integer(0),
            "UniFi port number of the uplink (unset or `0`: the port the agent takes it to be).", empty_ok=True),
    Setting("ROUTEROS_PROTECT", None, "routeros", port_numbers,
            "UniFi port numbers the agent must never change, e.g. `1,5-7`: a config that would change anything on one is refused "
            "whole (`docs/routeros.md`, \"Ports it must not change\").", empty_ok=True),
    Setting("ROUTEROS_ROLLBACK", "60", "routeros", integer(30, 600),
            "Seconds after which the switch undoes a change the agent has not confirmed (`docs/routeros.md`, "
            "\"Applying\")."),
    Setting("ROUTEROS_ALLOW_REBOOT", "0", "routeros", flag,
            "`1` lets the controller's Restart restart the switch (its login needs the `reboot` policy)."),
    Setting("ROUTEROS_POE", "0", "routeros", integer(0, 10000),
            "The switch's PoE budget in watts, which turns PoE on in the controller; `0` leaves PoE alone. Written from "
            "MikroTik's manual and never run on a switch (`docs/routeros.md`, \"PoE\")."),
    Setting("ROUTEROS_REPIN", "0", "routeros", flag,
            "`1` replaces the pinned TLS certificate with what the switch presents next, once per start; unset it "
            "afterwards."),
    # MikroTik SwOS Lite and full SwOS backends
    Setting("SWOS_HOST", None, "swos_any", host, "The switch's management address.", required=True),
    Setting("SWOS_PORT", "80", "swos_any", integer(1, 65535), "The port of its web page (HTTP only)."),
    Setting("SWOS_USER", None, "swos_any", None, "Its login, `admin` on SwOS.", required=True),
    Setting("SWOS_PW", None, "swos_any", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("SWOS_SFP", "2", "swos", integer(0, 48), "How many of its ports, the last ones, are SFP+ cages."),
    Setting("SWOS_APPLY", "0", "swos_any", flag, "`1` applies the translated config; `0` only logs what differs."),
    Setting("SWOS_UPLINK", None, "swos_any", integer(0),
            "Port number of the uplink, required with `SWOS_APPLY=1`: its untagged VLAN and link are never changed "
            "(unset or `0`: the port the agent takes it to be).", empty_ok=True),
    Setting("SWOS_PROTECT", None, "swos_any", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole "
            "(`docs/swos.md`, \"Where the agent may run\"; `docs/swos_full.md`, \"Changing the switch\").", empty_ok=True),
    Setting("SWOS_POE_BUDGET", "0", "swos_full", integer(0, 10000),
            "The switch's PoE budget in watts, from its data sheet (450 on a CRS328-24P-4S+), which shows PoE in the "
            "controller; `0` leaves PoE out."),
    Setting("SWOS_SHOW_VLANS", "0", "swos_full", flag,
            "`1` tells the controller that the switch has VLANs, so its record can hold the VLANs of each port. A VLAN "
            "changed there is only logged, unless `SWOS_APPLY=1`, which always tells it."),
    # HomePlug pair, read only
    Setting("PLC_SNAPSHOT", None, "homeplug", None, "Read-only path to a fresh `plctool -m` snapshot.", required=True),
    Setting("PLC_FIRST", None, "homeplug", mac, "First adapter MAC (logical port 1).", required=True),
    Setting("PLC_SECOND", None, "homeplug", mac, "Second adapter MAC (logical port 2).", required=True),

    # TP-Link Easy Smart backend
    Setting("TPLINK_DRIVER", "standard", "tplink", choice("standard", "sg1024de-v2"), "Select the legacy TL-SG1024DE v2 driver."),
    Setting("TPLINK_LOGIN_FILE", None, "tplink", readable_file, "Two lines, user then password. Replaces both login variables.", secret=True),
    Setting("TPLINK_PEER", None, "tplink", host, "Optional SNMPv3 peer of the legacy switch uplink."),
    Setting("TPLINK_PEER_INDEX", None, "tplink", integer(1, 2147483647), "Peer interface index."),
    Setting("TPLINK_PEER_NAME", None, "tplink", None, "Exact peer ifName, checked at each read."),
    Setting("TPLINK_PEER_ALIAS", None, "tplink", None, "Optional expected peer ifAlias."),
    Setting("TPLINK_LOCAL_SAMPLES", "0", "tplink", flag, "Write latest.json and rotating history.jsonl on the v2 driver."),
    Setting("TPLINK_TRAFFIC_ESTIMATE", "0", "tplink", flag, "Estimate access port octets from peer counters on the v2 driver."),
    Setting("TPLINK_TRAFFIC_WINDOW", "300", "tplink", integer(60, 1800), "Rolling window in seconds."),
    Setting("TPLINK_HOST", None, "tplink", host, "The switch's management address.", required=True),
    Setting("TPLINK_PORT", "80", "tplink", integer(1, 65535), "The port of its web page (HTTP only)."),
    Setting("TPLINK_USER", None, "tplink", None, "Its login, usually `admin`.", required=True),
    Setting("TPLINK_PW", None, "tplink", None,
            "Its password. It travels in clear text; keep it in an env file.", secret=True, required=True),
    Setting("TPLINK_UPLINK", None, "tplink", integer(1, 48),
            "Port number of the uplink: its untagged VLAN and link are never changed.", required=True),
    Setting("TPLINK_PROTECT", None, "tplink", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole "
            "(`docs/tplink.md`, \"Where the agent may run\").", empty_ok=True),
    Setting("TPLINK_APPLY", "0", "tplink", flag, "`1` applies the translated config; `0` only logs what differs."),
    Setting("TPLINK_READ_ONLY", "0", "tplink", flag,
            "`1` only shows the switch: the agent asks for its login and four pages, and refuses to send anything else. "
            "The controller is offered no VLANs."),
    # Zyxel GS1200 backend
    Setting("ZYXEL_HOST", None, "zyxel", host, "The switch's management address.", required=True),
    Setting("ZYXEL_PORT", "80", "zyxel", integer(1, 65535), "The port of its web page (HTTP only)."),
    Setting("ZYXEL_PW", None, "zyxel", None,
            "Its password. It is only scrambled on the network; keep it in an env file.", secret=True, required=True),
    Setting("ZYXEL_UPLINK", None, "zyxel", integer(0, 48),
            "Port number of the uplink: it never leaves a VLAN and its untagged one never changes. Unset or `0`, the agent shows "
            "the port it takes it to be, and `ZYXEL_APPLY=1` is refused.", empty_ok=True),
    Setting("ZYXEL_PROTECT", None, "zyxel", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole "
            "(`docs/zyxel.md`, \"Where the agent may run\").", empty_ok=True),
    Setting("ZYXEL_APPLY", "0", "zyxel", flag, "`1` applies the translated VLANs; `0` only logs what it would send."),
    Setting("ZYXEL_READ_ONLY", "0", "zyxel", flag, "`1` only shows the switch: the controller is offered no VLANs."),
    # Netgear NSDP backend (GS108PEv2, GS116Ev2, JGS516PE)
    Setting("NETGEAR_NSDP_HOST", None, "netgear_nsdp", host, "The switch's management address.", required=True),
    Setting("NETGEAR_NSDP_PORT", "63322", "netgear_nsdp", integer(1, 65535), "The switch's NSDP UDP port (63322)."),
    Setting("NETGEAR_NSDP_CLIENT_PORT", "63321", "netgear_nsdp", integer(1, 65535),
            "The local UDP port bound for NSDP requests/replies (63321). One agent per host/port."),
    Setting("NETGEAR_NSDP_PW", None, "netgear_nsdp", nsdp_password,
            "The switch's admin password (read-only runs require it too). ASCII, at most 19 characters. It is XOR-obfuscated on the wire; keep it in an env file.",
            secret=True, required=True),
    Setting("NETGEAR_NSDP_UPLINK", None, "netgear_nsdp", integer(1, 48),
            "Port number of the uplink: its link and untagged VLAN are never changed.", required=True),
    Setting("NETGEAR_NSDP_UPLINK_CHASSIS_MAC", None, "netgear_nsdp", mac,
            "Optional: MAC address of the device directly connected to NETGEAR_NSDP_UPLINK (for example the upstream UniFi switch). "
            "When set, the agent reports a synthetic LLDP neighbour on that port so the controller can place this switch in its topology; "
            "the GS116Ev2/JGS516PE have no LLDP. Requires NETGEAR_NSDP_UPLINK_PORT_ID.", empty_ok=True),
    Setting("NETGEAR_NSDP_UPLINK_PORT_ID", None, "netgear_nsdp", None,
            "Optional: the upstream device's port id for the synthetic LLDP neighbour (for a UniFi switch, e.g. `Port 2`). "
            "Required when NETGEAR_NSDP_UPLINK_CHASSIS_MAC is set.", empty_ok=True),
    Setting("NETGEAR_NSDP_PROTECT", None, "netgear_nsdp", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole.",
            empty_ok=True),
    Setting("NETGEAR_NSDP_APPLY", "0", "netgear_nsdp", flag, "`1` applies the translated config; `0` only logs what differs."),
    # Netgear GS308Ev4 backend
    Setting("NETGEAR_WEB_HOST", None, "netgear_web", host, "The switch's management address.", required=True),
    Setting("NETGEAR_WEB_PORT", "80", "netgear_web", integer(1, 65535), "The port of its web page (HTTP only)."),
    Setting("NETGEAR_WEB_PW", None, "netgear_web", None,
            "Its password. A hash of it is sent, over plain HTTP; keep it in an env file.", secret=True, required=True),
    Setting("NETGEAR_WEB_UPLINK", None, "netgear_web", integer(1, 48),
            "Port number of the uplink. The switch shows nothing the agent could tell it from.", required=True),
    Setting("NETGEAR_WEB_SHOW_VLANS", "0", "netgear_web", flag,
            "`1` tells the controller that the switch has VLANs, so its record can hold the VLANs of each port. A VLAN "
            "changed there is only logged."),
    Setting("NETGEAR_WEB_PROTECT", None, "netgear_web", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole.",
            empty_ok=True),
    Setting("NETGEAR_WEB_APPLY", "0", "netgear_web", flag,
            "`1` applies VLANs, port names and ports switched on or off; `0` only shows the switch."),
    # Horaco backend
    Setting("HORACO_HOST", None, "horaco", host, "The switch's management address.", required=True),
    Setting("HORACO_PORT", "80", "horaco", integer(1, 65535), "The port of its web page (HTTP only)."),
    Setting("HORACO_USER", None, "horaco", None, "Its login, usually `admin`.", required=True),
    Setting("HORACO_PW", None, "horaco", None,
            "Its password. It travels in clear text; keep it in an env file.", secret=True, required=True),
    Setting("HORACO_UPLINK", None, "horaco", integer(0, 48),
            "Port number of the uplink: its untagged VLAN and link are never changed. Unset or `0`, the port the "
            "agent takes it to be is shown as the uplink and nothing is ever written.", empty_ok=True),
    Setting("HORACO_PROTECT", None, "horaco", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole "
            "(`docs/horaco.md`, \"Where the agent may run\").", empty_ok=True),
    Setting("HORACO_APPLY", "0", "horaco", flag,
            "`1` applies the translated config, on the switches it was tested on (`docs/horaco.md`); `0` only logs what it "
            "would send."),
    Setting("HORACO_READ_ONLY", "0", "horaco", flag,
            "`1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged."),
    Setting("HORACO_SHOW_VLANS", "0", "horaco", flag,
            "`1` with `HORACO_READ_ONLY=1` tells the controller that the switch has VLANs, so its record can hold the VLANs of each port. "
            "A VLAN changed there is only logged."),
    Setting("HORACO_STP", "0", "horaco", flag,
            "`1` lets the controller set spanning tree: on or off, the bridge priority and edge ports. The switch passes nothing on for "
            "half a minute when it starts (`docs/horaco.md`, \"Spanning tree\")."),
    Setting("HORACO_ALLOW_REBOOT", "0", "horaco", flag, "`1` lets the controller's Restart restart the switch."),
    # RTLPlayground backend
    Setting("RTLP_HOST", None, "rtlplayground", host, "The switch's management address.", required=True),
    Setting("RTLP_PORT", "80", "rtlplayground", integer(1, 65535), "The port of its web page (HTTP)."),
    Setting("RTLP_PW", None, "rtlplayground", None,
            "Its web UI password. It travels in clear text; keep it in an env file.", secret=True, required=True),
    Setting("RTLP_UPLINK", None, "rtlplayground", integer(0, 48),
            "Port number of the uplink: its untagged VLAN and link are never changed.", empty_ok=True),
    Setting("RTLP_PROTECT", None, "rtlplayground", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole.",
            empty_ok=True),
    Setting("RTLP_POE", "1", "rtlplayground", flag,
            "`1` reads and controls PoE via `/poe.json` and `poe port`; `0` ignores PoE."),
    Setting("RTLP_APPLY", "0", "rtlplayground", flag,
            "`1` applies the translated config via `POST /cmd`; `0` only logs what it would send."),
    Setting("RTLP_READ_ONLY", "0", "rtlplayground", flag,
            "`1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged."),
    Setting("RTLP_LLDP", None, "rtlplayground", rtlp_lldp,
            "Optional LLDP neighbours the firmware's API does not list, for the topology map: comma-separated "
            "`port=chassis_mac[/remote_port]` (e.g. `7=74:83:c2:12:34:56/46`). Reported in `lldp_table` while that "
            "port has a link.", empty_ok=True),
    # Juniper backend
    Setting("JUNOS_HOST", None, "junos", host, "The switch's management address.", required=True),
    Setting("JUNOS_PORT", "22", "junos", integer(1, 65535), "The SSH port that answers NETCONF (22, or 830)."),
    Setting("JUNOS_USER", None, "junos", None, "Its login (`docs/junos.md` has the class it needs).", required=True),
    Setting("JUNOS_PW", None, "junos", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("JUNOS_PORTS", None, "junos", port_list,
            "Port map, UniFi port 1 first, e.g. `ge-0/0/0-23,xe-0/1/0-1`. Left out: the ports the switch says it has "
            "(`docs/setup.md`, \"What dragoman finds itself\").", required=True, found="found on the switch"),
    Setting("JUNOS_APPLY", "0", "junos", flag, "`1` applies the translated config; `0` only logs what differs."),
    Setting("JUNOS_READ_ONLY", "0", "junos", flag,
            "`1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged."),
    Setting("JUNOS_POE", "0", "junos", flag,
            "`1` shows PoE. UniFi then also offers PoE Off and Power Cycle, which do nothing (`docs/junos.md`, \"PoE\")."),
    Setting("JUNOS_UPLINK", None, "junos", integer(0),
            "UniFi port number of the uplink (unset or `0`: the port the agent takes it to be).", empty_ok=True),
    Setting("JUNOS_ROLLBACK", "2", "junos", integer(1, 60),
            "Minutes after which Junos undoes a commit the agent has not confirmed (`docs/junos.md`, \"Applying\")."),
    Setting("JUNOS_ALLOW_REBOOT", "0", "junos", flag, "`1` lets the controller's Restart restart the switch."),
    Setting("JUNOS_REPIN", "0", "junos", flag,
            "`1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it "
            "afterwards."),
    # Brocade and Ruckus ICX backend 
    Setting("FASTIRON_HOST", None, "fastiron", host, "The switch's management address.", required=True),
    Setting("FASTIRON_PORT", "22", "fastiron", integer(1, 65535), "Its SSH port."),
    Setting("FASTIRON_USER", None, "fastiron", None, "Its login (`docs/fastiron.md`).", required=True),
    Setting("FASTIRON_PW", None, "fastiron", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("FASTIRON_ENABLE_PW", None, "fastiron", None,
            "The `enable` password, for a login that starts at the user level (`>`). Keep it in an env file.", secret=True,
            empty_ok=True),
    Setting("FASTIRON_PORTS", "auto", "fastiron", icx_list,
            "`auto` (every port but the stacking ones, in the switch's order) or ports, UniFi port 1 first, e.g. "
            "`1/1/1-48,1/2/1-4`. The agent logs the map it uses."),
    Setting("FASTIRON_UPLINK", None, "fastiron", integer(0),
            "UniFi port number of the uplink, required with `FASTIRON_APPLY=1`: its untagged VLAN and link are never changed. "
            "Unset or `0`, the port the agent takes it to be is shown as the uplink.", empty_ok=True),
    Setting("FASTIRON_PROTECT", None, "fastiron", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole "
            "(`docs/fastiron.md`, \"Where the agent may run\").", empty_ok=True),
    Setting("FASTIRON_APPLY", "0", "fastiron", flag,
            "`1` applies the translated config, on FastIron 08.0.95; `0` only logs what it would send."),
    Setting("FASTIRON_SAVE", "1", "fastiron", flag,
            "`0` never saves a change on the switch: turning it off and on undoes everything the agent did."),
    Setting("FASTIRON_READ_ONLY", "0", "fastiron", flag,
            "`1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged."),
    Setting("FASTIRON_POE", "0", "fastiron", flag,
            "`1` shows PoE (`show inline power`). UniFi then also offers PoE Off and Power Cycle, which do nothing "
            "without `FASTIRON_APPLY=1` (`docs/fastiron.md`, \"PoE\")."),
    Setting("FASTIRON_REPIN", "0", "fastiron", flag,
            "`1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it "
            "afterwards."),
    # Dell N-Series backend
    Setting("DELLOS6_HOST", None, "dellos6", host, "The switch's management address.", required=True),
    Setting("DELLOS6_PORT", "22", "dellos6", integer(1, 65535), "Its SSH port."),
    Setting("DELLOS6_USER", None, "dellos6", None, "Its login (`docs/dellos6.md`).", required=True),
    Setting("DELLOS6_PW", None, "dellos6", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("DELLOS6_ENABLE_PW", None, "dellos6", None,
            "The `enable` password, if the switch asks for one. Keep it in an env file.", secret=True, empty_ok=True),
    Setting("DELLOS6_PORTS", "auto", "dellos6", dellos6_list,
            "`auto` (every port, in the switch's order) or ports, UniFi port 1 first, e.g. `Gi1/0/1-48,Te1/0/1-2`."),
    Setting("DELLOS6_UPLINK", None, "dellos6", integer(0),
            "UniFi port number of the uplink, required with `DELLOS6_APPLY=1`: its link, its untagged VLAN and the VLANs it "
            "carries are never taken away.", empty_ok=True),
    Setting("DELLOS6_PROTECT", None, "dellos6", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole.",
            empty_ok=True),
    Setting("DELLOS6_APPLY", "0", "dellos6", flag, "`1` applies the translated config; `0` only logs what it would send."),
    Setting("DELLOS6_SAVE", "1", "dellos6", flag,
            "`0` never saves a change on the switch: turning it off and on undoes everything the agent did."),
    Setting("DELLOS6_READ_ONLY", "0", "dellos6", flag,
            "`1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged."),
    Setting("DELLOS6_POE", "0", "dellos6", flag,
            "`1` shows PoE and lets the controller switch it on and off (`docs/dellos6.md`, \"PoE\")."),
    Setting("DELLOS6_STP", "0", "dellos6", flag,
            "`1` lets the controller set spanning tree, edge ports and BPDU guard (`docs/dellos6.md`, \"Spanning tree\")."),
    Setting("DELLOS6_ALLOW_REBOOT", "0", "dellos6", flag,
            "`1` lets the controller's Restart restart the switch. It comes back with the settings it saved last."),
    Setting("DELLOS6_REPIN", "0", "dellos6", flag,
            "`1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards."),
    # Linux bridge backend
    Setting("LINUXBRIDGE_HOST", None, "linuxbridge", host, "The bridge host's address or name.", required=True),
    Setting("LINUXBRIDGE_PORT", "22", "linuxbridge", integer(1, 65535), "Its SSH port."),
    Setting("LINUXBRIDGE_USER", None, "linuxbridge", None, "The account with a forced snapshot command.", required=True),
    Setting("LINUXBRIDGE_KEY_FILE", "/run/secrets/linuxbridge", "linuxbridge", None,
            "Dedicated SSH private key. Mount it read-only, mode `0400` or `0600` (`docs/linuxbridge.md`)."),
    Setting("LINUXBRIDGE_REPIN", "0", "linuxbridge", flag,
            "`1` replaces the pinned SSH host key once on the next connection. Unset it afterwards."),
    Setting("LINUXBRIDGE_CHASSIS", None, "linuxbridge", mac,
            "The bridge's own LLDP chassis MAC, checked at every read. Must differ from `DEVICE_MAC`.", required=True),
    Setting("LINUXBRIDGE_PORTS", None, "linuxbridge", linuxbridge_ports,
            "All physical bridge members in UniFi port order, e.g. `eth0,eth1`.", required=True),
    Setting("LINUXBRIDGE_UPLINK", None, "linuxbridge", integer(1),
            "Uplink port number, counting from 1 in `LINUXBRIDGE_PORTS`. Its clients are omitted.", required=True),
    Setting("LINUXBRIDGE_NATIVE_VLAN", None, "linuxbridge", integer(1, 4094),
            "VLAN to report for every address learned on the base bridge, also from a tagged VLAN that has no VLAN interface "
            "there (`docs/linuxbridge.md`). Omit to show only addresses learned on VLAN interfaces."),

    # Cisco eight-port SG200 backend
    Setting("SG200_HOST", None, "sg200", ipv4, "The switch's management IPv4 address. HTTP on a trusted network only.", required=True),
    Setting("SG200_PORT", "80", "sg200", integer(1, 65535), "Its HTTP port."),
    Setting("SG200_USER", None, "sg200", None, "The login used with `tools/sg200-login.py`.", required=True),
    Setting("SG200_LOGIN_FILE", "/run/secrets/sg200.json", "sg200", None,
            "The private file from `tools/sg200-login.py`. Mount it read-only (`docs/sg200.md`)."),
    Setting("SG200_CHASSIS", None, "sg200", mac,
            "The MAC on System Summary. Checked at every read, distinct from `DEVICE_MAC`.", required=True),
    Setting("SG200_READ_EVERY", "60", "sg200", integer(30, 300), "Seconds between reads (30-300)."),
    Setting("SG200_POE", "0", "sg200", flag, "`1` shows PoE on the SG200-08P. The agent cannot change it."),
    Setting("SG200_UPLINK", None, "sg200", integer(1, 8), "Local uplink port, 1-8. Addresses learned here are left out of the client list.", required=True),
    Setting("SG200_UPLINK_MAC", None, "sg200", mac, "Optional MAC of the neighbouring switch, for the topology map."),
    Setting("SG200_UPLINK_PORT", None, "sg200", integer(1), "Port on that neighbour. Set with `SG200_UPLINK_MAC`."),
    Setting("SG200_UPLINK_SOURCE", None, "sg200", mac, "The address to look for on the uplink if the neighbour sends from a different MAC."),
    Setting("SG200_UPLINK_VLAN", "1", "sg200", integer(1, 4094), "The VLAN on which to look for that address."),
    # Cisco 350 and 550 series backend
    Setting("SG350_HOST", None, "sg350", host, "The switch's management address.", required=True),
    Setting("SG350_PORT", "22", "sg350", integer(1, 65535), "Its SSH port."),
    Setting("SG350_USER", None, "sg350", None, "Its login (`docs/sg350.md`).", required=True),
    Setting("SG350_PW", None, "sg350", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("SG350_ENABLE_PW", None, "sg350", None,
            "The `enable` password, for a login that starts at the user level (`>`). Keep it in an env file.", secret=True,
            empty_ok=True),
    Setting("SG350_PORTS", "auto", "sg350", sg350_list,
            "`auto` (every port, in the switch's order) or ports, UniFi port 1 first, e.g. `gi1-24,te1-4` or `gi1/0/1-24`. The agent "
            "logs the map it uses."),
    Setting("SG350_UPLINK", None, "sg350", integer(0),
            "UniFi port number of the uplink, required with `SG350_APPLY=1`: its untagged VLAN and link are never changed. "
            "Unset or `0`, the port the agent takes it to be is shown as the uplink.", empty_ok=True),
    Setting("SG350_PROTECT", None, "sg350", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole "
            "(`docs/sg350.md`, \"Where the agent may run\").", empty_ok=True),
    Setting("SG350_APPLY", "0", "sg350", flag,
            "`1` applies the translated config, on firmware 2; `0` only logs what it would send."),
    Setting("SG350_SAVE", "1", "sg350", flag,
            "`0` never saves a change on the switch: turning it off and on undoes everything the agent did."),
    Setting("SG350_READ_ONLY", "0", "sg350", flag,
            "`1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged."),
    Setting("SG350_REPIN", "0", "sg350", flag,
            "`1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it "
            "afterwards."),
    # Ubiquiti EdgeSwitch backend
    Setting("EDGESWITCH_HOST", None, "edgeswitch", host, "The switch's management address.", required=True),
    Setting("EDGESWITCH_PORT", "22", "edgeswitch", integer(1, 65535), "Its SSH port."),
    Setting("EDGESWITCH_USER", None, "edgeswitch", None, "Its login (`docs/edgeswitch.md`).", required=True),
    Setting("EDGESWITCH_PW", None, "edgeswitch", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("EDGESWITCH_ENABLE_PW", None, "edgeswitch", None,
            "The `enable` password, if the switch asks for one. Keep it in an env file.", secret=True, empty_ok=True),
    Setting("EDGESWITCH_PORTS", "auto", "edgeswitch", edgeswitch_list,
            "`auto` (every port, in the switch's order) or ports, UniFi port 1 first, e.g. `0/1-16`. The agent logs the map "
            "it uses."),
    Setting("EDGESWITCH_UPLINK", None, "edgeswitch", integer(0),
            "UniFi port number of the uplink, required with `EDGESWITCH_APPLY=1`: its untagged VLAN and link are never changed. "
            "Unset or `0`, the port the agent takes it to be is shown as the uplink.", empty_ok=True),
    Setting("EDGESWITCH_PROTECT", None, "edgeswitch", port_numbers,
            "Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole "
            "(`docs/edgeswitch.md`, \"Where the agent may run\").", empty_ok=True),
    Setting("EDGESWITCH_APPLY", "0", "edgeswitch", flag,
            "`1` applies the translated config; `0` only logs what it would send."),
    Setting("EDGESWITCH_SAVE", "1", "edgeswitch", flag,
            "`0` never saves a change on the switch: turning it off and on undoes everything the agent did."),
    Setting("EDGESWITCH_POE", "0", "edgeswitch", flag,
            "`1` shows PoE and lets the controller switch it on and off (`docs/edgeswitch.md`, \"PoE\")."),
    Setting("EDGESWITCH_ALLOW_REBOOT", "0", "edgeswitch", flag,
            "`1` lets the controller's Restart restart the switch. It comes back with the settings it saved last."),
    Setting("EDGESWITCH_READ_ONLY", "0", "edgeswitch", flag,
            "`1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged."),
    Setting("EDGESWITCH_REPIN", "0", "edgeswitch", flag,
            "`1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it "
            "afterwards."),
    # EnGenius Private Cloud (EPC) read-only access point backend
    Setting("EPC_URL", None, "engenius", inform_url, "The EPC controller's base URL, e.g. `https://engenius.example.com`.", required=True),
    Setting("EPC_EMAIL", None, "engenius", None, "EPC login email.", required=True),
    Setting("EPC_PASSWORD", None, "engenius", None, "EPC login password.", secret=True, required=True),
    Setting("EPC_TIMEZONE", "UTC", "engenius", None, "Timezone header sent to `/api/v1/user/auth`."),
    Setting("EPC_TLS_PIN", "0", "engenius", flag, "`1` pins a self-signed TLS certificate on first use (`pin.py`) instead of validating against system CAs. Needs an `https://` `EPC_URL`."),
    Setting("EPC_REPIN", "0", "engenius", flag, "`1` replaces the pinned TLS certificate once per start (when `EPC_TLS_PIN=1`); unset it afterwards."),
    Setting("EPC_AP_MAC", None, "engenius", mac, "Target AP MAC address on EPC (recommended when EPC manages multiple APs).", empty_ok=True),
    Setting("EPC_AP_ID", None, "engenius", None, "Target AP ID on EPC (alternative to `EPC_AP_MAC`).", empty_ok=True),
    Setting("EPC_AP_NAME", None, "engenius", None, "Target AP name on EPC (alternative to `EPC_AP_MAC`).", empty_ok=True),
    Setting("EPC_ACTIVE_WINDOW", "300", "engenius", integer(30, 86400), "Seconds behind AP `last_seen` for a client to count as connected."),
    Setting("EPC_UPLINK_MAC", None, "engenius", mac, "Optional upstream switch MAC address reported in `lldp_table` for UniFi topology placement.", empty_ok=True),
    Setting("EPC_UPLINK_PORT", None, "engenius", integer(1), "Optional upstream switch port number paired with `EPC_UPLINK_MAC`.", empty_ok=True),
    # SNMP backend (read-only)
    Setting("SNMP_HOST", None, "snmp", host, "The switch's management address.", required=True),
    Setting("SNMP_PORT", "161", "snmp", integer(1, 65535), "Its SNMP port."),
    Setting("SNMP_COMMUNITY", None, "snmp", None,
            "Its read-only SNMPv2c community. It travels in clear text; keep it in an env file.", secret=True,
            required=True),
    Setting("SNMP_PORTS", "auto", "snmp", index_list,
            "`auto` (every Ethernet interface but a Catalyst's `Fa0` and VLAN interfaces, in the switch's order) or interface numbers (ifIndex), UniFi port 1 "
            "first, e.g. `1-24,49-52`. The agent logs the map it uses."),
    Setting("SNMP_UPLINK", None, "snmp", integer(0),
            "UniFi port number of the uplink (unset or `0`: the port the agent takes it to be).", empty_ok=True),
    Setting("SNMP_POE", "0", "snmp", flag,
            "`1` shows PoE. PoE Off and Power Cycle require `CATALYST_APPLY=1` on classic IOS, `ARUBA1930_APPLY=1` "
            "on an Aruba Instant On 1930 or `IOSXE_POE_APPLY=1` "
            "on supported IOS XE ports."),
    Setting("IOSXE_SFP_PORTS", "", "snmp", iosxe_sfp.names,
            "Catalyst 3850 four-cage ifNames in physical order, e.g. `Gi1/1/1,Gi1/1/2,Te1/1/3,Te1/1/4`. "
            "List all 24 or 48 copper ifIndexes then four optics in `SNMP_PORTS` (`docs/snmp.md`).", empty_ok=True),
    Setting("IOSXE_PROTECT", "", "snmp", portcfg.port_numbers,
            "Ports excluded from both IOS XE writers, e.g. `1,4-6`. The explicit uplink is always protected.",
            empty_ok=True),
    Setting("IOSXE_PORT_CONTROL", "0", "snmp", flag,
            "Preview explicitly allowed 3850 port profiles (`docs/iosxe-ports.md`). Requires `FIRST_PUSH=hold`."),
    Setting("IOSXE_PORT_APPLY", "0", "snmp", flag,
            "Enable one verified port change per push over SSH. Requires `IOSXE_PORT_CONTROL=1`."),
    Setting("IOSXE_PORT_MEMBER", None, "snmp", choice(*"12345678"),
            "Physical 3850 stack member for port profiles. Match the PoE and optical maps if set."),
    Setting("IOSXE_PORT_PROFILES", None, "snmp", None,
            "Approved profiles as name:native followed by explicit tagged VLANs, e.g. `desk:10,lab:10+20+30`."),
    Setting("IOSXE_PORT_RULES", None, "snmp", None,
            "Permitted profiles per UniFi port, e.g. `3:desk+lab,4:desk`. Never include a PoE-managed port."),
    Setting("IOSXE_PORT_ADMIN", "", "snmp", portcfg.port_numbers,
            "Subset of the above ports allowed to change administrative state, e.g. `3-4`.", empty_ok=True),
    Setting("IOSXE_PORT_USER", None, "snmp", ssh_login_field,
            "Dedicated scoped SSH login for port profiles. Required with `IOSXE_PORT_APPLY=1`."),
    Setting("IOSXE_PORT_PASSWORD", None, "snmp", ssh_login_field,
            "Dedicated SSH password, distinct from the SNMP community and any PoE login password.", secret=True),
    Setting("IOSXE_PORT_HOST_KEY", None, "snmp", ssh_fingerprint,
            "Independently verified OpenSSH SHA256 fingerprint. Required with `IOSXE_PORT_APPLY=1`."),
    # Changing a Netgear GS348T, on top of the SNMP backend
    Setting("GS348T_CONTROL", "0", "snmp", choice("0", "1"),
            "`1` lets the controller change a Netgear GS348T: VLANs, port on or off, port names (`docs/gs348t.md`)."),
    Setting("GS348T_APPLY", "0", "snmp", choice("0", "1"),
            "`0` only logs what would change; `1` changes the switch. Needs `GS348T_CONTROL=1`."),
    Setting("GS348T_WRITE_COMMUNITY", None, "snmp", None,
            "Its read-write SNMPv2c community. Required with `GS348T_APPLY=1`; keep it in an env file.", secret=True),
    Setting("GS348T_PROTECT", "", "snmp", portcfg.port_numbers,
            "Ports that must never change, e.g. `3,5-7`: a config that would change one is refused.", empty_ok=True),
    Setting("GS348T_MAX_PORTS", "8", "snmp", integer(1, 52),
            "Refuse a config that changes the untagged VLAN or the state of more ports than this at once."),
    Setting("GS348T_MGMT_VLAN", "", "snmp", mgmt_vlan,
            "How the agent reaches the switch over the uplink: `untagged`, or the number of the tagged VLAN. Unset: not known, "
            "so no tagged VLAN may leave the uplink. A wrong value can cut the switch off (`docs/gs348t.md`).", empty_ok=True),
    # Changing a Catalyst with classic IOS, on top of the SNMP backend
    Setting("CATALYST_CONTROL", "0", "snmp", choice("0", "1"),
            "`1` lets the controller change a Catalyst 2960, 3560 or 3750 with classic IOS: VLANs, port on or off, port names, PoE "
            "(`docs/catalyst-snmp.md`)."),
    Setting("CATALYST_APPLY", "0", "snmp", choice("0", "1"),
            "`0` only logs what would change; `1` changes the switch. Needs `CATALYST_CONTROL=1`."),
    Setting("CATALYST_WRITE_COMMUNITY", None, "snmp", None,
            "Its read-write SNMPv2c community. Required with `CATALYST_APPLY=1`; keep it in an env file.", secret=True),
    Setting("CATALYST_SAVE", "0", "snmp", choice("0", "1"),
            "`1` saves the switch's config after a change, everything it runs included. `0`: a restart of the switch brings back what "
            "was saved before."),
    Setting("CATALYST_PROTECT", "", "snmp", portcfg.port_numbers,
            "Ports that must never change, e.g. `3,5-7`: a config that would change one is refused.", empty_ok=True),
    Setting("CATALYST_MAX_PORTS", "8", "snmp", integer(1, 52),
            "Refuse a config that changes the untagged VLAN, the kind (access or trunk) or the state of more ports than this at once."),
    # IOS XE PoE only, with read-only SNMP and pinned SSH
    Setting("IOSXE_POE_CONTROL", "0", "snmp", flag,
            "`1` previews PoE changes on IOS XE. Requires `SNMP_POE=1`, `SNMP_PORTS` listing each ifIndex separately, `SNMP_UPLINK` and "
            "`FIRST_PUSH=hold` (`docs/iosxe-poe.md`)."),
    Setting("IOSXE_POE_APPLY", "0", "snmp", flag,
            "`1` allows PoE changes over SSH on the listed ports after a fresh baseline. Requires `IOSXE_POE_CONTROL=1`."),
    Setting("IOSXE_POE_ACTIONS", None, "snmp", choice("mode", "cycle", "both"),
            "Required with `IOSXE_POE_APPLY=1`. Allow `mode` (Auto and Off), `cycle` (restart power) or `both`."),
    Setting("IOSXE_POE_CYCLE_TARGET", None, "snmp", iosxe_poe_cycle_target,
            "Pin one powered device by `entity/group.port/unicast-MAC` when UniFi omits its PoE mode. "
            "Requires `IOSXE_POE_APPLY=1`, `IOSXE_POE_ACTIONS=cycle` and one allowed port. "
            "Use the measured PSE group and port from SNMP (`docs/iosxe-poe.md`)."),
    Setting("IOSXE_POE_CYCLE_TARGETS", None, "snmp", None,
            "Comma-separated `port=entity/group.port/unicast-MAC` entries, one unique device for every port in "
            "`IOSXE_POE_PORTS`. Requires `IOSXE_POE_APPLY=1`, `IOSXE_POE_ACTIONS=cycle` and `IOSXE_POE_CYCLE_TARGET` unset."),
    Setting("IOSXE_POE_EEM", "0", "snmp", flag,
            "`1` sends a fixed trigger over SSH to a switch-side EEM applet. Requires `IOSXE_POE_CYCLE_TARGET` or `IOSXE_POE_CYCLE_TARGETS`, "
            "a dedicated privilege level 1 login and a pinned SSH host key (`docs/iosxe-poe.md`)."),
    Setting("IOSXE_POE_PORTS", None, "snmp", iosxe_poe_ports,
            "Required with `IOSXE_POE_CONTROL=1`. List each permitted UniFi port, e.g. `2,5`. Exclude the uplink."),
    Setting("IOSXE_POE_MEMBER", None, "snmp", choice("1", "2", "3", "4", "5", "6", "7", "8"),
            "Physical stack member (1-8) for `Gi<member>/0/<UniFi port>`. Required with `IOSXE_POE_CONTROL=1`."),
    Setting("IOSXE_POE_USER", None, "snmp", ssh_login_field,
            "Dedicated SSH login on `SNMP_HOST`. Required with `IOSXE_POE_APPLY=1`."),
    Setting("IOSXE_POE_PASSWORD", None, "snmp", ssh_login_field,
            "SSH password for `IOSXE_POE_APPLY=1`. Keep it in an env file. It must differ from `SNMP_COMMUNITY` "
            "(`SWITCH_PASSWORD`), which travels in clear text.", secret=True),
    Setting("IOSXE_POE_HOST_KEY", None, "snmp", ssh_fingerprint,
            "The switch's SSH host key fingerprint in OpenSSH `SHA256:...` form, verified independently. "
            "Required with `IOSXE_POE_APPLY=1`."),
    # Changing an HPE Aruba Instant On 1930, on top of the SNMP backend
    Setting("ARUBA1930_CONTROL", "0", "snmp", choice("0", "1"),
            "`1` lets the controller change an HPE Aruba Instant On 1930: VLANs, port on or off, port names, PoE (`docs/aruba1930.md`)."),
    Setting("ARUBA1930_APPLY", "0", "snmp", choice("0", "1"),
            "`0` only logs what would change; `1` changes the switch. Needs `ARUBA1930_CONTROL=1`."),
    Setting("ARUBA1930_WRITE_COMMUNITY", None, "snmp", None,
            "Its read-write SNMPv2c community. Required with `ARUBA1930_APPLY=1`; keep it in an env file.", secret=True),
    Setting("ARUBA1930_SAVE", "0", "snmp", choice("0", "1"),
            "`1` saves the switch's config after a change, everything it runs included. `0`: a restart of the switch brings back what "
            "was saved before."),
    Setting("ARUBA1930_PROTECT", "", "snmp", portcfg.port_numbers,
            "Ports that must never change, e.g. `1,3,5,52`: a config that would change one is refused.", empty_ok=True),
    Setting("ARUBA1930_MAX_PORTS", "8", "snmp", integer(1, 52),
            "Refuse a config that changes the untagged VLAN, the state or the PoE of more ports than this at once."),
    Setting("ARUBA1930_MGMT_VLAN", "", "snmp", mgmt_vlan,
            "How the agent reaches the switch over the uplink: `untagged`, or the number of the tagged VLAN. Unset: not known, "
            "so no tagged VLAN may leave the uplink. A wrong value can cut the switch off.", empty_ok=True),
    # Cisco Mobility Express backend (one access point, read-only)
    Setting("MOBILITYEXPRESS_HOST", None, "mobilityexpress", host,
            "The Mobility Express's own address (its web page's), not the access point's.", required=True),
    Setting("MOBILITYEXPRESS_PORT", "22", "mobilityexpress", integer(1, 65535), "Its SSH port."),
    Setting("MOBILITYEXPRESS_USER", None, "mobilityexpress", None,
            "Its login (`docs/mobilityexpress.md`).", required=True),
    Setting("MOBILITYEXPRESS_PW", None, "mobilityexpress", None, "Its password. Keep it in an env file.", secret=True,
            required=True),
    Setting("MOBILITYEXPRESS_AP", None, "mobilityexpress", ap_name,
            "The access point this agent shows, by its name in `show ap summary`. Each one needs an agent of its own.",
            required=True),
    Setting("MOBILITYEXPRESS_APPLY", "0", "mobilityexpress", flag,
            "`1` sets the channel, width and power of the access point's radios as the controller has them, and blinks its LED; `0` "
            "only logs what it would send."),
    Setting("MOBILITYEXPRESS_REPIN", "0", "mobilityexpress", flag,
            "`1` replaces the pinned SSH host key with what the Mobility Express presents next, once per start; unset it "
            "afterwards."),
    # EdgeOS backend (read-only): an EdgeRouter presented to the controller as a UniFi gateway
    Setting("EDGEOS_HOST", None, "edgeos", host, "The router's management address.", required=True),
    Setting("EDGEOS_PORT", "22", "edgeos", integer(1, 65535), "Its SSH port."),
    Setting("EDGEOS_USER", None, "edgeos", None,
            "Its login. The router's own users are read from its configuration (`docs/edgeos.md`).",
            required=True),
    Setting("EDGEOS_KEY", None, "edgeos", None,
            "The path of its SSH private key. Key authentication only: this backend never sends a password.",
            required=True),
    Setting("EDGEOS_HOSTNAME", "edge-router", "edgeos", None,
            "The hostname the controller is told. The EdgeOS hostname is not in the captures, so it is set "
            "here rather than read."),
    Setting("EDGEOS_FIRMWARE", "4.0.0", "edgeos", None,
            "The firmware version the controller is told, when the router's own version does not suit it."),
    Setting("EDGEOS_REPIN", "0", "edgeos", flag,
            "`1` replaces the pinned SSH host key with what the router presents next, once per start; unset it "
            "afterwards."),

    # Cisco 300 series backend (SSH command line, read-only)
    Setting("SG300_HOST", None, "sg300", host, "The switch's management address.", required=True),
    Setting("SG300_PORT", "22", "sg300", integer(1, 65535), "Its SSH port."),
    Setting("SG300_USER", None, "sg300", None, "Its login (`docs/sg300.md`).", required=True),
    Setting("SG300_PW", None, "sg300", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("SG300_ENABLE_PW", None, "sg300", None,
            "The password of the privileged session the switch asks for inside the SSH session, when the login it "
            "takes is not already privileged. Keep it in an env file.", secret=True, empty_ok=True),
    Setting("SG300_PORTS", "auto", "sg300", sg300_ports,
            "`auto` (every port the switch reports, in its order) or its own port numbers, UniFi port 1 first, e.g. "
            "`1-8,9-10`. The agent logs the map it uses."),
    Setting("SG300_UPLINK", None, "sg300", integer(0),
            "UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs).", empty_ok=True),
    Setting("SG300_POE_BUDGET", "0", "sg300", integer(0, 1000),
            "The switch's PoE budget in watts, for a switch that does not report it. 62 on an SG300-10PP."),
    Setting("SG300_REPIN", "0", "sg300", flag,
            "`1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it "
            "afterwards."),
    Setting("SG300_TIMEOUT", "60", "sg300", integer(1, 3600),
            "Seconds the agent waits for the switch to answer before it gives up on the session."),

    # Catalyst on classic IOS 12.2 backend (SSH command line)
    Setting("CISCO12_HOST", None, "cisco12", host, "The Catalyst's management address.", required=True),
    Setting("CISCO12_PORT", "22", "cisco12", integer(1, 65535), "Its SSH port."),
    Setting("CISCO12_USER", None, "cisco12", None, "Its login (privilege 15).", required=True),
    Setting("CISCO12_PW", None, "cisco12", None, "Its password. Keep it in an env file.", secret=True, required=True),
    Setting("CISCO12_PORTS", "auto", "cisco12", cisco_port_list,
            "`auto` (every port in `show interfaces status`) or ports, UniFi port 1 first, e.g. `Gi1/0/1-24`. "
            "The agent logs the map it uses."),
    Setting("CISCO12_UPLINK", None, "cisco12", integer(0),
            "UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs).", empty_ok=True),
    Setting("CISCO12_REPIN", "0", "cisco12", flag,
            "`1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it "
            "afterwards."),
]

BY_NAME = {s.name: s for s in SPEC}
SCOPES = {"all": "all", "general": "most", "real": "all but sim", "sim": "sim", "cisco": "cisco", "routeros": "routeros",
          "swos": "swos", "swos_full": "swos_full", "swos_any": "swos, swos_full", "tplink": "tplink", "zyxel": "zyxel", "netgear_web": "netgear_web", "horaco": "horaco", "rtlplayground": "rtlplayground", "junos": "junos", "fastiron": "fastiron", "edgeswitch": "edgeswitch", "dellos6": "dellos6", "sg350": "sg350",
          "sg200": "sg200", "sg300": "sg300", "netgear_nsdp": "netgear_nsdp", "snmp": "snmp", "cisco12": "cisco12", "edgeos": "edgeos", "engenius": "engenius",
          "mobilityexpress": "mobilityexpress", "linuxbridge": "linuxbridge", "homeplug": "homeplug", "image": "health check"}


# --- checking ----------------------------------------------------------------------------------------------------

def _shown(setting, value):
    return "(hidden)" if setting.secret else repr(value)


# What the backends on polled.PolledBackend can withhold: their `optional` (tests/test_settings.py compares), here because
# importing one reads its settings before they are checked.
OPTIONAL = {
    "routeros": frozenset({"igmp-snooping"}),
    "fastiron": frozenset({"igmp-snooping"}),
    "edgeswitch": frozenset({"igmp-snooping"}),
    "horaco": frozenset({"lacp", "isolation", "storm-control", "egress-rate-limit", "igmp-snooping"}),
    "dellos6": frozenset({"acl-mac", "igmp-snooping", "igmp-snooping-advanced", "l3-routing", "lacp", "isolation", "storm-control", "storm-control-percent", "port-speed", "egress-rate-limit", "mirror",
                          "loop-protection", "port-security", "dhcp-snooping", "acl-ip",
                          "lldp-med", "jumbo", "dot1x", "qos-profile"}),
}


def _check_iosxe_poe(env, errors):
    # envfile.general has already mapped SWITCH_PASSWORD to SNMP_COMMUNITY. SNMPv2c sends it in clear text.
    if env.get("IOSXE_POE_PASSWORD") and env["IOSXE_POE_PASSWORD"] == env.get("SNMP_COMMUNITY"):
        errors.append("IOSXE_POE_PASSWORD: choose a separate SSH password from SNMP_COMMUNITY (SWITCH_PASSWORD)")
    single, many = "IOSXE_POE_CYCLE_TARGET", "IOSXE_POE_CYCLE_TARGETS"
    if env.get(single) and env.get(many):
        errors.append(f"set only one of {single} and {many}")
    if env.get(single) or env.get(many):
        setting = many if env.get(many) else single
        for name, required in (("IOSXE_POE_CONTROL", "1"), ("IOSXE_POE_APPLY", "1"), ("IOSXE_POE_ACTIONS", "cycle")):
            if env.get(name) != required:
                errors.append(f"{setting} requires {name}={required}")
        # PSE indexes can differ from the stack member and front-panel port. The backend checks the live mapping.
        allowed = portcfg.port_numbers(env.get("IOSXE_POE_PORTS") or "")
        if env.get(many):
            from iosxe_poe import CycleTarget
            try:
                CycleTarget.parse_many(env[many], allowed)
            except ValueError as exc:
                errors.append(str(exc))
        elif len(allowed) != 1:
            errors.append("IOSXE_POE_CYCLE_TARGET requires exactly one port in IOSXE_POE_PORTS")
    elif env.get("IOSXE_POE_EEM") == "1":
        errors.append(f"IOSXE_POE_EEM=1 requires {single} or {many}")
    if env.get("IOSXE_POE_CONTROL") != "1":
        if env.get("IOSXE_POE_APPLY") == "1":
            errors.append("IOSXE_POE_APPLY=1: not possible without IOSXE_POE_CONTROL=1")
        return
    for name in ("GS348T_CONTROL", "CATALYST_CONTROL", "CATALYST_SAVE", "ARUBA1930_CONTROL", "ARUBA1930_SAVE", "CISCO_REPIN"):
        if env.get(name) == "1":
            errors.append(f"{name}=1: not possible with IOSXE_POE_CONTROL=1")
    for name in ("GS348T_WRITE_COMMUNITY", "CATALYST_WRITE_COMMUNITY", "ARUBA1930_WRITE_COMMUNITY"):
        if env.get(name):
            errors.append(f"{name}: remove all SNMP write credentials with IOSXE_POE_CONTROL=1")
    if env.get("FIRST_PUSH", "hold") != "hold":
        errors.append("FIRST_PUSH: IOSXE_POE_CONTROL=1 requires hold")
    if env.get("SNMP_POE") != "1":
        errors.append("SNMP_POE=1: required with IOSXE_POE_CONTROL=1")
    for name in ("IOSXE_POE_MEMBER", "IOSXE_POE_PORTS"):
        if not env.get(name):
            errors.append(f"{name}: required with IOSXE_POE_CONTROL=1")
    if env.get("IOSXE_POE_APPLY") == "1":
        for name in ("IOSXE_POE_ACTIONS", "IOSXE_POE_USER", "IOSXE_POE_PASSWORD", "IOSXE_POE_HOST_KEY"):
            if not env.get(name):
                errors.append(f"{name}: required with IOSXE_POE_APPLY=1")

    # The allowlist and uplink are UniFi port numbers. SNMP_PORTS lists ifIndexes in that order.
    spec = env.get("SNMP_PORTS", "auto")
    if not re.fullmatch(r"[1-9][0-9]*(,[1-9][0-9]*)*", spec):
        errors.append("SNMP_PORTS: list each positive ifIndex separately with IOSXE_POE_CONTROL=1")
        return
    indexes = spec.split(",")
    if len(set(indexes)) != len(indexes) or any(int(i) > 2147483647 for i in indexes):
        errors.append("SNMP_PORTS: IOSXE_POE_CONTROL=1 needs distinct positive ifIndexes (1-2147483647)")
    uplink = int(env.get("SNMP_UPLINK") or 0)
    if not 1 <= uplink <= len(indexes):
        errors.append("SNMP_UPLINK: name the uplink in SNMP_PORTS with IOSXE_POE_CONTROL=1")
    ports = portcfg.port_numbers(env.get("IOSXE_POE_PORTS", ""))
    if uplink in ports or any(p > len(indexes) for p in ports):
        errors.append("IOSXE_POE_PORTS: select mapped ports only and exclude SNMP_UPLINK")


def validate(env):
    """(errors, warnings): lists of one-line messages for the environment `env` (a mapping)."""
    errors, warnings = [], []
    backend = env.get("DEVICE_BACKEND", "sim")

    for name in sorted(env):
        if name.startswith(PREFIXES) and name not in BY_NAME:
            close = [s.name for s in SPEC if _close(name, s.name)]
            errors.append(f"{name}: not a setting of this agent" + (f" (did you mean {close[0]}?)" if close else ""))

    for s in SPEC:
        value = env.get(s.name)
        runs = s.scope in ("all", "image", backend) or (s.scope == "real" and backend != "sim") \
            or (s.scope == "swos_any" and backend in ("swos", "swos_full"))
        if value is None:
            if s.name in ("TPLINK_USER", "TPLINK_PW") and env.get("TPLINK_LOGIN_FILE"):
                continue
            if s.required and runs:
                general = envfile.general_name(backend, s.name)
                errors.append(f"{s.name}: required with DEVICE_BACKEND={backend}" + (f" ({general} sets it too)" if general else ""))
            continue
        if not runs:
            warnings.append(f"{s.name}: ignored with DEVICE_BACKEND={backend}")
            continue
        if value == "":
            if s.name == "SWOS_PW" and backend == "swos_full":   # SwOS ships without one, and reading must not need a change
                warnings.append("SWOS_PW: empty; anybody who reaches the switch can change it, so set a password there")
            elif s.required:
                errors.append(f"{s.name}: required with DEVICE_BACKEND={backend}, and it is empty")
            elif not s.empty_ok:
                errors.append(f"{s.name}: set but empty; remove it to use the default"
                              + (f" ({s.default})" if s.default else ""))
            continue
        if value != value.strip():
            errors.append(f"{s.name}: {_shown(s, value)} has leading or trailing spaces")
            continue
        if s.check:
            try:
                s.check(value)
            except ValueError as exc:
                errors.append(f"{s.name}={_shown(s, value)}: {exc}")
    if errors:
        return errors, warnings

    # Checks that use the agent's own parsers, once every value above is well-formed (importing cisco reads some
    # of them at import time).
    if backend == "cisco":
        import cisco
        try:
            ports = cisco.expand_ports(env["CISCO_PORTS"])
        except ValueError as exc:
            errors.append(f"CISCO_PORTS={env['CISCO_PORTS']!r}: {exc}; expected e.g. Gi1/0/1-24,Te1/1/3-4")
            ports = None
        uplink = env.get("CISCO_UPLINK")
        if ports and uplink and int(uplink) > len(ports):
            errors.append(f"CISCO_UPLINK={uplink}: not a port in CISCO_PORTS (1-{len(ports)})")
        if env.get("CISCO_QOS_SOFTMAX"):
            try:
                cisco.qos_softmax(env["CISCO_QOS_SOFTMAX"])
            except ValueError as exc:
                errors.append(f"CISCO_QOS_SOFTMAX={env['CISCO_QOS_SOFTMAX']!r}: "
                              + (str(exc) if "IOS" in str(exc) else "must be 100-1200 or default"))
        off = {f for f in env.get("DEVICE_FEATURES_OFF", "").split(",") if f}
        if off - cisco.CiscoBackend.optional:
            errors.append(f"DEVICE_FEATURES_OFF: the Catalyst backend cannot withhold "
                          f"{', '.join(sorted(off - cisco.CiscoBackend.optional))}; it can withhold "
                          f"{', '.join(sorted(cisco.CiscoBackend.optional))}")
        if not (uplink and int(uplink)) and "dot1x" not in off:
            warnings.append("CISCO_UPLINK unset: 802.1X is not claimed (any port could be the uplink, which it must "
                            "never close)")
        import cisco_dot1x
        try:
            cisco_dot1x.settings(env.get("CISCO_RADIUS_VRF", ""), env.get("CISCO_RADIUS_SOURCE", ""))
        except ValueError as exc:
            errors.append(str(exc))
    if backend in ("routeros", "junos"):
        up, ports = ("ROUTEROS_UPLINK", "ROUTEROS_PORTS") if backend == "routeros" else ("JUNOS_UPLINK", "JUNOS_PORTS")
        count = len(portcfg.expand_ports(env[ports], bare=backend == "routeros"))
        if int(env.get(up) or 0) > count:
            errors.append(f"{up}={env[up]}: not a port in {ports} (1-{count})")
        if backend == "routeros" and any(p > count for p in portcfg.port_numbers(env.get("ROUTEROS_PROTECT", ""))):
            errors.append(f"ROUTEROS_PROTECT={env['ROUTEROS_PROTECT']}: names a port that is not in ROUTEROS_PORTS (1-{count})")
    if backend == "routeros" and env.get("ROUTEROS_READ_ONLY") == "1":
        for name in ("ROUTEROS_APPLY", "ROUTEROS_ALLOW_REBOOT"):
            if env.get(name) == "1":
                errors.append(f"{name}=1: not possible with ROUTEROS_READ_ONLY=1")
        if int(env.get("ROUTEROS_POE") or 0):
            errors.append(f"ROUTEROS_POE={env['ROUTEROS_POE']}: not possible with ROUTEROS_READ_ONLY=1")
    if backend == "junos" and env.get("JUNOS_READ_ONLY") == "1":
        for name in ("JUNOS_APPLY", "JUNOS_ALLOW_REBOOT"):
            if env.get(name) == "1":
                errors.append(f"{name}=1: not possible with JUNOS_READ_ONLY=1")
    if backend in ("swos", "swos_full") and env.get("SWOS_APPLY") == "1" and not int(env.get("SWOS_UPLINK") or 0):
        errors.append("SWOS_UPLINK: required with SWOS_APPLY=1 (nothing on SwOS undoes a change that cuts the agent off)")
    if backend == "tplink":
        if env.get("TPLINK_LOGIN_FILE") and (env.get("TPLINK_USER") or env.get("TPLINK_PW")):
            errors.append("TPLINK_LOGIN_FILE: choose a file or login variables")
        if env.get("TPLINK_DRIVER") == "sg1024de-v2":
            if int(env["TPLINK_UPLINK"]) > 24:
                errors.append("TPLINK_UPLINK: expected a port from 1 to 24")
            if env.get("TPLINK_PEER") and not (env.get("TPLINK_PEER_INDEX") and env.get("TPLINK_PEER_NAME")):
                errors.append("TPLINK_PEER requires TPLINK_PEER_INDEX and TPLINK_PEER_NAME")
            if env.get("TPLINK_TRAFFIC_ESTIMATE") == "1" and not env.get("TPLINK_PEER"):
                errors.append("TPLINK_TRAFFIC_ESTIMATE requires TPLINK_PEER")
    if backend == "tplink" and env.get("TPLINK_READ_ONLY") == "1" and env.get("TPLINK_APPLY") == "1":
        errors.append("TPLINK_APPLY=1: not possible with TPLINK_READ_ONLY=1")
    if backend == "zyxel" and env.get("ZYXEL_APPLY") == "1":
        if not int(env.get("ZYXEL_UPLINK") or 0):
            errors.append("ZYXEL_UPLINK: required with ZYXEL_APPLY=1 (nothing on the switch undoes a change that cuts the agent off)")
        if env.get("ZYXEL_READ_ONLY") == "1":
            errors.append("ZYXEL_APPLY=1: not possible with ZYXEL_READ_ONLY=1")
    if backend == "swos_full" and env.get("SWOS_APPLY") == "1":
        warnings.append("SWOS_APPLY=1: changing a switch on full SwOS is only tried on two switches (docs/swos_full.md)")
    if backend == "netgear_nsdp":
        chassis = bool(env.get("NETGEAR_NSDP_UPLINK_CHASSIS_MAC"))
        port_id = bool(env.get("NETGEAR_NSDP_UPLINK_PORT_ID"))
        if chassis != port_id:
            errors.append("NETGEAR_NSDP_UPLINK_CHASSIS_MAC and NETGEAR_NSDP_UPLINK_PORT_ID: set both together "
                          "(synthetic LLDP needs the upstream MAC and its port id)")
    if backend == "horaco" and env.get("HORACO_APPLY") == "1":
        if not int(env.get("HORACO_UPLINK") or 0):
            errors.append("HORACO_UPLINK: required with HORACO_APPLY=1 (nothing on the switch undoes a change that cuts the agent off)")
        if env.get("HORACO_READ_ONLY") == "1":
            errors.append("HORACO_APPLY=1: not possible with HORACO_READ_ONLY=1")
    if backend == "horaco" and env.get("HORACO_READ_ONLY") == "1":
        for name in ("HORACO_STP", "HORACO_ALLOW_REBOOT"):
            if env.get(name) == "1":
                errors.append(f"{name}=1: not possible with HORACO_READ_ONLY=1")
    if backend == "rtlplayground" and env.get("RTLP_APPLY") == "1":
        if not int(env.get("RTLP_UPLINK") or 0):
            errors.append("RTLP_UPLINK: required with RTLP_APPLY=1 (nothing on the switch undoes a change that cuts the agent off)")
        if env.get("RTLP_READ_ONLY") == "1":
            errors.append("RTLP_APPLY=1: not possible with RTLP_READ_ONLY=1")
    if backend == "engenius" and urllib.parse.urlsplit(env["EPC_URL"]).scheme == "http":
        if env.get("EPC_TLS_PIN") == "1":
            errors.append("EPC_TLS_PIN=1: not possible with an http:// EPC_URL, which has no certificate to pin")
        else:
            warnings.append("EPC_URL: http:// sends the EPC login in clear text; use https:// if the EPC controller has it")
    for name in ("EDGESWITCH", "FASTIRON", "SG350", "DELLOS6"):
        if backend == name.lower() and env.get(f"{name}_APPLY") == "1":
            if not int(env.get(f"{name}_UPLINK") or 0):
                errors.append(f"{name}_UPLINK: required with {name}_APPLY=1 (nothing on the switch undoes a change that cuts "
                              "the agent off)")
            if env.get(f"{name}_READ_ONLY") == "1":
                errors.append(f"{name}_APPLY=1: not possible with {name}_READ_ONLY=1")
    if backend == "linuxbridge":
        if env["LINUXBRIDGE_CHASSIS"].lower() in ("00:00:00:00:00:00", env["DEVICE_MAC"].lower()):
            errors.append("LINUXBRIDGE_CHASSIS: expected a nonzero MAC distinct from DEVICE_MAC")
        if int(env["LINUXBRIDGE_UPLINK"]) > len(env["LINUXBRIDGE_PORTS"].split(",")):
            errors.append("LINUXBRIDGE_UPLINK: not a port in LINUXBRIDGE_PORTS")
    if backend == "sg200":
        if env["SG200_CHASSIS"].lower() == env["DEVICE_MAC"].lower():
            errors.append("SG200_CHASSIS: give the agent a DEVICE_MAC different from the switch's own MAC")
        if bool(env.get("SG200_UPLINK_MAC")) != bool(env.get("SG200_UPLINK_PORT")):
            errors.append("SG200_UPLINK_MAC and SG200_UPLINK_PORT: set both or neither")
        for name in ("SG200_UPLINK_MAC", "SG200_UPLINK_SOURCE"):
            if env.get(name, "").lower() in (env["DEVICE_MAC"].lower(), env["SG200_CHASSIS"].lower()):
                errors.append(f"{name}: expected an address of the neighbouring switch")
        if not env.get("SG200_UPLINK_MAC") and (env.get("SG200_UPLINK_SOURCE") or env.get("SG200_UPLINK_VLAN")):
            errors.append("SG200_UPLINK_SOURCE and SG200_UPLINK_VLAN need SG200_UPLINK_MAC and SG200_UPLINK_PORT")
    if backend in ("routeros", "swos", "swos_full", "tplink", "zyxel", "netgear_web", "horaco", "rtlplayground", "junos", "fastiron", "edgeswitch", "dellos6", "sg200", "sg350", "snmp", "netgear_nsdp", "mobilityexpress", "linuxbridge", "edgeos"):
        can = OPTIONAL.get(backend, frozenset())
        off = sorted({f for f in env.get("DEVICE_FEATURES_OFF", "").split(",") if f} - can)
        if off:
            errors.append(f"DEVICE_FEATURES_OFF: this backend cannot withhold {', '.join(off)}; it can withhold "
                          f"{', '.join(sorted(can)) or 'nothing'}")
    if backend == "snmp":
        for name in ("GS348T", "CATALYST", "ARUBA1930"):
            if env.get(f"{name}_APPLY") == "1":
                if env.get(f"{name}_CONTROL") != "1":
                    errors.append(f"{name}_APPLY=1: not possible without {name}_CONTROL=1")
                if not env.get(f"{name}_WRITE_COMMUNITY"):
                    errors.append(f"{name}_WRITE_COMMUNITY: required with {name}_APPLY=1")
            if env.get(f"{name}_CONTROL") == "1" and not int(env.get("SNMP_UPLINK") or 0):
                errors.append(f"SNMP_UPLINK: required with {name}_CONTROL=1 (the port that is never cut off)")
        if sum(env.get(f"{name}_CONTROL") == "1" for name in ("GS348T", "CATALYST", "ARUBA1930")) > 1:
            errors.append("GS348T_CONTROL, CATALYST_CONTROL and ARUBA1930_CONTROL: set only one")
        _check_iosxe_poe(env, errors)
        if any(k.startswith("IOSXE_") for k in env):
            import iosxe_profiles
            try:
                sfp = iosxe_sfp.from_env(env)
                policy = iosxe_profiles.from_env(env)
                if policy and sfp and policy.member != sfp.member:
                    errors.append("IOSXE_PORT_MEMBER must match IOSXE_SFP_PORTS")
            except ValueError as exc:
                errors.append(f"IOSXE_PORT_CONTROL / IOSXE_SFP_PORTS: {exc}")
    if backend == "mobilityexpress":
        import identity
        model = env.get("DEVICE_MODEL", BY_NAME["DEVICE_MODEL"].default)
        if model in identity.MODELS:
            errors.append(f"DEVICE_MODEL={model}: a switch; an access point needs an access point's model, such as U7HD "
                          "(docs/mobilityexpress.md)")
    if backend != "sim":
        import controller_api
        if env.get("CONTROLLER_URL"):
            try:
                controller_api.Controller.from_env(env)
            except (ValueError, OSError) as exc:   # ssl errors are OSErrors (a CONTROLLER_CA that is no PEM)
                errors.append(f"CONTROLLER_*: {exc}")
        else:
            stray = sorted(n for n in env if n.startswith("CONTROLLER_") and n in BY_NAME and env[n])
            if stray:
                warnings.append(f"{', '.join(stray)}: ignored without CONTROLLER_URL")
    if backend == "sim" and int(env.get("DEVICE_COPPER_PORTS", "24")) + int(env.get("DEVICE_SFP_PORTS", "2")) < 1:
        errors.append("DEVICE_COPPER_PORTS + DEVICE_SFP_PORTS: the switch needs at least one port")
    return errors, warnings


def _close(a, b):
    """Names one typo apart (a letter missing, extra, changed or two swapped), for the "did you mean" hint."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]]
                                  and a[diff[1]] == b[diff[0]])
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def printable(text):
    """`text` for the log, on one line: a line break in what a switch or a client sent would start a line of its own."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def check_state_dir(path):
    """None when the agent can keep its state in `path`, or why not. A folder made here is the owner's alone: the names and
    times of the files in it say whether the switch is adopted and when its config came."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        probe = os.path.join(path, ".write-test")
        with open(probe, "w") as fh:
            fh.write("ok")
        os.remove(probe)
    except OSError as exc:
        return (f"STATE_DIR={path!r}: not writable by uid {os.getuid()} ({exc.strerror}); mount a volume there "
                f"that this user can write")
    return None


def load(env):
    """Complete `env` from the settings file and the general names (envfile.py). (errors, warnings, a line for the log)"""
    path = os.path.join(env.get("STATE_DIR") or BY_NAME["STATE_DIR"].default, envfile.NAME)
    values, errors, warnings = envfile.read(path)
    # A misspelt setting is passed on, for validate() to report with its hint.
    more, notes, count = envfile.merge(env, values, lambda n: n in BY_NAME or n.startswith(PREFIXES))
    errors = [f"{path}: {e}" for e in errors + more] or envfile.general(env, BY_NAME.__contains__)
    return (errors, [f"{path}: {w}" for w in warnings + notes], f"{count} setting(s) from {path}" if values else None)


def find(env, out):
    """Let discover.py fill in what it can find on the switch, once everything else is right. Returns errors."""
    stand_in = {"DEVICE_MAC": "74:83:c2:00:00:00", "ROUTEROS_PORTS": "ether1-128", "CISCO_PORTS": "Gi1/0/1-128", "JUNOS_PORTS": "ge-0/0/0-127"}
    stand_in = {k: v for k, v in stand_in.items() if k in discover.wanted(env)}
    given = {k: v for k, v in env.items() if v or k not in discover.wanted(env)}
    errors = validate({**stand_in, **given})[0]
    state_dir = env.get("STATE_DIR") or BY_NAME["STATE_DIR"].default
    if not errors:
        problem = check_state_dir(state_dir)
        errors = [problem] if problem else []
    if not errors:
        try:
            discover.complete(env, state_dir, lambda text: print(f"settings: {printable(text)}", file=out, flush=True))
        except discover.Stop as exc:
            errors = [str(exc)]
    return errors


def check_or_exit(env=None, out=sys.stderr):
    """Load and validate the settings; print every problem and exit EX_CONFIG when there is one."""
    env = os.environ if env is None else env
    errors, warnings, note = load(env)
    if note:
        print(f"settings: {note}", file=out)
    if not errors and discover.wanted(env):
        errors = find(env, out)
    if not errors:   # what is missing because the file or a general name is wrong would only distract
        errors, more = validate(env)
        warnings += more
    if not errors:
        problem = check_state_dir(env.get("STATE_DIR", BY_NAME["STATE_DIR"].default))
        if problem:
            errors.append(problem)
        if env.get("DEVICE_BACKEND") == "linuxbridge":
            import linuxbridge
            try:
                linuxbridge.private_key(env.get("LINUXBRIDGE_KEY_FILE", BY_NAME["LINUXBRIDGE_KEY_FILE"].default))
            except ValueError as exc:
                errors.append(str(exc))
        if env.get("DEVICE_BACKEND") == "sg200":
            import sg200_web
            try:
                sg200_web.load_login(env.get("SG200_LOGIN_FILE", BY_NAME["SG200_LOGIN_FILE"].default), env["SG200_HOST"],
                                     int(env.get("SG200_PORT", BY_NAME["SG200_PORT"].default)), env["SG200_USER"])
            except ValueError as exc:
                errors.append(str(exc))
    for w in warnings:
        print(f"settings: warning: {w}", file=out)
    if errors:
        for e in errors:
            print(f"settings: error: {printable(e)}", file=out)
        print(f"settings: {len(errors)} error(s); the agent did not start (docs/deploy.md, \"Settings\")", file=out)
        sys.exit(EX_CONFIG)


# --- the docs' table ---------------------------------------------------------------------------------------------

def markdown_table():
    """The settings table of docs/deploy.md (tools/env-table.py writes it there)."""
    rows = ["| Variable | Default | Backend | Meaning |", "|---|---|---|---|"]
    for s in SPEC:
        default = s.found or "required" if s.required else f"`{s.default}`" if s.default and " " not in s.default else \
            s.default or "unset"
        rows.append(f"| `{s.name}` | {default} | {SCOPES[s.scope]} | {s.doc} |")
    return "\n".join(rows) + "\n"

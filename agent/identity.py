"""The hardware identity a real switch of each UniFi model reports: bootloader, board revision, manufacturer and so on.

payload() reports fields(DEVICE_MODEL). Bootloader, kernel, CPU and required version were read from a real device or
from Ubiquiti's firmware, or are left out. Board revision and manufacturer are read (_UNITS) or, for the models in _GUESSED,
a guess: those of the closest relative that was read (docs/protocol.md, "Hardware identity").

board_rev and manufacturer_id belong to one unit, not to the model: two real USW Flex Minis report 12 and 13, and
makers 2, 61 and 86. Those below are one real unit's.

common() is what every real switch sends whatever its model. The on-switch agent has the same table as
switch/internal/identity/models.json and ports.json, written by tools/identity-json.py.
"""
import datetime
import hashlib
import ipaddress
import os
import re
import secrets
import uuid

# One firmware image serves a family of models: its bootloader (from the 7.6.11 image), kernel and CPU.
_FAMILIES = {
    "bcm5334x": ("usw-v1.1.6.122-gd2310f3e", "3.6.5", "armv7l"),
    "bcm5334x-2": ("usw-v1.1.5.121-gb3fb9624", "3.6.5", "armv7l"),
    "bcm5341x": ("usw-USXG_v1.0.2.20-g8c0da400", "3.6.5", "armv7l"),
    "bcm5616x": ("usw-USHR3_v1.0.14.66-g3d8dea0d", "3.6.5", "armv7l"),
    "bcm5617x": ("usw-USGH2_v1.0.9.57-ga106d4bc", "4.4.153", "armv7l"),
    "mscc7514": ("usw-v1.0.8.86-gb70b1311", "4.9.65", "mips"),
    "mvpj4b": ("usw-USAC3_v1.0.10.-1-g28de55b0-dirty", "4.4.52", "armv7l"),
    "rtl838x": ("usw-US_v1.0.38.92-gea489685", "3.18.24", "mips"),
    "rtl838x-um": ("usw-US_v1.0.40.94-g2af5a06a", "4.4.153", "mips"),
    "rtl930x": ("usw-US_v1.0.38.92-gea489685", "3.18.24", "mips"),
    "rtl93xx": ("usw-US_v1.1.3.19-g3998628d", "4.4.153", "mips"),
    "rtl93xx-3": ("usw-US2_v1.0.11.15-gdd3364e6", "4.4.153", "mips"),
    "rtl93xx-wrs": ("usw-WRS_v1.0.2.2-g6521083b", "4.4.153", "mips"),   # from the 7.3.109 image
}

# USWEDxx is the code Ubiquiti's firmware server uses for the model whose system ID is 0xedxx.
_MODELS = {
    "bcm5334x": "US8 US8P60 US8P150 US16P150 US24 US24P250 US24P500 US48 US48P500 US48P750 S28150 S216150 S224250 "
                "S224500 S248500 S248750",
    "bcm5334x-2": "US24PL2 US48PL2",
    "bcm5341x": "USXG",
    "bcm5616x": "US24PRO US24PRO2 US48PRO US48PRO2 US624P US6XG150",
    "bcm5617x": "US648P USAGGPRO USXG24",
    "mscc7514": "USC8 USC8P450",
    "mvpj4b": "US68P USFXG",
    "rtl838x": "USL8LP USL16LP USL16P USL24 USL24P USL48 USL48P",
    "rtl838x-um": "USL8LPB USL8MP USL16LPB USL16PB USL24B USL24PB USL48B USL48PB",
    "rtl930x": "USL8A",
    "rtl93xx": "USLP8P USPM16 USPM16P USPM24 USPM24P USPM48 USPM48P",
    "rtl93xx-3": "USWED72 USPH24P USWED73 USPH24 USWED76 USPXG8P USWED77 USPXG10P",
    "rtl93xx-wrs": "USWED74 WRS3F USWED75 WRS3",
}

# Read from one real unit each: (board_rev, manufacturer_id, required_version); None where the reading lacks it.
_UNITS = {
    "US8P60": (8, 4, "3.7.16"),
    "US16P150": (14, 71, "3.3.13"),
    "US24P250": (7, None, "3.3.1"),
    "US24PRO": (20, 61, "4.3.22"),
    "US24PRO2": (9, 4, "4.0.37"),
    "US68P": (18, 4, "5.46.0"),
    "USC8": (24, 61, "3.9.40"),
    "USFXG": (22, 2, "5.46.0"),
    "USL8A": (14, 86, "5.18.0"),
    "USLP8P": (11, 61, "6.6.18"),
    "USPM16P": (10, 52, "7.0.40"),
    "USXG": (4, 2, "3.7.19"),
}

# GUESSES, not readings: these models report the board revision and manufacturer of the read model on the left, the
# closest in hardware and age. Replace one by an entry in _UNITS when somebody reads the real thing.
_GUESSED = {
    "US8P60": "US8 US8P150 S28150",
    "US16P150": "US24 US24P250 US24P500 US48 US48P500 US48P750 US24PL2 US48PL2 S216150 S224250 S224500 S248500 S248750",
    "US24PRO": "US48PRO",
    "US24PRO2": "US48PRO2",
    "US68P": "US624P US648P US6XG150 USXG24 USAGGPRO",
    "USC8": "USC8P450",
    "USL8A": "USL8LP USL16LP USL16P USL24 USL24P USL48 USL48P USL8LPB USL8MP USL16LPB USL16PB USL24B USL24PB USL48B "
             "USL48PB",
    "USPM16P": "USPM16 USPM24 USPM24P USPM48 USPM48P USWED72 USPH24P USWED73 USPH24 USWED74 WRS3F USWED75 WRS3 "
               "USWED76 USPXG8P USWED77 USPXG10P USWPXG24P",
}

_RELATIVE_OF = {model: read for read, models in _GUESSED.items() for model in models.split()}
# The limits in switch_caps that a real switch without the feature sends as 0.
NO_LIMITS = ("etherlight_caps", "max_class_maps", "max_l3_intf", "max_qos_profiles", "max_reserved_routes",
             "max_static_routes")

# A real board's part number is 113-<board>-<board_rev>; only these boards' numbers were read.
_BOARDS = {"USL8A": 3138, "USXG": 2376}

_FAMILY_OF = {model: family for family, models in _MODELS.items() for model in models.split()}
MODELS = sorted(set(_FAMILY_OF) | set(_RELATIVE_OF))   # every model code fields() knows something of
# {ports: the models with that many, each with its system id}, read from UniFi Network 10.6.109 (docs/protocol.md, "Ports beyond
# the model's").
_PORTS = {
    4: "USWED74:60788 USWED75:60789",
    5: "USF5P:60688 USFXG:60736 USMINI:60720 USMINI2:60721 USWED35:60725",
    6: "US6XG150:60195",
    8: "US8:60185 US8P60:60184 USC8:60673 USC8P60:60674 USL8A:60717 USL8LP:60714 USL8LPB:60757 USM8P:60722 USM8P210:60724 "
        "USM8P60:60723",
    9: "USL8MP:60716",
    10: "S28150:60177 US68P:60737 US8P150:60176 USC8P150:60675 USC8P450:60676 USLP8P:60762 USWED05:60677 USWED36:60726 "
        "USWED37:60727 USWED76:60790 USWED97:60823 USWED98:60824 USWED99:60825",
    12: "USWED77:60791",
    15: "USWF008:61448",
    16: "USL16LP:60710 USL16LPB:60756 USWED06:60678 USXG:60192",
    18: "S216150:60194 US16P150:60193 USL16P:60704 USL16PB:60718 USPM16:60785 USPM16P:60784",
    23: "USWF002:61442",
    26: "S224250:60212 S224500:60213 US24:60208 US24P250:60209 US24P500:60210 US24PL2:60211 US24PRO:60214 US24PRO2:60215 "
        "US624P:60216 USL24:60708 USL24B:60753 USL24P:60705 USL24PB:60752 USLP24P:60758 USPM24:60764 USPM24P:60763 "
        "USWED08:60680 USWED44:60740 USWED45:60741 USWF067:61543 USWF068:61544 USXG24:60201",
    28: "USWED72:60786 USWED73:60787",
    29: "USWF001:61441",
    31: "USWF004:61444 USWF005:61445",
    32: "USAGGPRO:60199 USWF003:61443",
    33: "USWF07D:61565",
    52: "S248500:60260 S248750:60261 US48:60256 US48P500:60258 US48P750:60259 US48PL2:60262 US48PRO:60263 US48PRO2:60264 "
        "US648P:60200 USL48:60709 USL48B:60755 USL48P:60706 USL48PB:60754 USLP48P:60760 USPM48:60766 USPM48P:60765 "
        "USWED42:60738 USWED43:60739 USWF069:61545 USWF070:61552",
    54: "UDC48X6:61536 USWF066:61542",
    55: "USWF006:61446 USWF007:61447",
    56: "USWF064:61540",
}
_COUNT = {key: count for count, models in _PORTS.items() for entry in models.split() for key in entry.split(":")}   # by code and by id
ACCESS_POINTS = ("U7HD", "U7PG2")   # adopted as one (docs/mobilityexpress.md); fields() has nothing of their hardware


def fields(model):
    """The identity fields of the inform for a model code. A model whose firmware was not read reports its bootloader as
    "unknown", as some real UniFi switches do."""
    out = {"bootrom_version": "unknown"}
    if model in _FAMILY_OF:
        bootrom, kernel, machine = _FAMILIES[_FAMILY_OF[model]]
        out = {"bootrom_version": bootrom, "kernel_version": kernel, "architecture": machine}
    board, maker, required = _UNITS.get(model, (None, None, None))
    guess_board, guess_maker, _ = _UNITS.get(_RELATIVE_OF.get(model), (None, None, None))
    for key, value in (("board_rev", guess_board if board is None else board),
                       ("manufacturer_id", guess_maker if maker is None else maker)):
        if value is not None:
            out[key] = value
    if required is not None:
        out["required_version"] = required
    if model in _BOARDS:
        out["bomrev"] = f"113-{_BOARDS[model]:05d}-{board:02d}"
        out["bomrev_id"] = f"{_BOARDS[model] << 8 | board:08x}"
    # How long the controller waits for a restart and an update: the MIPS and the ARM switch that were read.
    slow = out.get("architecture") == "armv7l"
    out["reboot_duration"], out["upgrade_duration"] = (90, 230) if slow else (80, 190)
    return out


def port_count(model, sysid=None):
    """How many ports the controller takes settings for, or None for a model not in _PORTS. It knows a switch by its system id
    first, and by its model code when it has none or an unknown one."""
    return _COUNT.get(str(sysid)) or _COUNT.get(model)


def of_the_model(system_cfg, model, sysid=None):
    """`system_cfg` without the lines about ports the model does not have. The controller sends lines for every port the switch
    reports, but lets nobody set more ports than the model has: what it says of the others is its defaults, every network
    tagged, and not what anybody chose. A port without lines stays as it is on the switch (portcfg.left_alone())."""
    count = port_count(model, sysid)
    if not count:
        return system_cfg
    return "\n".join(line for line in system_cfg.split("\n")
                     if not (m := re.match(r"\s*switch\.(?:vlan\.[0-9]+\.)?port\.([0-9]+)\.", line)) or len(m[1]) < 6 and int(m[1]) <= count)


BOOT_ID = str(uuid.uuid4())              # new with every start, as a real switch's is with every boot
GUEST_TOKEN = secrets.token_hex(16).upper()


def uptime_text(seconds):
    """33d16h24m55s, without the leading units that are 0."""
    out, rest = "", int(seconds)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        n, rest = divmod(rest, size)
        if n or out:
            out += f"{n}{unit}"
    return f"{out}{rest}s"


def common(mac, ip, now, uptime):
    """The fields every captured UniFi switch sends whatever its model. The ids are made from the MAC, so they stay
    the same and no two devices share one."""
    anon = str(uuid.UUID(bytes=hashlib.sha256(b"dragoman anon_id " + mac.encode()).digest()[:16], version=4))
    digest = hashlib.sha256(b"dragoman port " + mac.encode()).digest()
    return {
        "anon_id": anon, "hash_id": anon.replace("-", "")[16:], "boot": {"id": BOOT_ID}, "bootid": 0,
        "guest_token": GUEST_TOKEN, "guest_kicks": 0, "ble_caps": 0, "ever_crash": False, "tm_ready": True,
        "selfrun_beacon": True, "ssh_session_table": [], "dhcp_server_table": [], "last_error_conns": [],
        "service_mac": next_mac(mac), "total_mac_in_used": 6,
        # Where a real switch listens for a nudge to inform at once. Nothing listens here: it informs on time instead.
        "connect_request_ip": ip, "connect_request_port": str(32768 + int.from_bytes(digest[:2]) % 28232),
        "uptime_str": uptime_text(uptime),
        "timestamp": datetime.datetime.fromtimestamp(int(now)).isoformat(),
    }


def next_mac(mac):
    n = (int(mac.replace(":", ""), 16) + 1) % (1 << 48)
    return ":".join(f"{b:02x}" for b in n.to_bytes(6))


def counters(root="/"):
    """The management interface's traffic since the start: every interface but lo, from /proc/net/dev."""
    names = ("rx_bytes", "rx_packets", "rx_errors", "rx_dropped", None, None, None, "rx_multicast",
             "tx_bytes", "tx_packets", "tx_errors", "tx_dropped")
    out = dict.fromkeys((n for n in names if n), 0)
    try:
        with open(os.path.join(root, "proc/net/dev")) as fh:
            for line in fh:
                dev, colon, rest = line.partition(":")
                if colon and dev.strip() != "lo":
                    for name, value in zip(names, rest.split()):
                        if name:
                            out[name] += int(value)
    except (OSError, ValueError):
        return {}
    return out


def network(root="/"):
    """The default gateway and the IPv6 addresses, read from the kernel; what cannot be read is left out."""
    def lines(name):
        try:
            with open(os.path.join(root, "proc/net", name)) as fh:
                return [line.split() for line in fh]
        except OSError:
            return []
    out = {}
    for f in lines("route")[1:]:
        if len(f) > 7 and f[1] == f[7] == "00000000" and f[2] != "00000000":
            out["gateway_ip"] = ".".join(str(b) for b in reversed(bytes.fromhex(f[2])))
            break
    for f in lines("arp")[1:]:
        if len(f) > 3 and f[0] == out.get("gateway_ip") and f[3] != "00:00:00:00:00:00":
            out["gateway_mac"] = f[3]
    out["ipv6"] = [f"{ipaddress.IPv6Address(bytes.fromhex(f[0]))}/{int(f[2], 16)}"
                   for f in lines("if_inet6") if len(f) > 5 and f[3] != "10"]
    return out

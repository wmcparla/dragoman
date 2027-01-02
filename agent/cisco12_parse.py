"""Parsers for the CLI output of a Catalyst on classic IOS 12.2 (docs/cisco12.md).

Every function here is a pure function of the text one `show` command printed. They are written against the
real output of a WS-C3750G-24T-S running IOS 12.2(55)SE4, captured on 2026-12-24 and kept in
tests/fixtures/cisco12.

What the real output of this image looks like, and where it differs from what the command reference suggests:

  * `show interfaces status` prints "a-full a-1000" for a negotiated port, and "auto auto" for a port that is
    down (the reference's "full 1000" is the *configured* form, which this switch does not print);
  * `show interfaces counters` prints two tables, "Port InOctets InUcastPkts InMcastPkts InBcastPkts" and
    "Port OutOctets OutUcastPkts OutMcastPkts OutBcastPkts", not one;
  * `show interfaces counters errors` prints "Align-Err FCS-Err Xmit-Err Rcv-Err UnderSize OutDiscards" and
    "Single-Col Multi-Col Late-Col Excess-Col Carri-Sen Runts Giants";
  * `show mac address-table` (not the "dynamic" form) prints the VLAN as "All" for the CPU's own addresses and
    the type in capitals ("STATIC", "DYNAMIC");
  * `show spanning-tree` prints "VLAN0001" as the block heading (not "VLAN1"), and the interface line as
    "Gi1/0/23            Root FWD 4         128.23   P2p";
  * `show vlan brief` wraps its port list over several lines and pads the status column, so the columns are
    found by their values, not by position;
  * `show interfaces trunk` reports the allowed VLANs as "1-4094" (a range) and the active ones as a list;
  * `show interfaces switchport` prints one block per port, headed by "Name: Gi1/0/1";
  * `show environment all` is invalid input on this image, and `show lldp neighbors detail` answers
    "% LLDP is not enabled": both are facts, not parse failures.
"""

import re

from cisco_num import ascii_int

PORT = r"(?:Gi|Fa|Te|FastE|GigabitE|TenGigE)\d+(?:/\d+){1,2}"
CHANNEL = r"Po\d+"
# The short name of an interface, as `show interfaces status` and `show vlan brief` write it.
SHORT = r"(?:Gi|Fa|Te|FastE|GigabitE|TenGigE)\d+(?:/\d+){1,2}"

# The Status column of `show interfaces status`: what IOS 12.2 writes there.
STATUSES = ("connected|notconnect|disabled|err-disabled|inactive|monitoring|sfpAbsent|sfpabsent|admin-down|"
            "err-disabled|inactive")


class ParseError(ValueError):
    """The output is not the output the parser knows."""


def _int(text):
    """The number in `text`, or None when it is not one."""
    return ascii_int(str(text).strip(), 0, 2 ** 63 - 1)


def mac(dotted):
    """'0011.2233.4455' -> '02:00:00:00:ee:01'. None when it is not a MAC address.

    The colon-separated form is accepted too, and a bare "00e16da005c0" (the way CDP names a neighbour).
    """
    h = str(dotted).strip().replace(".", "").replace(":", "").replace("-", "").lower()
    if len(h) != 12 or any(c not in "0123456789abcdef" for c in h):
        return None
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


# --- show interfaces status ---------------------------------------------------------------------------------------

def interfaces_status(text):
    """{port: {name, status, vlan, duplex, speed, type}} from `show interfaces status`.

    The port column holds the short name ("Gi1/0/1"); the Name column the description, which is empty on most
    ports. The Status column is one of "connected", "notconnect", "disabled", "err-disabled", "inactive",
    "monitoring" or "sfpAbsent". A trunk shows the VLAN "trunk" in the Vlan column. The columns are fixed, so
    they are read by position and not by counting the fields: the Name column may be empty.

    The real output of the 3750G writes "a-full a-1000" for a negotiated port and "auto auto" for a port that
    is down; "auto" is not a speed, and a port that is not connected has no speed at all.
    """
    out = {}
    for line in text.splitlines():
        line = line.rstrip()
        if not line.strip() or line.lstrip().startswith("Port "):
            continue
        # The Name column may be empty, so the columns are found by their values: the Status column is one of
        # a known set of words, and the Vlan and Duplex columns follow it. The Type column may hold a space
        # ("1000BaseSX SFP", "Not Present").
        m = re.match(rf"({SHORT})\s+(.*?)\s*({STATUSES})\s+(\S+)\s+((?:a-)?(?:full|half|auto))\s+(\S+)(?:\s+(\S.*))?$", line)
        if not m:
            continue
        port, name, status, vlan, duplex, speed, kind = m.groups()
        out[port] = {"name": name.strip(), "status": status.lower(), "vlan": vlan,
                     "duplex": duplex.lower(), "speed": speed.lower(), "type": kind or ""}
    if not out:
        raise ParseError("show interfaces status: no ports in the answer")
    return out


def status_speed(status):
    """(speed in Mbit/s, full duplex) from one port's status line. 0 and True when the link is down.

    "a-full" and "a-1000" are a negotiated port; "full" and "1000" are a configured one. "auto" is what the
    switch writes for a port that is down: it has negotiated nothing, so there is no speed and no duplex.
    """
    if status["status"] != "connected":
        return 0, True
    duplex, speed = status["duplex"], status["speed"]
    auto = duplex.startswith("a-") or speed.startswith("a-")
    d = duplex[2:] if auto else duplex
    s = speed[2:] if auto else speed
    if d in ("auto", "") or s in ("auto", ""):
        return 0, True
    full = d in ("full", "f")
    if d in ("half", "h"):
        full = False
    m = re.fullmatch(r"(\d+)", s)
    return (int(m.group(1)) if m else 0), full


# --- show interfaces counters ------------------------------------------------------------------------------------

# The counter columns of IOS 12.2, as `show interfaces counters` and `show interfaces counters errors` write
# them. They are parsed from the heading, so a column set the parser does not know is skipped rather than read
# as the wrong number.
COUNTER_HEADS = {
    "inoctets": "rx_bytes", "inucastpkts": "rx_packets", "inmcastpkts": "rx_multicast", "inbcastpkts": "rx_broadcast",
    "outoctets": "tx_bytes", "outucastpkts": "tx_packets", "outmcastpkts": "tx_multicast", "outbcastpkts": "tx_broadcast",
    "align-err": "rx_align_errors", "fcs-err": "rx_fcs_errors", "xmit-err": "tx_errors", "rcv-err": "rx_errors",
    "undersize": "rx_undersize", "outdiscards": "tx_discards",
    "single-col": "rx_single_collisions", "multi-col": "rx_multi_collisions",
    "late-col": "rx_late_collisions", "excess-col": "rx_excess_collisions", "carri-sen": "rx_carrier_sense",
    "runts": "rx_runts", "giants": "rx_giants", "input errors": "rx_errors", "output errors": "tx_errors",
}


def counters(text):
    """{port: {counter: number}} from `show interfaces counters` and `show interfaces counters errors`.

    The output has several tables, each with its own heading ("Port InOctets InUcastPkts ..."), and the same
    port appears in more than one of them. A counter the switch does not report is left out, not made up.
    """
    out, heads = {}, []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("port "):
            heads = [h.lower() for h in line.split()[1:]]
            continue
        if not heads:
            continue
        f = line.split()
        if len(f) != len(heads) + 1 or not re.fullmatch(PORT, f[0]):
            continue
        port, values = f[0], f[1:]
        for head, value in zip(heads, values):
            key = COUNTER_HEADS.get(head)
            n = _int(value)
            if key and n is not None:
                out.setdefault(port, {})[key] = n
    return out


def interface_counters(text):
    """{port: {counter: number}} from `show interfaces <port> counters`, the per-interface form.

    IOS 12.2 prints it as one line per counter:
        Gi1/0/1 is up, line protocol is up (connected)
          Hardware is Gigabit Ethernet, address is 0011.2233.4455 (bia ...)
          5 minute input rate 13000 bits/sec, 7 packets/sec
             502624161 packets input, 148913406374 bytes, 0 no buffer
             Received 1738144 broadcasts (1732398 multicasts)
             0 runts, 0 giants, 0 throttles
             0 input errors, 0 CRC, 0 frame, 0 overrun, 0 ignored
          ...
    """
    out = {}
    for block in re.split(r"^(?=\S+\s+is\s+\w+,)", text, flags=re.M):
        m = re.match(rf"({IFACE}\S*)\s+is\s+", block)
        if not m:
            continue
        port, c = m.group(1), {}
        n = re.search(r"(\d+) packets input, ([\d,]+) bytes", block)
        if n:
            c["rx_packets"], c["rx_bytes"] = int(n.group(1)), int(n.group(2).replace(",", ""))
        n = re.search(r"(\d+) packets output, ([\d,]+) bytes", block)
        if n:
            c["tx_packets"], c["tx_bytes"] = int(n.group(1)), int(n.group(2).replace(",", ""))
        n = re.search(r"(\d+) broadcasts \((\d+) multicasts\)", block)
        if n:
            c["rx_broadcast"], c["rx_multicast"] = int(n.group(1)), int(n.group(2))
        n = re.search(r"(\d+) broadcast packets", block)
        if n:
            c["tx_broadcast"] = int(n.group(1))
        n = re.search(r"(\d+) multicast packets", block)
        if n:
            c["tx_multicast"] = int(n.group(1))
        n = re.search(r"(\d+) input errors", block)
        if n:
            c["rx_errors"] = int(n.group(1))
        n = re.search(r"(\d+) output errors", block)
        if n:
            c["tx_errors"] = int(n.group(1))
        n = re.search(r"(\d+) runts, (\d+) giants", block)
        if n:
            c["rx_runts"], c["rx_giants"] = int(n.group(1)), int(n.group(2))
        if c:
            out[port] = c
    return out


# --- show mac address-table --------------------------------------------------------------------------------------

def mac_table(text):
    """{port: [{"mac", "vlan", "static"}]} from `show mac address-table` (or the "dynamic" form).

    The heading is "Vlan Mac Address Type Ports"; the Type column is "DYNAMIC" or "STATIC". A port column may
    hold several ports separated by commas. The switch's own CPU addresses are on the VLAN "All" and on the
    port "CPU": they are not on a port, so they are left out. What is behind a link aggregation is on "Po1".
    """
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 4:
            continue
        vlan, address, kind, ports_field = f[0], f[1], f[2].lower(), f[3]
        if not re.fullmatch(r"all|\d{1,4}", vlan):
            continue
        address = mac(address)
        if not address:
            continue
        for port in ports_field.split(","):
            port = port.strip()
            if not re.fullmatch(rf"{PORT}|{CHANNEL}", port):
                continue
            out.setdefault(port, []).append({"mac": address,
                                             "vlan": None if vlan.lower() == "all" else int(vlan),
                                             "static": kind.startswith("static")})
    return out


# --- show cdp neighbors detail -----------------------------------------------------------------------------------

def cdp_neighbours(text, ports):
    """The inform's lldp_table from `show cdp neighbors detail`.

    CDP names the neighbour by its "Device ID", which on this switch is the neighbour's MAC address without
    separators ("00e16da005c0") for the switch, and a hostname for a device that has one. The controller draws a
    neighbour by its MAC (the chassis id), so a neighbour whose Device ID is not a MAC is left out.

    `ports` is the list of the switch's port names, in UniFi order.
    """
    out = []
    for part in re.split(r"^-+$", text, flags=re.M):
        if not part.strip():
            continue
        device = re.search(r"^Device ID: (\S+)", part, re.M)
        iface = re.search(r"^Interface: ([^,]+),\s*Port ID \(outgoing port\): (\S+)", part, re.M)
        if not device or not iface:
            continue
        local = long_name(iface.group(1).strip())
        if local not in ports:
            continue
        chassis = mac(device.group(1))
        if not chassis:
            # Some devices are named "hostname (0011.2233.4455)"; the address is in the brackets.
            m = re.search(r"^Device ID: .*\(([0-9a-fA-F.]{14})\)", part, re.M)
            chassis = mac(m.group(1)) if m else None
        if not chassis:
            continue
        idx = ports.index(local) + 1
        out.append({"chassis_id": chassis.upper(), "is_wired": True, "local_port_idx": idx,
                    "local_port_name": f"Port {idx}", "port_descr": "",
                    "port_id": iface.group(2).strip(),
                    "system_name": device.group(1)})
    return out


def lldp_neighbours(text, ports):
    """The inform's lldp_table from `show lldp neighbors detail`.

    The record of each neighbour starts with "Local Interface:" and names the chassis with "System Name" and
    "System Description"; the MAC is in the "Chassis ID" line as "MAC Address" on a Catalyst 3750.

    This switch answers "% LLDP is not enabled": the function then returns an empty list, and the caller
    keeps the CDP neighbours.
    """
    out = []
    for part in re.split(r"^Local Interface: *", text, flags=re.M)[1:]:
        local = long_name(part.split(None, 1)[0].strip())
        if local not in ports:
            continue
        chassis = re.search(r"Chassis ID: (.*)$", part, re.M)
        if not chassis:
            continue
        address = mac(chassis.group(1).strip())
        if not address:
            continue
        idx = ports.index(local) + 1
        out.append({"chassis_id": address.upper(), "is_wired": True, "local_port_idx": idx,
                    "local_port_name": f"Port {idx}", "port_descr": "",
                    "port_id": (re.search(r"Port ID: (.*)$", part, re.M) or [None, ""])[1].strip(),
                    "system_name": (re.search(r"System Name: (.*)$", part, re.M) or [None, ""])[1].strip()})
    return out


def long_name(short):
    """'Gi1/0/1' -> 'GigabitEthernet1/0/1', 'Po1' -> 'Port-channel1'. IOS 12.2 accepts either.

    Only the short forms are converted: a name that is already long ("GigabitEthernet1/0/1") is left as it is.
    """
    s = str(short).strip()
    for full, short_ in (("GigabitEthernet", "Gi"), ("FastEthernet", "Fa"), ("TenGigabitEthernet", "Te"),
                          ("Port-channel", "Po")):
        if s.startswith(full):
            return s
    for short_, full in (("Gi", "GigabitEthernet"), ("Fa", "FastEthernet"), ("Te", "TenGigabitEthernet"),
                          ("Po", "Port-channel")):
        if s.startswith(short_):
            return full + s[len(short_):]
    return s


def short_name(long):
    """'GigabitEthernet1/0/1' -> 'Gi1/0/1'."""
    s = str(long).strip()
    for full, short_ in (("GigabitEthernet", "Gi"), ("FastEthernet", "Fa"), ("TenGigabitEthernet", "Te"),
                          ("Port-channel", "Po")):
        if s.startswith(full):
            return short_ + s[len(full):]
    return s


# --- show spanning-tree -----------------------------------------------------------------------------------------

# IOS 12.2 writes the role in short and the state in short: "Desg FWD", "Root FWD", "Altn BLK", "Back BLK".
STATES = {"FWD": "forwarding", "LRN": "learning", "BLK": "discarding", "LIS": "discarding", "BKN": "discarding",
          "DIS": "disabled"}
ROLES = {"Root": "root", "Desg": "designated", "Altn": "alternate", "Back": "backup", "Mstr": "master",
         "Disb": "disabled"}
RANK = {"discarding": 0, "learning": 1, "forwarding": 2, "disabled": 3}


def spanning_tree(text):
    """({port: {stp_role, stp_state, stp_pathcost, stp_edge_port}}, protocol) from `show spanning-tree`.

    IOS 12.2 prints one block per VLAN (PVST) or per instance (MST), each with its own protocol line
    ("ieee", "rstp" or "mst"), under a heading of the form "VLAN0001". A port appears in every block; the one
    that forwards least wins, so a port blocked in any VLAN shows blocked. The protocol is the one the blocks
    agree on.
    """
    found, protocols = {}, set()
    for block in re.split(r"^VLAN\d+\s*$", text, flags=re.M)[1:]:
        block = re.split(r"^VLAN\d+\s*$", block, flags=re.M)[0]
        p = re.search(r"Spanning tree enabled protocol (\S+)", block)
        if p:
            protocols.add(p.group(1).lower())
        for line in block.splitlines():
            m = re.match(rf"^({SHORT}|{CHANNEL})\s+(\w+)\s+(\w+)\*?\s+(\d+)\s+(\d+)\.(\d+)\s*(.*)$", line.strip())
            if not m:
                continue
            port, role, state, cost, prio, nbr, kind = m.groups()
            found.setdefault(long_name(port), []).append({
                "stp_role": ROLES.get(role, role.lower()),
                "stp_state": STATES.get(state, "discarding"),
                "stp_pathcost": int(cost),
                "stp_edge_port": "Edge" in kind.split()})
    out = {}
    for name, entries in found.items():
        out[name] = min(entries, key=lambda e: RANK.get(e["stp_state"], 9))
    protocol = "mst" if "mst" in protocols else "rapid-pvst" if "rstp" in protocols else \
        "pvst" if "ieee" in protocols else ""
    return out, protocol


def stp_summary(text):
    """(mode, root vlans) from `show spanning-tree summary`.

    The switch writes "Switch is in pvst mode" and "Root bridge for: VLAN0010, VLAN0020, VLAN0030, VLAN0040".
    """
    mode = ""
    m = re.search(r"^Switch is in (\S+) mode", text, re.M)
    if m:
        mode = m.group(1).lower()
    vlans = []
    m = re.search(r"^Root bridge for:\s*(.+)$", text, re.M)
    if m:
        vlans = [int(v) for v in re.findall(r"VLAN(\d+)", m.group(1))]
    return mode, vlans


def stp_priority(text):
    """The switch's own bridge priority from `show spanning-tree`, or None.

    The line is "  Bridge ID  Priority    32769  (priority 32768 sys-id-ext 1)": the number is the priority
    with the system ID extension added, and the brackets say what the operator set. The value the controller
    compares is the one in the brackets: that is what a config would change.
    """
    m = re.search(r"Bridge ID\s+Priority\s+(\d+)\s+\(priority\s+(\d+)\s+sys-id-ext", text)
    if m:
        return int(m.group(2))
    m = re.search(r"Bridge ID\s+Priority\s+(\d+)", text)
    return int(m.group(1)) if m else None


# --- show vlan brief ---------------------------------------------------------------------------------------------

def vlans(text):
    """({VLAN id: name}, {VLAN id: [port names]}) from `show vlan brief`.

    The port list wraps over several lines, each continuing the last VLAN's list. The columns are padded, so
    the name is the second field and the status the third; a VLAN whose status is "act/unsup" (the media
    types IOS keeps) has no ports.
    """
    names, ports, vid = {}, {}, None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("VLAN Name") or line.lstrip().startswith("----"):
            continue
        m = re.match(r"^(\d{1,4})\s+(\S+)\s+(\S+)\s*(.*)$", line.rstrip())
        if m and not line.startswith(" "):
            vid, name, status, rest = int(m.group(1)), m.group(2), m.group(3), m.group(4)
            names[vid] = name
            ports.setdefault(vid, [])
            if rest.strip():
                ports[vid] += [p.strip() for p in rest.split(",") if re.fullmatch(PORT, p.strip())]
            continue
        if vid is not None and line.startswith(" "):
            for p in line.split(","):
                p = p.strip()
                if re.fullmatch(PORT, p):
                    ports[vid].append(p)
    if not names:
        raise ParseError("show vlan brief: no VLANs in the answer")
    return names, ports


# --- show interfaces trunk ---------------------------------------------------------------------------------------

def vlan_set(text):
    """'1-4094' or '1,10,20' -> {1, 10, 20, 4094}."""
    out = set()
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        a, _, b = part.partition("-")
        lo = ascii_int(a, 1, 4094)
        hi = ascii_int(b, 1, 4094) if b else lo
        if lo is None:
            continue
        out.update(range(lo, (hi or lo) + 1))
    return out


def trunks(text):
    """{port: {"native": int, "allowed": set of VLAN ids, "active": set of VLAN ids}} from
    `show interfaces trunk`.

    The output has four tables, each under its own heading: the first names the mode, the encapsulation, the
    status and the native VLAN of each trunk; the second lists the VLANs allowed on the trunk; the third the
    ones allowed and active in the management domain; the fourth the ones in the spanning tree's forwarding
    state. "1-4094" is a range, so it is expanded.

    The ports are named the long way ("GigabitEthernet1/0/23"), like every other table of this backend: the
    guard compares these names with the blocks it renders, which are long too.
    """
    out, tables = {}, {}
    for heading, line in _heading(text):
        f = line.split()
        if not f:
            continue
        port = f[0]
        if not re.fullmatch(PORT, port):
            continue
        if len(f) >= 5 and re.fullmatch(r"\d+", f[-1]):
            # The first table: "Gi1/0/23 on 802.1q trunking 10".
            out[long_name(port)] = {"native": int(f[-1]), "mode": f[1], "encapsulation": f[2], "status": f[3],
                                   "allowed": set(), "active": set()}
            continue
        if len(f) == 2 and re.fullmatch(r"[\d,\-]+", f[1]):
            # The other three tables: the same port with a list of VLANs. Which one it is depends on the
            # heading above it.
            tables.setdefault(heading, {})[long_name(port)] = vlan_set(f[1])
    for port, d in out.items():
        for heading, per_port in tables.items():
            if port not in per_port:
                continue
            if "active" in heading:
                d["active"] = per_port[port]
            elif "allowed" in heading:
                d["allowed"] = per_port[port]
    return out


def _heading(text):
    """Yield (heading, line) for every line of `text`, with the table heading it is under.

    The headings of `show interfaces trunk` are the lines that name a column after "Port":
    "Port        Vlans allowed on trunk". A data row starts with a port name and then numbers, so it is never
    taken for a heading.
    """
    heading = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Port ") and len(stripped.split()) > 2:
            heading = stripped
        yield heading, line


# --- show interfaces switchport ----------------------------------------------------------------------------------

def switchports(text):
    """{port: {"mode", "access", "native", "trunking", "protected", "voice"}} from
    `show interfaces switchport`.

    One block per port, headed by "Name: Gi1/0/1". The mode is "static access" or "trunk" administratively and
    "static access", "trunk" or "down" operationally. The access VLAN and the trunking native VLAN are
    written with their name: "Access Mode VLAN: 10 (Management)".
    """
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^Name:\s*(\S+)", line)
        if m:
            cur = short_name(m.group(1))
            out[cur] = {"mode": "", "operational": "", "access": None, "native": None, "trunking": set(),
                        "protected": False, "voice": None}
            continue
        if cur is None or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key == "Administrative Mode":
            out[cur]["mode"] = value.lower()
        elif key == "Operational Mode":
            out[cur]["operational"] = value.lower()
        elif key == "Access Mode VLAN":
            out[cur]["access"] = _vlan_of(value)
        elif key == "Trunking Native Mode VLAN":
            out[cur]["native"] = _vlan_of(value)
        elif key == "Trunking VLANs Enabled":
            out[cur]["trunking"] = vlan_set(value) if value.upper() != "ALL" else set()
            out[cur]["all_vlans"] = value.upper() == "ALL"
        elif key == "Protected":
            out[cur]["protected"] = value.lower() == "true"
        elif key == "Voice VLAN":
            out[cur]["voice"] = _vlan_of(value) if value.lower() != "none" else None
    return out


def _vlan_of(value):
    """'10 (Management)' -> 10. '1 (default)' -> 1. 'none' -> None."""
    m = re.match(r"(\d+)", str(value).strip())
    return int(m.group(1)) if m else None


# --- show processes cpu ------------------------------------------------------------------------------------------

def cpu(text):
    """The CPU load in percent from `show processes cpu`: the five-second figure.

    IOS 12.2 writes "CPU utilization for five seconds: 4%/0%; one minute: 5%; five minutes: 5%". The second
    number of the first pair is the time spent at the interrupt level, which is part of the total.
    """
    m = re.search(r"CPU utilization for five seconds:\s*(\d+)%/(?:(\d+)%)?", text)
    if not m:
        return None
    return int(m.group(1))


def memory(text):
    """(used bytes, free bytes) from `show memory statistics`.

    The real output of this image is a table of pools:
        Processor    406A260    71109792    32002164    39107628    37354216    16768896
              I/O    6400000    12582912     8687076     3895836     3859508     3893808
    The "Processor" row is the switch's memory: the Used column is what it uses, the Free column what is left.
    """
    used = free = None
    for line in text.splitlines():
        f = line.split()
        if len(f) < 5 or f[0].lower() != "processor":
            continue
        used, free = _int(f[3]), _int(f[4])
        break
    if used is None:
        m = re.search(r"Total memory used.*?(\d+) bytes", text, re.I)
        used = int(m.group(1)) if m else None
        m = re.search(r"Total memory available.*?(\d+) bytes", text, re.I)
        free = int(m.group(1)) if m else None
    return used, free


# --- show environment all ----------------------------------------------------------------------------------------

def environment(text):
    """{has_temperature, general_temperature, overheating, has_fan, fan_level} from `show env all`.

    `show env all` is invalid input on this image (the IPBASEK9 has no environment sensor), so this parser is
    called with an answer that is not the answer: it then reports no temperature and no fan, and the inform
    says nothing about them. IOS 12.2 writes "TEMPERATURE is OK", "Temperature Value: 33 Degree Celsius" and
    "Temperature State: GREEN"; the fans are "FAN 1 is OK" or "FAN is OK". A RED state means the switch is hot.
    """
    out = {"has_temperature": False, "general_temperature": None, "overheating": False,
           "has_fan": False, "fan_level": None}
    m = re.search(r"Temperature Value:\s*(-?\d+)\s*Degree Celsius", text, re.I)
    if m:
        out["has_temperature"] = True
        out["general_temperature"] = int(m.group(1))
    m = re.search(r"Temperature State:\s*(\S+)", text, re.I)
    if m and m.group(1).upper() in ("RED", "CRITICAL"):
        out["overheating"] = True
    fans = re.findall(r"^FAN(?:\s+(\d+))?\s+is\s+(\S+)", text, re.M | re.I)
    if fans:
        out["has_fan"] = True
        bad = any(state.lower() not in ("ok", "not present") for _, state in fans)
        out["fan_level"] = 0 if bad else None
    return out


# --- show etherchannel summary -----------------------------------------------------------------------------------

def channels(text):
    """{port-channel: [member ports]} from `show etherchannel summary`, all by their long names.

    One line per channel, "1      Po1(SU)         LACP      Gi1/0/1(P)     Gi1/0/2(P)", with the flags of the channel
    and of each member in brackets; a long member list goes on in the next line.
    """
    out, members = {}, None
    for line in text.splitlines():
        m = re.match(rf"\s*\d+\s+({CHANNEL})\(\w+\)", line)
        if m:
            members = out.setdefault(long_name(m.group(1)), [])
        elif not line.startswith(" "):
            members = None
        if members is not None:
            members += [long_name(p) for p in re.findall(rf"({PORT})\(\w+\)", line)]
    return out


# --- show version -----------------------------------------------------------------------------------------------

def version(text):
    """(uptime in seconds, version string) from `show version`.

    IOS 12.2 writes "uptime is 39 weeks, 4 days, 16 hours, 18 minutes" and
    "Cisco IOS Software, C3750 Software (C3750-IPBASEK9-M), Version 12.2(55)SE4, RELEASE SOFTWARE (fc1)".
    The hostname is in the line "SW3750 uptime is ...".
    """
    up = None
    m = re.search(r"uptime is (.+)", text)
    if m:
        size = {"week": 604800, "day": 86400, "hour": 3600, "minute": 60, "second": 1}
        up = sum(int(n) * size[u] for n, u in re.findall(r"(\d+)\s+(week|day|hour|minute|second)", m.group(1))) or None
    m = re.search(r"Version ([^,\s]+),", text)
    return up, (m.group(1) if m else "")


def hostname(text):
    """The switch's hostname from `show version`: "SW3750 uptime is ..."."""
    m = re.search(r"^(\S+) uptime is ", text, re.M)
    return m.group(1) if m else ""


def model(text):
    """The model and the software image of `show version`."""
    model_ = ""
    m = re.search(r"^Model number\s*:\s*(\S+)", text, re.M)
    if m:
        model_ = m.group(1)
    image = ""
    m = re.search(r"^System image file is \"(\S+)\"", text, re.M)
    if m:
        image = m.group(1)
    return model_, image


def base_mac(text):
    """The switch's own MAC address from `show version`."""
    m = re.search(r"Base ethernet MAC Address\s*:\s*([0-9a-f:.]+)", text, re.I)
    return mac(m.group(1)) if m else None


# --- show inventory ---------------------------------------------------------------------------------------------

def inventory(text):
    """{key: value} from `show inventory`.

    The real output of this image is two lines:
        NAME: "1", DESCR: "WS-C3750G-24T"
        PID: WS-C3750G-24T-S   , VID: V05  , SN: <SERIAL>
    """
    out = {}
    m = re.search(r'NAME:\s*"([^"]*)"\s*,\s*DESCR:\s*"([^"]*)"', text)
    if m:
        out["name"], out["descr"] = m.group(1), m.group(2)
    m = re.search(r"PID:\s*(\S+?)\s*,\s*VID:\s*(\S+?)\s*,\s*SN:\s*(\S+)", text)
    if m:
        out["pid"], out["vid"], out["sn"] = m.group(1), m.group(2), m.group(3)
    return out


# --- show ip interface brief -------------------------------------------------------------------------------------

def ip_interfaces(text):
    """{interface name: {"address", "status", "protocol"}} from `show ip interface brief`.

    The real output of this image:
        Interface              IP-Address      OK? Method Status                Protocol
        Vlan10                 192.0.2.2        YES NVRAM  up                    up
        GigabitEthernet1/0/1   unassigned      YES unset  up                    up
    """
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 6 or f[0].lower() == "interface":
            continue
        if not re.fullmatch(rf"{IFACE}\S*", f[0]):
            continue
        out[f[0]] = {"address": None if f[1].lower() == "unassigned" else f[1],
                     "ok": f[2].upper() == "YES", "method": f[3].lower(),
                     "status": f[4].lower(), "protocol": f[5].lower()}
    return out


# --- show ip route ----------------------------------------------------------------------------------------------

def routes(text):
    """[{prefix, mask, next_hop, interface, type}] from `show ip route`.

    The real output of this image has only connected routes:
        C       198.51.100.0/25 is directly connected, Vlan20
    """
    out = []
    for line in text.splitlines():
        m = re.match(r"^([A-Z])\s+(\d+\.\d+\.\d+\.\d+)/(\d+)\s+is\s+(.*)$", line.strip())
        if not m:
            continue
        kind, prefix, mask, rest = m.groups()
        nxt, _, iface = rest.partition(",")
        out.append({"type": kind.lower(), "prefix": prefix, "mask": int(mask),
                    "next_hop": nxt.strip(), "interface": iface.strip()})
    return out


# --- show ip dhcp pool ------------------------------------------------------------------------------------------

def dhcp_pools(text):
    """{pool name: {"network", "mask", "default_router", "dns", "domain"}} from `show ip dhcp pool`.

    The real output of this image is a block per pool, with the numbers of the addresses:
        Pool vlan20 :
         Utilization mark (high/low)    : 100 / 0
         Total addresses                : 126
         Leased addresses               : 0
        ...
         Current index        IP address range                    Leased/Excluded/Total
         198.51.100.1             198.51.100.1         - 198.51.100.126        0     / 39    / 126
    The pool's network and mask are not in this output; they are in the running config, so they are read
    there (dhcp_pools_config).
    """
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^Pool (\S+) :\s*$", line)
        if m:
            cur = m.group(1)
            out[cur] = {"total": None, "leased": None, "excluded": None, "first": None, "last": None}
            continue
        if cur is None:
            continue
        m = re.match(r"^\s*Total addresses\s+:\s*(\d+)", line)
        if m:
            out[cur]["total"] = int(m.group(1))
            continue
        m = re.match(r"^\s*Leased addresses\s+:\s*(\d+)", line)
        if m:
            out[cur]["leased"] = int(m.group(1))
            continue
        m = re.match(r"^\s*Excluded addresses\s+:\s*(\d+)", line)
        if m:
            out[cur]["excluded"] = int(m.group(1))
            continue
        m = re.match(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)\s*-\s*(\d+\.\d+\.\d+\.\d+)", line)
        if m:
            out[cur]["first"], out[cur]["last"] = m.group(1), m.group(3)
    return out


def dhcp_pools_config(text):
    """{pool name: {"network", "mask", "default_router", "dns", "domain"}} from `show running-config`.

    The pools are in the running config, each under "ip dhcp pool <name>":
        ip dhcp pool vlan20
           network 198.51.100.0 255.255.255.128
           default-router 198.51.100.2
           dns-server 192.0.2.19
           domain-name example.home
    """
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^ip dhcp pool (\S+)\s*$", line)
        if m:
            cur = m.group(1)
            out[cur] = {"network": None, "mask": None, "default_router": [], "dns": [], "domain": None,
                        "hosts": []}
            continue
        if cur is None:
            continue
        m = re.match(r"^\s+network (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)\s*$", line)
        if m:
            out[cur]["network"], out[cur]["mask"] = m.group(1), m.group(2)
            continue
        m = re.match(r"^\s+default-router ([\d.\s]+)\s*$", line)
        if m:
            out[cur]["default_router"] = m.group(1).split()
            continue
        m = re.match(r"^\s+dns-server ([\d.\s<>A-Z-]+)\s*$", line)
        if m:
            out[cur]["dns"] = m.group(1).split()
            continue
        m = re.match(r"^\s+domain-name (\S+)\s*$", line)
        if m:
            out[cur]["domain"] = m.group(1)
            continue
        m = re.match(r"^\s+host (\d+\.\d+\.\d+\.\d+) ([\d.\s]+)\s*$", line)
        if m:
            out[cur]["hosts"].append({"address": m.group(1), "mask": m.group(2).strip()})
    return out


# --- show ip dhcp binding ---------------------------------------------------------------------------------------

def dhcp_bindings(text):
    """[{address, client, lease, type}] from `show ip dhcp binding`.

    The real output of this image:
        192.0.2.6            0102.0000.00ee.01       Infinite                Manual
    The client is the hardware address (with the "01" prefix a client-identifier carries) or a user name.
    """
    out = []
    for line in text.splitlines():
        f = line.split()
        if len(f) < 3 or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", f[0]):
            continue
        out.append({"address": f[0], "client": f[1], "lease": f[2] if len(f) > 2 else "",
                    "type": f[3] if len(f) > 3 else ""})
    return out


# --- show ip access-lists ---------------------------------------------------------------------------------------

def access_lists(text):
    """[name] from `show ip access-lists`.

    The real output of this image is empty: there is no IPv4 ACL on the switch. The list is then empty, and
    the inform says nothing about ACLs.
    """
    out = []
    for line in text.splitlines():
        m = re.match(r"^(\S+)\s+\(\d+ match(es)?\)", line.strip())
        if m:
            out.append(m.group(1))
    return out


# --- show errdisable ---------------------------------------------------------------------------------------------

def errdisable_detect(text):
    """{reason: mode} from `show errdisable detect`: the reasons the switch watches for, and how.

        bpduguard                    Enabled      port
    """
    out = {}
    for line in text.splitlines():
        m = re.match(r"^(\S.*?)\s{2,}(Enabled|Disabled)\s+(\S+)\s*$", line)
        if m:
            out[m.group(1).strip()] = {"detection": m.group(2).lower(), "mode": m.group(3)}
    return out


def errdisable_recovery(text):
    """({reason: enabled}, interval in seconds) from `show errdisable recovery`.

        bpduguard                    Disabled
        ...
        Timer interval: 300 seconds
    """
    out, interval = {}, None
    for line in text.splitlines():
        m = re.match(r"^(\S.*?)\s{2,}(Enabled|Disabled)\s*$", line)
        if m:
            out[m.group(1).strip()] = m.group(2).lower() == "enabled"
            continue
        m = re.search(r"Timer interval:\s*(\d+)\s*seconds", line)
        if m:
            interval = int(m.group(1))
    return out, interval


# --- show storm-control ------------------------------------------------------------------------------------------

def storm_control(text):
    """{port: {"state", "upper", "lower", "current"}} from `show storm-control`.

    The real output of this image has no rows: no port has a storm-control filter.
    """
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 5 or not re.fullmatch(PORT, f[0]):
            continue
        out[f[0]] = {"state": f[1].lower(), "upper": f[2], "lower": f[3], "current": f[4]}
    return out


# --- show port-security ------------------------------------------------------------------------------------------

def port_security(text):
    """{port: {"max", "current", "violations", "action"}} from `show port-security`.

    The real output of this image has no secure port: the table is empty. The summary lines say how many
    addresses the system allows in all.
    """
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 5 or not re.fullmatch(PORT, f[0]):
            continue
        out[f[0]] = {"max": f[1], "current": f[2], "violations": f[3], "action": f[4]}
    return out


# --- show monitor -----------------------------------------------------------------------------------------------

def monitor_sessions(text):
    """[{source, direction, ports}] from `show monitor`.

    The real output of this image says "No SPAN configuration is present in the system.": there is no session.
    """
    out = []
    for line in text.splitlines():
        m = re.match(r"^\s*Monitor Session \d+\s*$", line)
        if m:
            out.append({"source": "", "direction": "", "ports": []})
            continue
        if not out:
            continue
        m = re.match(r"^\s*RX\s*:\s*(.*)$", line)
        if m:
            out[-1]["direction"] = "rx"
            out[-1]["source"] = m.group(1).strip()
            continue
        m = re.match(r"^\s*TX\s*:\s*(.*)$", line)
        if m:
            out[-1]["direction"] = "tx"
            out[-1]["source"] = m.group(1).strip()
            continue
        m = re.match(r"^\s*Both\s*:\s*(.*)$", line)
        if m:
            out[-1]["direction"] = "both"
            out[-1]["source"] = m.group(1).strip()
            continue
    return out


# --- show running-config ----------------------------------------------------------------------------------------

def running_interfaces(text):
    """{interface name: {lines}} from `show running-config`: the lines of each interface block.

    The block's lines are the ones indented under it. A line the agent never writes is kept, so the caller can
    see what the switch runs.
    """
    out, current = {}, None
    for line in text.splitlines():
        if not line.strip() or line.strip().startswith("!"):
            continue
        if not line.startswith((" ", "\t")):
            m = re.match(r"^interface (\S+)", line.strip())
            if m:
                current = m.group(1)
                out.setdefault(current, [])
            else:
                current = None
            continue
        if current:
            out[current].append(line.strip())
    return out


def running_vlans(text):
    """[VLAN ids] from `show running-config`: the VLANs the switch has in its database."""
    return [int(m.group(1)) for m in map(re.compile(r"^vlan (\d+)\s*$").match, text.splitlines()) if m]


def running_stp_mode(text):
    """The spanning-tree mode the switch runs: "pvst", "rapid-pvst" or "mst". "" when it says nothing."""
    m = re.search(r"^spanning-tree mode (\S+)", text, re.M)
    return m.group(1) if m else ""


def running_svis(text):
    """{SVI name: {"address", "mask"}} from `show running-config`: the addresses on the SVIs."""
    out = {}
    for name, lines in running_interfaces(text).items():
        for line in lines:
            m = re.fullmatch(r"ip address (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)", line)
            if m and name.startswith("Vlan"):
                out[name] = {"address": m.group(1), "mask": m.group(2)}
    return out


def running_global(text):
    """The global lines of `show running-config`: the lines that are not in an interface block.

    These are the lines the agent writes at the global level ("vlan 10", "lldp run"), so the write path can
    tell what the switch already has from what it would add.
    """
    out = []
    for line in text.splitlines():
        if not line.strip() or line.strip().startswith("!"):
            continue
        if line.startswith((" ", "\t")):
            continue
        out.append(line.strip())
    return out


def running_stp_lines(text):
    """The global spanning-tree lines of `show running-config`.

    IOS 12.2 writes the mode and the priority at the global level; the per-port lines (portfast, bpduguard)
    are in the interface blocks and are not here.
    """
    return [line.strip() for line in text.splitlines()
            if line.startswith("spanning-tree ") and not line.startswith((" ", "\t"))]

"""What a Cisco 300 series switch says, and what it is told: pure functions of its output (docs/sg300.md).

The parsers read the output of the commands in `SHOW`; the translators build the commands in `CONFIG`. Nothing here
talks to a switch, so all of it is tested without hardware.

The forms are the ones in Cisco's own documentation: the *CLI Reference Guide for Cisco 300 Series Switches*
(78-20269-01, release 1.1) for the commands and their output, and the *Cisco 300 Series Managed Switches
Administration Guide* (release 1.4) for what a port's settings mean. A Cisco SG300-10PP on firmware 1.4.11.4
answers as these do; see docs/sg300.md for what was read where.
"""

import re

# --- the ports of a 300 series switch ----------------------------------------------------------------------------
# A 300 series switch names its copper ports gi1..giN and its combo ports giN+1.. (each combo port is one port, with
# a copper and an SFP cage in it; the CLI numbers them as one). The names are lowercase and never padded.
PORT = re.compile(r"gi(\d{1,2})\b")

# `show interfaces status` prints two tables: the copper ports, then the internal PoE port. The second one is not a
# port and is not counted.
POE_PORT = re.compile(r"\bPo(\d+)\b")

# The names the switch gives its own ports in its messages, and the ones a port may be called in a config.
NAME = re.compile(r"^(gi|gigabitethernet|te|fa|fastethernet)(\d+)$", re.I)

# The speeds the switch reports, in Mbit/s.
SPEEDS = {"10": 10, "100": 100, "1000": 1000, "10G": 10000, "2500": 2500}

# The PoE states a port can be in (CLI Reference Guide, "show power inline": Status).
POE_STATUS = {"on": True, "off": False, "testing": False, "searching": False, "test-fail": False, "fault": False}
# The priorities a port can have (CLI Reference Guide, "power inline priority").
POE_PRIORITY = {"critical": "critical", "high": "high", "low": "low"}


class SwitchError(ValueError):
    """The switch answered something this backend does not know how to read."""


def port_number(name):
    """The number of a port the switch names, or None when the name is not a port."""
    m = NAME.match((name or "").strip())
    return int(m[2]) if m else None


def port_name(number, long=False):
    """The switch's own name of a port number: gi1, gi2, ...

    With `long`, the name the switch uses in the commands that take a port: "gigabitethernet 2". The
    capture of `show interfaces counters` used that form, and the switch does not take the short one
    there ("show interfaces counters gi2" is refused).
    """
    return f"gigabitethernet {number}" if long else f"gi{number}"


def expand_ports(spec):
    """The port numbers of a list like "1-8,10" or "auto", in the switch's order. Raises ValueError."""
    if spec.strip().lower() == "auto":
        return []
    out = set()
    for part in spec.split(","):
        m = re.fullmatch(r"(\d{1,2})(?:-(\d{1,2}))?", part.strip())
        if not m:
            raise ValueError(f"{part.strip()!r} is not a port or a rising range such as 1-8")
        lo, hi = int(m[1]), int(m[2] or m[1])
        if not 1 <= lo <= hi:
            raise ValueError(f"{part.strip()!r} is not a rising range of ports")
        out.update(range(lo, hi + 1))
    return sorted(out)


# --- show interfaces status --------------------------------------------------------------------------------------

def interfaces_status(text):
    """{port number: what `show interfaces status` says of it}.

    The measured output (an SG300-10PP on firmware 1.4.11.4) puts the table's heading over two lines:

        Port     Type         Duplex  Speed Neg      ctrl State       Pressure Mode
        gi1      1G-Copper      --      --     --     --  Down           --     --

    and the columns are: Port, Type, Duplex, Speed, Neg (auto-negotiation), Flow ctrl, Link State,
    Back Pressure, Mdix Mode. A port that is down shows "--" for the negotiated values.

    The PoE table that follows the ports (Po1, Po2, ...) is the switch's own internal power port and is not a port:
    it is left out.
    """
    out = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not re.match(r"^\s*(Port|Ch)\s+Type\s+Duplex", line, re.I):
            i += 1
            continue
        i += 1
        while i < len(lines) and re.match(r"^[\s-]+$", lines[i]):
            i += 1
        while i < len(lines):
            row = lines[i]
            i += 1
            if not row.strip():
                break
            f = row.split()
            if len(f) < 7:
                continue
            name = f[0]
            if re.fullmatch(r"Po\d+", name):
                break          # the second table starts: the internal PoE port is not a switch port
            number = port_number(name)
            if number is None:
                continue
            duplex, speed, neg, flow, state = f[2], f[3], f[4], f[5], f[6]
            out[number] = {
                "up": state.lower() == "up",
                "enabled": state.lower() != "disabled",
                "speed": SPEEDS.get(speed, 0),
                "full": duplex.lower() == "full",
                "autoneg": neg.lower() == "enabled",
                "flowctrl": flow.lower() == "on",
                "name": name,
            }
    if not out:
        raise SwitchError("show interfaces status: no ports in the answer")
    return out


def interfaces_configuration(text):
    """{port number: what `show interfaces configuration` says of it}: the admin state and the speed it is set to.

    The measured output has the heading over two lines and the columns: Port, Type, Duplex, Speed, Neg
    (auto-negotiation), Flow control, Admin State, Back Pressure, Mdix Mode. A port that is administratively down
    shows "Disabled" in the Admin State column.
    """
    out = {}
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not re.match(r"^\s*(Port|Ch)\s+Type\s+Duplex", line, re.I):
            continue
        for row in lines[index + 1:]:
            if not row.strip():
                break
            if re.fullmatch(r"[\s-]+$", row):
                continue
            f = row.split()
            if len(f) < 7:
                continue
            name = f[0]
            if re.fullmatch(r"Po\d+", name):
                break       # the second table starts: the internal PoE port is not a switch port
            number = port_number(name)
            if number is None:
                continue
            out[number] = {"admin": f[6].lower() != "disabled",
                            "speed": SPEEDS.get(f[3], 0),
                            "duplex": f[2].lower() == "full",
                            "autoneg": f[4].lower() == "enabled"}
        break
    return out


def descriptions(text):
    """{port number: the description on the port} from the running config's port blocks.

    This firmware has no `show interfaces description` (the command is not in the 300 series' CLI reference for
    it, and the capture of it is a "% Invalid input"), so the descriptions are read from the running config's
    "description" lines instead. The parser takes the blocks of `show running-config`.
    """
    out = {}
    for number, entry in running_config(text).ports.items():
        if entry.get("name"):
            out[number] = entry["name"]
    return out


# --- show interfaces counters ------------------------------------------------------------------------------------

# The counters a port's table holds. The In and Out tables have the same four columns.
COUNTER_FIELDS = {
    "rx": ("rx_packets", "rx_multicast", "rx_broadcast", "rx_bytes"),
    "tx": ("tx_packets", "tx_multicast", "tx_broadcast", "tx_bytes"),
}


def counters(text):
    """{port number: the counters of the port} from `show interfaces counters giN`.

    The measured output has two tables (in and out) and a list of error counters. The port's name is on the row of
    the table, not in its heading.

    The last column (the octets) is wrapped by the switch onto a second line when it does not fit:

        gi2         3141634923    15625574     48345938   206945242310
                                                          7

    so the row is read as the numbers that follow the port name, with the wrapped remainder appended to the last
    of them.

    Only the counters the switch reports are returned; a counter that is not there is left out, not made up as zero.
    """
    out = {}
    counts = {}
    number = None
    for direction in ("rx", "tx"):
        fields = COUNTER_FIELDS[direction]
        head = re.search(rf"Port\s+{'In' if direction == 'rx' else 'Out'}UcastPkts\s+"
                         rf"{'In' if direction == 'rx' else 'Out'}McastPkts\s+"
                         rf"{'In' if direction == 'rx' else 'Out'}BcastPkts\s+"
                         rf"{'In' if direction == 'rx' else 'Out'}Octets", text)
        if not head:
            continue
        row = _counter_row(text, head.end())
        if row is None:
            continue
        name, values = row
        if number is None:
            number = port_number(name)
            if number is None:
                break
        counts.update(dict(zip(fields, values)))
    if number is None:
        raise SwitchError("show interfaces counters: no port in the answer")
    for label, key in (("FCS Errors", "rx_errors"), ("Alignment Errors", "rx_alignment_errors"),
                       ("Single Collision Frames", "rx_single_collisions"),
                       ("Multiple Collision Frames", "rx_multiple_collisions"),
                       ("Late Collisions", "rx_late_collisions"), ("Excessive Collisions", "rx_excessive_collisions"),
                       ("Carrier Sense Errors", "rx_carrier_errors"), ("Oversize Packets", "rx_oversize"),
                       ("Internal MAC Rx Errors", "rx_mac_errors"), ("Symbol Errors", "rx_symbol_errors")):
        m = re.search(rf"^{re.escape(label)}:\s*(\d+)", text, re.M)
        if m:
            counts[key] = int(m[1])
    out[number] = counts
    return out


def _counter_row(text, start):
    """The port name and the four numbers of the first counter row after `start`.

    The last number may be wrapped onto the next line: the row then ends with a line that holds only digits.
    """
    lines = text[start:].splitlines()
    i = 0
    while i < len(lines) and (not lines[i].strip() or re.fullmatch(r"[\s-]+", lines[i])):
        i += 1
    if i >= len(lines):
        return None
    f = lines[i].split()
    if len(f) < 5 or not all(x.isdigit() for x in f[1:5]):
        return None
    values = [int(x) for x in f[1:5]]
    # The wrapped octets: the next line holds only the rest of the last number.
    if i + 1 < len(lines):
        rest = lines[i + 1].split()
        if rest and all(x.isdigit() for x in rest) and len(rest) == 1:
            values[-1] = values[-1] * 10 ** len(rest[0]) + int(rest[0])
    return f[0], values


def counters_all(text):
    """{port number: the counters of the port} from `show interfaces counters` (all the ports at once).

    The measured output has four tables: the ports' in and out counters, then the PoE channels' in and out
    counters. The PoE channel tables are not read: they are the switch's own internal power ports.

    The octets column is wrapped onto a second line, as in the per-port form.
    """
    out = {}
    for direction in ("rx", "tx"):
        fields = COUNTER_FIELDS[direction]
        head = re.search(rf"Port\s+{'In' if direction == 'rx' else 'Out'}UcastPkts\s+"
                         rf"{'In' if direction == 'rx' else 'Out'}McastPkts\s+"
                         rf"{'In' if direction == 'rx' else 'Out'}BcastPkts\s+"
                         rf"{'In' if direction == 'rx' else 'Out'}Octets", text)
        if not head:
            continue
        for name, values in _counter_rows(text, head.end()):
            number = port_number(name)
            if number is None:
                continue
            out.setdefault(number, {}).update(dict(zip(fields, values)))
    if not out:
        raise SwitchError("show interfaces counters: no ports in the answer")
    return out


def _counter_rows(text, start):
    """The port name and the four numbers of every counter row after `start`."""
    lines = text[start:].splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or re.fullmatch(r"[\s-]+", line):
            i += 1
            continue
        f = line.split()
        if len(f) < 5 or not all(x.isdigit() for x in f[1:5]):
            break
        values = [int(x) for x in f[1:5]]
        if i + 1 < len(lines):
            rest = lines[i + 1].split()
            if rest and len(rest) == 1 and rest[0].isdigit():
                values[-1] = values[-1] * 10 ** len(rest[0]) + int(rest[0])
                i += 1
        yield f[0], values
        i += 1


# --- show mac address-table --------------------------------------------------------------------------------------

def mac_table(text):
    """{port number: [MAC entries]} from `show mac address-table`.

    The measured output has the columns: Vlan, Mac Address, Port, Type. The port may be a port name, "0" (the
    switch itself, whose entry has the Type "self"), a port-channel name, or a number for a VLAN that the switch
    allocated for a routed port.

    The header is followed by an empty line and then a dashed rule: the rows start after both.
    """
    out = {}
    head = re.search(r"^\s*Vlan\s+Mac Address\s+Port\s+Type\s*$", text, re.M | re.I)
    if not head:
        raise SwitchError("show mac address-table: no table in the answer")
    for line in _rows(text, head.end()):
        f = line.split()
        if len(f) < 3:
            continue
        vlan, mac, where = f[0], f[1].lower(), f[2]
        kind = f[3].lower() if len(f) > 3 else "dynamic"
        if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", mac):
            continue
        number = port_number(where)
        if number is None:
            continue        # the switch itself, a port-channel, or an internal VLAN
        out.setdefault(number, []).append({"mac": mac, "vlan": int(vlan) if vlan.isdigit() else 1,
                                           "static": kind.startswith("static"), "age": 0})
    return out


def _rows(text, start=0):
    """The lines of a table that follow a header at `start`: the blank lines and the dashed rule are skipped."""
    for line in text[start:].splitlines():
        if not line.strip():
            continue
        if re.fullmatch(r"[\s-]+", line):
            continue
        yield line


# --- show lldp neighbors, show cdp neighbors --------------------------------------------------------------------

def lldp_neighbours(text, ports):
    """The inform's lldp_table from `show lldp neighbors`.

    The measured output has the columns: Port, Device ID, Port ID, System Name, Capabilities, TTL. The Device ID is
    the neighbour's chassis MAC address, which is what UniFi draws the topology from. The Port ID is what the
    neighbour calls its own port (an AP's LLDP port id is a short name like "xAbCdE").
    """
    out = []
    head = re.search(r"^\s*Port\s+Device ID\s+Port ID\s+System Name\s+Capabilities\s+TTL\s*$", text, re.M | re.I)
    if not head:
        return out
    for line in _rows(text, head.end()):
        f = line.split()
        if len(f) < 4:
            continue
        number = port_number(f[0])
        if number is None or number not in ports:
            continue
        device, port_id = f[1], f[2]
        if not re.fullmatch(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", device):
            continue
        out.append({"chassis_id": device.lower(), "is_wired": True, "local_port_idx": number,
                    "local_port_name": f"Port {number}", "port_id": port_id, "port_descr": ""})
    return out


def lldp_capabilities(text):
    """The capabilities of each LLDP neighbour, per port: {port number: the letters the switch printed}.

    The 300 series prints the neighbour's capabilities in `show lldp neighbors`, with its own legend above
    the table:

        System capability legend:
        B - Bridge; R - Router; W - Wlan Access Point; T - telephone;
        D - DOCSIS Cable Device; H - Host; r - Repeater;
        TP - Two Ports MAC Relay; S - S-VLAN; C - C-VLAN; O - Other

    So the letter "W" says the neighbour is a wireless access point, and "B" or "R" says it is a switch or
    a router. This is how the write path finds the access point's port: from what the switch says about
    the neighbour, not from a setting that names a port number.

    The measured answer of 2026-12-24: gi2 carries a neighbour with the capabilities "B, W".
    """
    out = {}
    head = re.search(r"^\s*Port\s+Device ID\s+Port ID\s+System Name\s+Capabilities\s+TTL\s*$", text, re.M | re.I)
    if not head:
        return out
    for line in _rows(text, head.end()):
        f = line.split()
        if len(f) < 4:
            continue
        number = port_number(f[0])
        if number is None:
            continue
        # The capabilities are the letters before the TTL: the switch writes them as "B, W" or as "R".
        letters = []
        for piece in f[1:]:
            if piece.endswith(",") and re.fullmatch(r"[A-Za-z]{1,2},", piece):
                letters.append(piece[:-1].upper())
            elif re.fullmatch(r"[A-Za-z]{1,3}", piece) and piece.upper() == piece:
                letters.append(piece.upper())
        if letters:
            out[number] = frozenset("".join(letters))
    return out


def is_access_point(capabilities):
    """Whether these LLDP capabilities say the neighbour is a wireless access point.

    The 300 series prints "W" for a WLAN Access Point in its own capability legend.
    """
    return "W" in (capabilities or ())


def cdp_neighbours(text, ports):
    """The neighbours from `show cdp neighbors`.

    The measured output's columns are: Device ID, Local Interface, Adv Ver., Time To Live, Capability, Platform,
    Port ID. The switch wraps a long value onto the next line, in the column it belongs to:

        SW3750.example.hom     gi7      2     167     R S I    cisco        GigabitEthe
        e                                                      WS-C3750G-24 rnet1/0/23
                                                         T

    so the wrapped continuation of each column is put back together before the row is read. The Device ID is a
    name here, not a MAC address, and UniFi draws its topology from the neighbour's chassis MAC: a neighbour
    whose Device ID is not a MAC address is read (the port it sits on is known) but is not in the lldp_table.
    """
    out = []
    for device, interface, _platform, port_id in cdp_rows(text):
        number = port_number(interface)
        if number is None or number not in ports:
            continue
        if not re.fullmatch(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", device):
            continue
        out.append({"chassis_id": device.lower(), "is_wired": True, "local_port_idx": number,
                    "local_port_name": f"Port {number}", "port_id": port_id, "port_descr": ""})
    return out


# The columns of the CDP table, in the order the switch writes them.
CDP_COLUMNS = ("device", "interface", "version", "live", "capability", "platform", "port")


def cdp_rows(text):
    """The rows of the CDP table: (device id, local interface, platform, port id).

    The switch wraps a value that does not fit onto the next line, in the column it belongs to:

        SW3750.example.hom     gi7      2     167     R S I    cisco        GigabitEthe
        e                                                      WS-C3750G-24 rnet1/0/23
                                                               T

    so a row is one line and the lines that follow it, until the next row.

    The columns' places are taken from the dashed rule under the heading, not from the heading itself: the
    heading is centred over its column and is indented differently from the rows, while the rule marks the
    exact place every column starts at.
    """
    head = re.search(r"^\s*Device ID\s+Local\s+Adv", text, re.M)
    if not head:
        return []
    lines = text.splitlines()
    # The dashed rule under the heading: its runs of dashes are the columns, and the rows are under it.
    rule_at = None
    for index, line in enumerate(lines):
        if index < text[:head.start()].count("\n"):
            continue
        if re.fullmatch(r"[\s-]+", line) and line.count("-") > 3:
            rule_at = index
            break
    if rule_at is None:
        return []
    places, widths = _cdp_places(lines[rule_at])
    if len(places) < 2:
        return []
    order = [key for key in CDP_COLUMNS if key in places]
    rows, row = [], []
    for line in lines[rule_at + 1:]:
        if re.fullmatch(r"[\s-]+", line):
            continue        # the dashed rule
        if not line.strip():
            if row:
                rows.append(row)
                row = []
            continue
        if _cdp_is_row(line, places):
            if row:
                rows.append(row)
            row = [line]
        elif row:
            row.append(line)
    if row:
        rows.append(row)
    out = []
    for lines_of_row in rows:
        cells = _cdp_row_cells(lines_of_row, places, order, widths)
        out.append((cells.get("device", ""), cells.get("interface", ""),
                    cells.get("platform", ""), cells.get("port", "")))
    return out


def _cdp_places(rule):
    """({column: the place it starts at}, {column: how wide it is}), from the dashed rule under the heading."""
    places, widths = {}, {}
    for match in re.finditer(r"-+", rule):
        index = len(places)
        if index >= len(CDP_COLUMNS):
            break
        places[CDP_COLUMNS[index]] = match.start()
        widths[CDP_COLUMNS[index]] = len(match.group())
    return places, widths


def _cdp_is_row(line, places):
    """True when the line starts a CDP row: the second column is there.

    A continuation of the first column (the device id) starts in the first column's own place, so the device
    id cannot tell a row from a continuation by itself. A row has the local interface in the second column; a
    continuation line leaves it empty.
    """
    if not line.strip():
        return False
    if places["device"] and line[:places["device"]].strip():
        return False        # the line starts before the first column: not a row
    end = places["version"] if "version" in places else len(line)
    return bool(line[places["interface"]:end].strip())


def _cdp_row_cells(lines, places, order, widths):
    """The cells of one CDP row: the first line is cut at the columns' places, the lines after it continue them.

    A continuation line holds the continuation of one column and the continuation of the next, each in the
    column's own place: the pieces are given to the column whose place they start at.

    How the pieces are joined tells what the switch did. A value that fills its column to the last character
    was cut in the middle of a word ("GigabitEthe" + "rnet1/0/23" is "GigabitEthernet1/0/23"), so the pieces
    are joined without a space. A value that does not fill its column was broken at a space in it ("cisco"
    then "WS-C3750G-24" is "cisco WS-C3750G-24T"), so the pieces are joined with a space.
    """
    cells = {key: "" for key in order}
    first = lines[0]
    for index, key in enumerate(order):
        start = places[key]
        end = places[order[index + 1]] if index + 1 < len(order) else len(first)
        cells[key] = first[start:end].strip()
    for line in lines[1:]:
        for match in re.finditer(r"\S+(?: \S+)*?", line):
            piece = match.group()
            if not piece:
                continue
            key = _cdp_column_of(match.start(), places, order)
            if key is None:
                continue
            cells[key] = _cdp_join(cells[key], piece, widths.get(key, 0))
    return cells


def _cdp_join(cell, piece, width):
    """The cell with the piece put in it: with a space when the switch broke the value at one."""
    if not cell:
        return piece
    if len(cell) >= width:
        return cell + piece       # the value filled its column: it was cut in the middle of a word
    return cell + " " + piece


def _cdp_column_of(place, places, order):
    """The column a piece of a continuation line belongs to: the last one whose place is not after it."""
    key = None
    for name in order:
        start = places[name]
        if start <= place:
            key = name
        else:
            break
    return key


# --- show vlan ---------------------------------------------------------------------------------------------------

def vlans(text):
    """({VLAN id: its name}, {VLAN id: the ports in it}) from `show vlan`.

    The measured output (an SG300-10PP on firmware 1.4.11.4) is a row-per-VLAN table:

        Vlan       Name           Tagged Ports      UnTagged Ports      Created by
        ---- ----------------- ------------------ ------------------ ----------------
          1           1                               gi1-10,Po1-8           V
         20       Public          gi1-2,gi4-10                              S

    The columns are: VLAN, Name, Tagged Ports, UnTagged Ports, Created by. A VLAN with no tagged ports has an
    empty cell for them. The untagged ports of VLAN 1 are the PoE channels as well ("gi1-10,Po1-8"); the PoE
    channels are not ports and are left out.

    The columns are cut at the places the heading names them, so a VLAN whose name is longer than the column
    does not shift the port lists.
    """
    out = {}
    head = re.search(r"^\s*Vlan\s+Name\s+Tagged Ports\s+UnTagged Ports", text, re.M | re.I)
    if not head:
        raise SwitchError("show vlan: no VLANs in the answer")
    # The places of the columns, in the whole heading line: the match above stops at the last column it names.
    line = next(l for l in text.splitlines() if l.strip().startswith("Vlan"))
    starts = []
    for name in ("Vlan", "Name", "Tagged Ports", "UnTagged Ports", "Created by"):
        m = re.search(re.escape(name), line)
        if m:
            starts.append(m.start())
    for row in _rows(text, head.end()):
        f = row.split()
        if len(f) < 2 or not f[0].isdigit():
            continue
        number = int(f[0])
        cells = _cells(row, starts)
        out[number] = {"name": cells[1] if len(cells) > 1 else "", "ports": set(), "tagged": set()}
        out[number]["tagged"] = _port_list(cells[2] if len(cells) > 2 else "")
        out[number]["ports"] = _port_list(cells[3] if len(cells) > 3 else "")
    return out


def _cells(row, starts):
    """The cells of a row, cut at the places the heading's columns start.

    The heading is centred over each column and the values are left-aligned in it, so a value may start a
    little before its own column and run into the next one. Each value is therefore given to the column it
    starts in: the last column whose place is not after the value's own, with a slack of two characters for
    the centring of the heading.
    """
    out = [""] * len(starts)
    for match in re.finditer(r"\S+(?: \S+)*?(?=\s{2,}|\s*$)", row):
        place = match.start()
        column = 0
        for i, start in enumerate(starts):
            if start <= place + 2:
                column = i
            else:
                break
        out[column] = (out[column] + " " + match.group()).strip() if out[column] else match.group()
    return out


def _port_list(text):
    """The port numbers of a "Ports" entry: "gi1-2,gi5" or "gi1,gi3-4".

    The PoE channels ("Po1-8") are the switch's own internal power ports and are not ports: they are left out.
    """
    out = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(gi|gigabitethernet|po|port-channel)(\d+)(?:-(\d+))?", part, re.I)
        if not m:
            continue
        lo, hi = int(m[2]), int(m[3] or m[2])
        if m[1].lower() in ("po",):
            continue
        out.update(range(lo, hi + 1))
    return out


def natives(table):
    """{port: the VLAN it sends untagged} from the `show vlan` table.

    The untagged VLAN of a port is the one it sends untagged, and `show vlan` says so: the "UnTagged Ports"
    column of a VLAN holds the ports that are in it untagged. A port that is in no VLAN untagged has no
    untagged VLAN at all, and a port in two of them is a general port: the first (the lowest VLAN) is taken,
    because a port that sends two VLANs untagged is one the switch treats as a general port already.

    This is where the native VLAN of a port comes from when the running config does not say it: a 300 series
    switch writes `switchport trunk native vlan N` only when N is not the default, so the running config of a
    switch whose ports all carry VLAN 1 untagged says nothing about their native VLAN at all.
    """
    out = {}
    for vid, entry in sorted(table.items()):
        for number in entry.get("ports") or ():
            # The lowest VLAN wins: the switch lists the VLANs in the order it knows them.
            out.setdefault(number, vid)
    return out


# --- show interfaces switchport ----------------------------------------------------------------------------------

def switchport(text):
    """What `show interfaces switchport giN` says of one port: its mode, its native VLAN and its VLANs.

    The measured output:

        Port : gi2
        Port Mode: Trunk
        Ingress UnTagged VLAN ( NATIVE ): 1

        Port is member in:
        Vlan               Name               Egress rule     Added by
        1                  1                  Untagged          V
        20               Public                Tagged           S

    The Egress rule says how the VLAN goes out: "Tagged" or "Untagged". The native VLAN is the one that goes out
    untagged on a trunk.
    """
    out = {"port": None, "mode": None, "native": None, "tagged": set(), "untagged": set(), "ingress_filtering": None,
           "gvrp": None, "frame_type": None}
    m = re.search(r"^Port\s*:\s*(\S+)", text, re.M)
    if m:
        out["port"] = port_number(m[1])
    m = re.search(r"^Port Mode:\s*(\w+)", text, re.M)
    if m:
        out["mode"] = m[1].lower()
    m = re.search(r"^Ingress UnTagged VLAN \(\s*NATIVE\s*\)\s*:\s*(\d+)", text, re.M | re.I)
    if m:
        out["native"] = int(m[1])
    m = re.search(r"^Ingress Filtering:\s*(\S+)", text, re.M)
    if m:
        out["ingress_filtering"] = m[1].lower() == "true"
    m = re.search(r"^Gvrp Status:\s*(\S+)", text, re.M)
    if m:
        out["gvrp"] = m[1].lower()
    m = re.search(r"^Acceptable Frame Type:\s*(\S+)", text, re.M)
    if m:
        out["frame_type"] = m[1]
    # The VLANs the port is a member of.
    head = re.search(r"^Vlan\s+Name\s+Egress rule", text, re.M)
    if head:
        for line in _rows(text, head.end()):
            f = line.split()
            if len(f) < 3 or not f[0].isdigit():
                continue
            number = int(f[0])
            if f[2].lower().startswith("untagged"):
                out["untagged"].add(number)
            else:
                out["tagged"].add(number)
    return out


# --- show power inline -------------------------------------------------------------------------------------------

def poe(text):
    """({port number: what `show power inline` says of it}, the switch's nominal power in W, the power it draws in W)
    from `show power inline`.

    The measured output has two tables. The first is the switch's own power:

        Unit  Power  Nominal Power   Consumed Power   Usage Threshold   Traps   Temp (C)
        ---- ------- ------------- ------------------ --------------- --------- --------
          1     On      62 Watts       4 Watts (6%)          95         Disable     56

    The second is per port:

          Port      Powered Device         State          Status    Priority   Class
        -------- -------------------- ----------------- ------------ -------- ---------
          gi1                               Auto        Searching     low     class4
          gi2                               Auto            On        low     class3

    The State column says whether the port may supply power (Auto) or may not (Never). The Status column says
    whether it does (On) or not (Searching, Off, Fault). The Class is the class of the device ("class3"): a port
    that is searching reports the class it would give.

    The "Powered Device" column is empty when nothing is plugged in, so the row is cut at the places the heading
    names the columns, not at the spaces: the values are right-aligned in their columns.
    """
    nominal, consumed, ports = None, None, {}
    unit = re.search(r"^Unit\s+Power\s+Nominal Power", text, re.M)
    if unit:
        for line in text[unit.start():].splitlines()[1:]:
            if re.fullmatch(r"[\s-]+", line) or not line.strip():
                continue
            f = re.split(r"\s{2,}", line.strip())
            if len(f) >= 3 and f[0].isdigit():
                watts = re.match(r"(\d+(?:\.\d+)?)\s*Watts", f[2])
                if watts:
                    nominal = float(watts[1])
                if len(f) >= 4:
                    watts = re.match(r"(\d+(?:\.\d+)?)\s*Watts", f[3])
                    if watts:
                        consumed = float(watts[1])
                break
    head = re.search(r"^\s*Port\s+Powered Device\s+State\s+Status\s+Priority\s+Class\s*$", text, re.M)
    if head:
        # The places of the columns, in the heading line itself: the match above starts at the blank lines
        # before it, which would move every place.
        line = next(l for l in text.splitlines() if l.strip().startswith("Port") and "Powered Device" in l)
        starts = _column_starts(line, ("Port", "Powered Device", "State", "Status", "Priority", "Class"))
        for row in _rows(text, head.end()):
            cells = _cells(row, starts)
            if len(cells) < 5:
                continue
            number = port_number(cells[0])
            if number is None:
                continue
            device, state, status, priority, klass = cells[1], cells[2], cells[3], cells[4], cells[5] if len(cells) > 5 else ""
            ports[number] = {
                "enabled": state.lower() == "auto",
                "powered": status.lower() == "on",
                "priority": priority.lower(),
                "class": klass.lower() if klass else "",
                "device": device,
            }
    if not ports and nominal is None:
        raise SwitchError("show power inline: nothing in the answer")
    return ports, nominal, consumed


def _column_starts(line, names):
    """Where each named column of a heading starts."""
    out = []
    for name in names:
        m = re.search(re.escape(name), line)
        if m:
            out.append(m.start())
    return out


def poe_port(text):
    """What `show power inline gigabitethernet N` says of one port: its power limit and its counters.

    The measured output:

        Port Status:               Port is on - valid capacitor/resistor detected
        Overload Counter:          0
        Absent Counter:            9

    The Power limit is in the "Time range" block above it ("Power limit: 30.0  W"). The switch does not report the
    power the port draws in watts, nor the voltage and the current: this firmware has no `show power inline
    consumption` (the command is not in its CLI).
    """
    out = {"limit": None, "status": None, "counters": {}}
    m = re.search(r"^Power limit:\s*(\d+(?:\.\d+)?)\s*W", text, re.M)
    if m:
        out["limit"] = m[1]
    m = re.search(r"^Port Status:\s*(.+)$", text, re.M)
    if m:
        out["status"] = m[1].strip()
    for label in ("Overload Counter", "Short Counter", "Denied Counter", "Absent Counter",
                  "Invalid Signature Counter"):
        m = re.search(rf"^{re.escape(label)}:\s*(\d+)", text, re.M)
        if m:
            out["counters"][label.lower().replace(" counter", "").replace(" ", "_")] = int(m[1])
    return out


# --- show system, show version, show inventory, show cpu utilization ----------------------------------------------

def uptime(text):
    """The switch's uptime in seconds from `show system`, or None.

    The measured line reads "System Up Time (days,hour:min:sec):       277,16:26:57": the days, then the hours,
    the minutes and the seconds.
    """
    m = re.search(r"System Up Time[^)]*\):\s*(\d+),(\d+):(\d+):(\d+)", text)
    if m:
        days, hours, minutes, seconds = (int(m[1]), int(m[2]), int(m[3]), int(m[4]))
    else:
        m = re.search(r"uptime is (?:(\d+)\s*days?,?\s*)?(\d+):(\d+):(\d+)", text, re.I)
        if not m:
            return None
        days, hours, minutes, seconds = (int(m[1] or 0), int(m[2]), int(m[3]), int(m[4]))
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    return total or None


def system(text):
    """What `show system` says of the switch: its description, its name, its MAC address and its uptime.

    The measured output:

        System Description:                       SG300-10PP 10-Port Gigabit PoE+ Managed Switch
        System Up Time (days,hour:min:sec):       277,16:26:57
        System Name:                              switch000007
        System MAC Address:                       02:00:00:00:00:07
    """
    out = {}
    for label, key in (("System Description", "description"), ("System Name", "name"),
                       ("System MAC Address", "mac"), ("System Object ID", "object_id")):
        m = re.search(rf"^{re.escape(label)}:\s*(\S.*?)\s*$", text, re.M)
        if m:
            out[key] = m[1].strip()
    seconds = uptime(text)
    if seconds:
        out["uptime"] = seconds
    return out


def chassis_mac(text):
    """The MAC the switch gives its neighbours over LLDP, in lower case: the `System MAC Address` of `show system`.

    None when the answer has none, or one that is not six bytes: the controller is never given a made-up MAC.
    """
    m = re.search(r"^System MAC Address:\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s*$", text, re.M)
    return m[1].lower() if m else None


def version(text):
    """The switch's software and hardware versions from `show version`.

    The measured output:

        SW version    1.4.11.4 ( date  02-Dec-2019 time  00:24:26 )
        Boot version    1.3.5.06 ( date  21-Jul-2013 time  15:12:10 )
        HW version    V01
    """
    out = {}
    m = re.search(r"^SW version\s+(\S+)", text, re.M)
    if m:
        out["version"] = m[1]
    m = re.search(r"^Boot version\s+(\S+)", text, re.M)
    if m:
        out["boot_version"] = m[1]
    m = re.search(r"^HW version\s+(\S+)", text, re.M)
    if m:
        out["hw_version"] = m[1]
    m = re.search(r"^SW version\s+\S+\s*\(\s*date\s+(\S+)", text, re.M)
    if m:
        out["built"] = m[1]
    return out


def inventory(text):
    """The switch's model and serial from `show inventory`.

    The measured output:

        NAME: "1"   DESCR: "SG300-10PP 10-Port Gigabit PoE+ Managed Switch"
        PID: SG300-10PP-K9   VID: V01   SN: <SERIAL>
    """
    out = {}
    m = re.search(r"^PID:\s*(\S+)", text, re.M)
    if m:
        out["pid"] = m[1]
    m = re.search(r"\bVID:\s*(\S+)", text)
    if m:
        out["vid"] = m[1]
    m = re.search(r"\bSN:\s*(\S+)", text)
    if m:
        out["serial"] = m[1]
    m = re.search(r"DESCR:\s*\"([^\"]*)\"", text)
    if m:
        out["description"] = m[1]
    return out


def cpu_utilization(text):
    """The switch's CPU load in percent from `show cpu utilization`.

    The measured output:

        CPU utilization
        ---------------
        five seconds: 53%; one minute: 35%; five minutes: 8%
    """
    m = re.search(r"five seconds:\s*(\d+)%", text)
    if not m:
        return None
    return int(m[1])


# --- show spanning-tree -----------------------------------------------------------------------------------------

# The states a port can be in, as the 300 series names them, and the UniFi names.
STP_STATES = {"frw": "forwarding", "forwarding": "forwarding", "lrn": "learning", "learning": "learning",
              "blk": "discarding", "discarding": "discarding", "dsbl": "disabled", "disabled": "disabled"}
# The roles, as UniFi names them.
STP_ROLES = {"desg": "designated", "root": "root", "alt": "alternate", "backup": "backup", "master": "master",
             "dsbl": "disabled", "disb": "disabled"}


def spanning_tree(text):
    """The switch's spanning tree: its mode, its root and each port's state.

    The measured output of `show spanning-tree`:

        Spanning tree enabled mode RSTP
          Root ID    Priority    32768
                     Address     02:00:00:00:00:07
                     This switch is the root
        Interfaces
          Name     State   Prio.Nbr    Cost    Sts   Role PortFast       Type
        --------- -------- --------- -------- ------ ---- -------- -----------------
           gi1    enabled   128.49   2000000   Dsbl  Dsbl    No            -
           gi2    enabled   128.50    20000    Frw   Desg   Yes       P2P (RSTP)

    The columns are: Name, State (enabled/disabled), Prio.Nbr, Cost, Sts (the port's STP state), Role, PortFast,
    Type. The root's address and priority are in the block above the table.
    """
    out = {"mode": None, "root_mac": None, "root_priority": None, "is_root": False, "ports": {}}
    m = re.search(r"Spanning tree enabled mode (\S+)", text)
    if m:
        out["mode"] = m[1].lower()
    m = re.search(r"Address\s+([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})", text)
    if m:
        out["root_mac"] = m[1].lower()
    m = re.search(r"Root ID\s+Priority\s+(\d+)", text)
    if m:
        out["root_priority"] = int(m[1])
    out["is_root"] = "This switch is the root" in text
    head = re.search(r"^\s*Name\s+State\s+Prio\.Nbr\s+Cost\s+Sts\s+Role\s+PortFast", text, re.M)
    if not head:
        return out
    for line in _rows(text, head.end()):
        f = line.split()
        if len(f) < 7:
            continue
        number = port_number(f[0])
        if number is None:
            continue
        out["ports"][number] = {
            "enabled": f[1].lower() == "enabled",
            "state": STP_STATES.get(f[4].lower(), "discarding"),
            "role": STP_ROLES.get(f[5].lower(), f[5].lower()),
            "cost": int(f[3]) if f[3].isdigit() else 0,
            "edge": f[6].lower() == "yes",
        }
    return out


def spanning_tree_detail(text):
    """Each port's spanning-tree settings from `show spanning-tree detail`: {port number: {...}}.

    The measured block of a port:

        Port gi2 enabled
        State: forwarding                              Role: designated
        Port id: 128.50                                Port cost: 20000
        Type: P2P (configured:Auto  ) RSTP             Port Fast: Yes (configured:Auto)
        Guard root: Disabled                           BPDU guard: Disabled

    `portfast` is what the port runs now (True or False) and `configured` is what it is set to: "auto" (as on
    every recorded port), "enabled" or "disabled". Only "Auto" was seen on the switch; the words for the other two
    are read as "Yes"/"Enable" and "No"/"Disable", and anything else is None, which is not a difference the
    agent can confirm (a push that depends on it is not confirmed, and is taken back).
    `bpduguard` is True, False, or None when the line is missing.
    """
    out = {}
    for block in re.split(r"(?m)^Port\s+(?=\S+\s+(?:enabled|disabled)\b)", text)[1:]:
        number = port_number(block.split()[0])
        if number is None:
            continue
        entry = {"enabled": bool(re.match(r"\S+\s+enabled\b", block))}
        m = re.search(r"State:\s*(\S+)\s+Role:\s*(\S+)", block)
        if m:
            entry["state"] = {"blocking": "discarding", **STP_STATES}.get(m[1].lower(), "discarding")
            entry["role"] = {"designated": "designated", "alternate": "alternate", **STP_ROLES}.get(m[2].lower(), m[2].lower())
        m = re.search(r"Port cost:\s*(\d+)", block)
        entry["cost"] = int(m[1]) if m else 0
        m = re.search(r"Port Fast:\s*(\w+)(?:\s*\(configured:\s*(\w+)\s*\))?", block)
        if m:
            entry["portfast"] = m[1].lower() in ("yes", "enabled")
            word = (m[2] or "").lower()
            entry["configured"] = {"auto": "auto", "yes": "enabled", "enable": "enabled", "enabled": "enabled",
                                   "no": "disabled", "disable": "disabled", "disabled": "disabled"}.get(word)
        m = re.search(r"BPDU guard:\s*(\w+)", block)
        if m:
            entry["bpduguard"] = {"enabled": True, "enable": True, "disabled": False, "disable": False}.get(m[1].lower())
        out[number] = entry
    return out


# --- show errdisable interfaces, show storm-control, show port security -------------------------------------------

def errdisable(text):
    """The ports the switch has disabled itself, and why.

    The measured output of `show errdisable interfaces` is an empty table: no port is disabled. The table's
    columns are Interface and Reason.
    """
    out = {}
    head = re.search(r"^\s*Interface\s+Reason\s*$", text, re.M)
    if not head:
        return out
    for line in _rows(text, head.end()):
        f = line.split()
        if len(f) < 2:
            continue
        number = port_number(f[0])
        if number is None:
            continue
        out[number] = " ".join(f[1:])
    return out


def storm_control(text):
    """{port number: the storm control of the port} from `show storm-control`.

    The measured output's columns are: Port, State, Admin Rate, Oper Rate [Kbits/Sec], Included (the traffic the
    limit is on). One rate belongs to the whole port, and a port with storm control off shows the state "Disabled"
    with the rate at its default (100000). "BC" is broadcast; "MC" is read as multicast, which was not seen on the
    switch: an Included word that is not known leaves `kinds` at None, and what the agent cannot read it cannot
    confirm.
    """
    out = {}
    head = re.search(r"^\s*Port\s+State\s+Admin Rate\s+Oper Rate", text, re.M)
    if not head:
        return out
    words = {"bc": "broadcast", "broadcast": "broadcast", "mc": "multicast", "multicast": "multicast"}
    for line in _rows(text, head.end()):
        f = line.split()
        if len(f) < 4:
            continue
        number = port_number(f[0])
        if number is None:
            continue
        included = " ".join(f[4:])
        named = [w for w in re.split(r"[\s,/+]+", included.lower()) if w]
        kinds = frozenset(words[w] for w in named) if named and all(w in words for w in named) else None
        out[number] = {"state": f[1].lower(), "enabled": f[1].lower() == "enabled",
                        "admin_rate": int(f[2]) if f[2].isdigit() else 0,
                        "oper_rate": int(f[3]) if f[3].isdigit() else 0,
                        "included": included, "kinds": kinds}
    return out


def port_security(text):
    """{port number: the port security of the port} from `show port security`.

    The measured output's columns are: Port, status, Learning, Action, Maximum, Trap, Frequency. A port with
    port security off says "Disabled" in the status column.
    """
    out = {}
    head = re.search(r"^\s*Port\s+status\s+Learning\s+Action\s+Maximum", text, re.M)
    if not head:
        return out
    for line in _rows(text, head.end()):
        f = line.split()
        if len(f) < 4:
            continue
        number = port_number(f[0])
        if number is None:
            continue
        out[number] = {"status": f[1].lower(), "learning": f[2].lower(), "action": f[3].lower(),
                        "maximum": int(f[4]) if len(f) > 4 and f[4].isdigit() else 0}
    return out


def port_channels(text):
    """{channel number: the ports in it} from `show interfaces port-channel`.

    The measured output's columns are: Channel and Ports. A channel with no port in it has an empty cell.
    """
    out = {}
    head = re.search(r"^\s*Channel\s+Ports\s*$", text, re.M)
    if not head:
        return out
    for line in _rows(text, head.end()):
        f = line.split()
        if len(f) < 1:
            continue
        m = re.fullmatch(r"Po(\d+)", f[0])
        if not m:
            continue
        out[int(m[1])] = _port_list(",".join(f[1:]))
    return out


# --- show running-config -----------------------------------------------------------------------------------------

class RunningConfig:
    """What `show running-config` says of the switch: its VLANs and its ports."""

    def __init__(self):
        self.vlans = {}         # {VLAN id: its name}
        self.ports = {}         # {port number: {mode, native, tagged, untagged, name, shutdown, ...}}
        self.management = []    # [(VLAN id, the address on it)]
        self.gateway = None
        self.stp = None         # the spanning tree's mode, when the config names one
        self.priority = None    # the bridge priority
        self.poe_limit = {}     # {port number: the power limit in mW}
        self.poe_priority = {}  # {port number: the priority}
        self.poe_enabled = {}   # {port number: whether the port may supply power}


def running_config(text):
    """The switch's own configuration, read from `show running-config`.

    The measured output (an SG300-10PP on firmware 1.4.11.4) writes its VLANs as a "vlan database" block that
    only lists the ids, and gives every VLAN its own "interface vlan N" block with the name and the address:

        vlan database
        vlan 10,20,30,40
        exit
        ...
        interface vlan 1
         ip address 192.0.2.10 255.255.255.224
         no ip address dhcp
        !
        interface vlan 10
         name Private
        !
        interface gigabitethernet1
         switchport trunk allowed vlan add 20,30,40
         no cdp log mismatch native
        !

    A port's block says the mode ("switchport mode trunk"), the VLANs it carries
    ("switchport trunk allowed vlan add 20,30,40"), the untagged one ("switchport trunk native vlan 10"), its
    description and whether it is shut. A port with no mode line is a trunk: that is what a 300 series switch does
    with a port that is in no VLAN and has no mode line.
    """
    out = RunningConfig()
    lines = text.splitlines()
    i, in_vlan_db = 0, False
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if re.match(r"^vlan database\s*$", stripped, re.I):
            in_vlan_db = True
            i += 1
            continue
        if in_vlan_db:
            if re.match(r"^(exit|!)\s*$", stripped, re.I):
                in_vlan_db = False
                i += 1
                continue
            m = re.match(r"^vlan\s+([0-9,]+)\s*$", stripped, re.I)
            if m:
                for vid in m[1].split(","):
                    if vid.strip().isdigit():
                        out.vlans.setdefault(int(vid.strip()), "")
                i += 1
                continue
            i += 1
            continue
        m = re.match(r"^interface\s+gigabitethernet\s*(\d+)\s*$", stripped, re.I)
        if m:
            number = int(m[1])
            entry = out.ports.setdefault(number, {"mode": "trunk", "native": None, "tagged": set(),
                                                   "untagged": set(), "name": None, "shutdown": False,
                                                   "portfast": None, "guard_root": False})
            i += 1
            while i < len(lines):
                sub = lines[i].strip()
                i += 1
                if not sub or sub in ("exit", "!"):
                    break
                _port_line(entry, sub)
            continue
        m = re.match(r"^interface\s+vlan\s+(\d+)\s*$", stripped, re.I)
        if m:
            vid = int(m[1])
            out.vlans.setdefault(vid, "")
            i += 1
            while i < len(lines):
                sub = lines[i].strip()
                i += 1
                if not sub or sub in ("exit", "!"):
                    break
                m = re.search(r"ip address\s+(\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)", sub)
                if m:
                    out.management.append((vid, m[1]))
                m = re.match(r"^name\s+(.*)$", sub, re.I)
                if m:
                    out.vlans[vid] = m[1].strip().strip('"')
            continue
        m = re.match(r"^ip default-gateway\s+(\d+\.\d+\.\d+\.\d+)", stripped, re.I)
        if m:
            out.gateway = m[1]
        m = re.match(r"^spanning-tree\s+mode\s+(\w+)", stripped, re.I)
        if m:
            out.stp = m[1].lower()
        m = re.match(r"^spanning-tree\s+priority\s+(\d+)", stripped, re.I)
        if m:
            out.priority = int(m[1])
        i += 1
    return out


def _port_line(entry, line):
    """One line of a port's block in the running config."""
    m = re.match(r'^description\s+(.*)$', line, re.I)
    if m:
        entry["name"] = m[1].strip().strip('"') or None
        return
    m = re.match(r"^switchport mode (\w+)", line, re.I)
    if m:
        entry["mode"] = m[1].lower()
        return
    m = re.match(r"^switchport trunk native vlan (\d+)", line, re.I)
    if m:
        entry["native"] = int(m[1])
        return
    m = re.match(r"^switchport access vlan (\d+)", line, re.I)
    if m:
        entry["native"] = int(m[1])
        entry["mode"] = "access"
        entry["untagged"] = {int(m[1])}
        return
    m = re.match(r"^switchport (trunk|general) allowed vlan (add|remove) ([0-9,-]+)(\s+(tagged|untagged))?$", line, re.I)
    if m:
        kind, action, vlist, _, how = m.groups()
        vids = _vlan_list(vlist)
        if kind.lower() == "trunk":
            target = entry["tagged"]
            if action.lower() == "remove":
                target -= vids
            else:
                target |= vids
        else:
            if action.lower() == "remove":
                entry["tagged"] -= vids
                entry["untagged"] -= vids
            elif (how or "tagged").lower() == "untagged":
                entry["untagged"] |= vids
                entry["tagged"] -= vids
            else:
                entry["tagged"] |= vids
                entry["untagged"] -= vids
        return
    m = re.match(r"^power inline limit (\d+)", line, re.I)
    if m:
        entry["poe_limit"] = int(m[1])
        return
    m = re.match(r"^power inline priority (\w+)", line, re.I)
    if m:
        entry["poe_priority"] = m[1].lower()
        return
    if re.match(r"^power inline auto$", line, re.I):
        entry["poe"] = True
        return
    if re.match(r"^power inline never$", line, re.I):
        entry["poe"] = False
        return
    if re.match(r"^no power inline$", line, re.I):
        entry["poe"] = None
        return
    if re.match(r"^shutdown$", line, re.I):
        entry["shutdown"] = True
        return
    if re.match(r"^no shutdown$", line, re.I):
        entry["shutdown"] = False
        return
    if re.match(r"^spanning-tree portfast auto", line, re.I):
        entry["portfast"] = None          # the default: the switch decides
        return
    if re.match(r"^spanning-tree portfast", line, re.I):
        entry["portfast"] = True
        return
    if re.match(r"^no spanning-tree portfast", line, re.I):
        entry["portfast"] = False
        return
    m = re.match(r"^spanning-tree bpduguard (enable|disable)", line, re.I)
    if m:
        entry["bpduguard"] = m[1].lower() == "enable"
        return
    if re.match(r"^spanning-tree guard root", line, re.I):
        entry["guard_root"] = True
        return
    if re.match(r"^spanning-tree disable", line, re.I):
        entry["stp"] = False
        return
    m = re.match(r"^channel-group (\d+) mode", line, re.I)
    if m:
        entry["lag"] = int(m[1])
        return


def _vlan_list(text):
    """The VLAN numbers of a list like "20,30-40"."""
    out = set()
    for part in text.split(","):
        part = part.strip()
        m = re.fullmatch(r"(\d{1,4})(?:-(\d{1,4}))?", part)
        if not m:
            continue
        lo, hi = int(m[1]), int(m[2] or m[1])
        out.update(range(lo, hi + 1))
    return out


# --- the commands to tell the switch --------------------------------------------------------------------------------

def config_port(name, settings):
    """The commands that put one port the way `settings` says.

    `settings` is a dict with the keys "mode" ("access", "trunk" or "general"), "native" (the untagged VLAN),
    "tagged" (the VLANs it sends tagged), "untagged" (the VLANs it sends untagged, for a general port), "name" (the
    description) and "shutdown" (True when the port is to be shut).

    A port that carries a VLAN it is no longer to carry is told to let it go: the switch keeps a VLAN on a trunk
    until it is removed, so a change that only adds would never be confirmed.
    """
    out = [f"interface {name}"]
    mode = settings.get("mode", "trunk")
    if mode != "trunk":
        out.append(f"switchport mode {mode}")
    native = settings.get("native")
    if native is not None and mode in ("trunk", "general"):
        out.append(f"switchport trunk native vlan {native}")
    tagged = sorted(settings.get("tagged") or ())
    untagged = sorted(settings.get("untagged") or ())
    if mode == "general":
        for vid in untagged:
            out.append(f"switchport general allowed vlan add {vid} untagged")
        for vid in tagged:
            out.append(f"switchport general allowed vlan add {vid} tagged")
    elif mode == "trunk":
        # The VLANs the port is to carry that it still carries, and the ones it is to let go of.
        gone = sorted(set(settings.get("current") or ()) - set(tagged) - ({native} if native is not None else set()))
        if gone:
            out.append(f"switchport trunk allowed vlan remove {_vlan_text(gone)}")
        if tagged:
            out.append(f"switchport trunk allowed vlan add {_vlan_text(tagged)}")
    if settings.get("name") is not None:
        out.append(f'description "{settings["name"]}"')
    out.append("shutdown" if settings.get("shutdown") else "no shutdown")
    out.append("exit")
    return out


def _vlan_text(vids):
    """A list of VLAN numbers as the switch writes it: "20,30-40"."""
    out, start, last = [], None, None
    for vid in sorted(vids):
        if start is None:
            start = last = vid
            continue
        if vid == last + 1:
            last = vid
            continue
        out.append(str(start) if start == last else f"{start}-{last}")
        start = last = vid
    if start is not None:
        out.append(str(start) if start == last else f"{start}-{last}")
    return ",".join(out)


def config_vlan(vid, name=None):
    """The commands that create a VLAN and give it its name."""
    out = ["vlan database", f"vlan {vid}"]
    if name:
        out.append(f'name "{name}"')
    out.append("exit")
    return out


def config_poe(number, enabled=None, priority=None, limit=None):
    """The commands that set one port's PoE.

    `enabled` is True (the port may supply power) or False (it may not), `priority` is "critical", "high" or "low",
    and `limit` is the port's power limit in mW.
    """
    out = [f"interface {port_name(number)}"]
    if enabled is True:
        out.append("power inline auto")
    elif enabled is False:
        out.append("power inline never")
    if priority:
        out.append(f"power inline priority {priority}")
    if limit is not None:
        out.append(f"power inline limit {int(limit)}")
    out.append("exit")
    return out


def config_stp(priority=None, mode=None):
    """The commands that set the switch's spanning tree."""
    out = []
    if mode:
        out.append(f"spanning-tree mode {mode}")
    if priority is not None:
        out.append(f"spanning-tree priority {int(priority)}")
    return out


def config_stp_port(edge="auto", guard=None, stp=True):
    """The commands that set one port's spanning-tree settings.

    `edge` is "enabled" (the port is an edge port: `spanning-tree portfast`), "disabled" (`no spanning-tree
    portfast`) or "auto" (`spanning-tree portfast auto`, the switch's own delay of 3 seconds). `guard` is True
    (BPDU guard on) or False (off). `stp` is False when the port takes no part in spanning tree at all
    (`spanning-tree disable`).

    The syntax is from Cisco's "300 Series Command Line Interface Guide" (releases 1.2.5, 1.3.5 and 1.4):
    `spanning-tree portfast [auto]`, `spanning-tree bpduguard {enable|disable}`, `spanning-tree guard root`.
    It is ASSUMED-SYNTAX on firmware 1.4.11.4: see tests/fixtures/sg300/syntax.json.
    """
    out = []
    if stp is False:
        out.append("spanning-tree disable")
    if edge == "enabled":
        out.append("spanning-tree portfast")
    elif edge == "disabled":
        out.append("no spanning-tree portfast")
    else:
        out.append("spanning-tree portfast auto")
    if guard is True:
        out.append("spanning-tree bpduguard enable")
    elif guard is False:
        out.append("spanning-tree bpduguard disable")
    return out


def config_link(speed=None, duplex=None, autoneg=None):
    """The commands that set one port's speed and duplex.

    `speed` is 10, 100 or 1000 (Mbit/s), `duplex` is True (full) or False (half), and `autoneg` is True
    (`negotiation`, the switch's default) or False (`no negotiation`).

    The syntax is from Cisco's "300 Series Command Line Interface Guide": `speed {10|100|1000}`,
    `duplex {half|full}`, `negotiation`. It is ASSUMED-SYNTAX on firmware 1.4.11.4.
    """
    out = []
    if autoneg is True:
        out.append("negotiation")
    elif autoneg is False:
        out.append("no negotiation")
    if speed is not None:
        out.append(f"speed {int(speed)}")
    if duplex is not None:
        out.append(f"duplex {'full' if duplex else 'half'}")
    return out


def config_storm_control(rules):
    """The commands that set one port's storm control.

    `rules` is ((kind, kbps), ...): kind is "broadcast" or "multicast" and kbps is the rate of the port, in
    kbit/s. The 300 series has one rate for the whole port: `storm-control broadcast` turns the limit on,
    `level kbps N` sets it, and `storm-control include-multicast` adds the multicast traffic to what it counts. An
    empty sequence turns the limit off.

    The syntax is from Cisco's "300 Series Command Line Interface Guide" (`storm-control broadcast enable`,
    `storm-control broadcast level {level | kbps kbps}`, `storm-control include-multicast`). It is ASSUMED-SYNTAX
    on firmware 1.4.11.4: the switch refuses a word it does not know, and the push stops there.
    """
    if not rules:
        return ["no storm-control broadcast enable", "no storm-control include-multicast"]
    kinds = {kind for kind, _ in rules}
    rate = min(int(kbps) for _, kbps in rules)
    return ["storm-control broadcast enable", f"storm-control broadcast level kbps {rate}",
            "storm-control include-multicast" if "multicast" in kinds else "no storm-control include-multicast"]


def config_protected(protected=True):
    """The commands that isolate a port from the other protected ports (the 300 series' port isolation).

    `switchport protected-port` isolates the port's unicast, multicast and broadcast traffic at layer 2 from
    the other protected ports. `show interfaces protected-ports` says which ports are protected.

    The syntax is from Cisco's "300 Series Command Line Interface Guide" (section "switchport protected-port").
    It is ASSUMED-SYNTAX on firmware 1.4.11.4.
    """
    return ["switchport protected-port"] if protected else ["no switchport protected-port"]


def config_lag(number, mode="on"):
    """The commands that put a port in a port-channel, and the command that takes it out.

    `channel-group <n> mode {on|auto}` puts the port in the channel: "on" is a static aggregation, "auto" is
    LACP. `no channel-group` takes it out.

    The syntax is from Cisco's "300 Series Command Line Interface Guide" (section "channel-group"). It is
    ASSUMED-SYNTAX on firmware 1.4.11.4.
    """
    if number is None:
        return ["no channel-group"]
    return [f"channel-group {int(number)} mode {mode}"]


def config_jumbo(enabled=True):
    """The commands that turn jumbo frames on for the whole switch.

    `port jumbo-frame` is a global command on the 300 series and it takes effect only after the switch is
    reset, so the agent does not send it on a switch in service: the change would not be confirmed by a
    read-back, and the reset would take the network down. It is offered as a plan only.

    The syntax is from Cisco's "300 Series Command Line Interface Guide" (section "port jumbo-frame"). It is
    ASSUMED-SYNTAX on firmware 1.4.11.4.
    """
    return ["port jumbo-frame"] if enabled else ["no port jumbo-frame"]


def config_vlan_delete(vid):
    """The commands that delete a VLAN.

    The 300 series deletes a VLAN in the VLAN database mode: `vlan database`, `no vlan N`, `exit`. VLAN 1
    exists by default and the switch refuses to delete it.

    The syntax is from Cisco's "300 Series Command Line Interface Guide" (section "vlan"). It is
    ASSUMED-SYNTAX on firmware 1.4.11.4.
    """
    return ["vlan database", f"no vlan {int(vid)}", "exit"]


def config_general_port(name, settings):
    """The commands that put a general-mode port the way `settings` says.

    A general port is the 300 series' full 802.1q port: it carries VLANs tagged and untagged, and its PVID is
    the VLAN that untagged frames belong to.

    `settings` is a dict with the keys "native" (the PVID), "tagged" (the VLANs it sends tagged), "untagged"
    (the VLANs it sends untagged), "name" (the description) and "shutdown" (True when the port is to be shut).

    The syntax is from Cisco's "300 Series Command Line Interface Guide" (sections "switchport general
    allowed vlan" and "switchport general pvid"). It is ASSUMED-SYNTAX on firmware 1.4.11.4.
    """
    out = [f"interface {name}", "switchport mode general"]
    native = settings.get("native")
    if native is not None:
        out.append(f"switchport general pvid {int(native)}")
    for vid in sorted(settings.get("untagged") or ()):
        out.append(f"switchport general allowed vlan add {int(vid)} untagged")
    for vid in sorted(settings.get("tagged") or ()):
        out.append(f"switchport general allowed vlan add {int(vid)} tagged")
    if settings.get("name") is not None:
        out.append(f'description "{settings["name"]}"')
    out.append("shutdown" if settings.get("shutdown") else "no shutdown")
    out.append("exit")
    return out


def config_access_port(name, settings):
    """The commands that put an access-mode port the way `settings` says.

    An access port carries one VLAN, untagged: `switchport mode access` and `switchport access vlan N`.

    `settings` is a dict with the keys "native" (the VLAN), "name" (the description) and "shutdown".

    The syntax is from Cisco's "300 Series Command Line Interface Guide" (sections "switchport mode" and
    "switchport access vlan"). It is ASSUMED-SYNTAX on firmware 1.4.11.4: the capture of 2026-12-24 holds no
    access-mode port (all ten of that switch's ports are trunks), so the command was not measured on it.
    """
    out = [f"interface {name}", "switchport mode access"]
    native = settings.get("native")
    if native is not None:
        out.append(f"switchport access vlan {int(native)}")
    if settings.get("name") is not None:
        out.append(f'description "{settings["name"]}"')
    out.append("shutdown" if settings.get("shutdown") else "no shutdown")
    out.append("exit")
    return out


def config_save():
    """The command that saves the running config to the startup config.

    The 300 series has `write memory` (it prints "Overwrite file [startup-config] ?[Yes/press any key for no]"
    and waits for the answer) and `copy running-config startup-config` (which asks for the destination file
    name and whether to overwrite it). The agent uses `copy running-config startup-config` and answers the
    switch's own question, because the answer is the same shape on every firmware of this family.

    Cisco's "300 Series Command Line Interface Guide" (sections "copy" and "write") documents both. On
    firmware 1.4.11.4 the `write memory` form is ASSUMED-SYNTAX.
    """
    return ["copy running-config startup-config"]


def config_undo():
    """The command that puts the startup config back into the running config.

    This is the revert point: the startup config is what the switch boots from, so a change that was not
    confirmed is undone by loading it again. Cisco's "300 Series Command Line Interface Guide" (section "copy")
    documents it.
    """
    return ["copy startup-config running-config"]


def config_reload(minutes=5):
    """The commands that arm the watchdog: the switch reloads itself in `minutes` if nothing cancels it.

    `reload in <mmm>` schedules a reload of the software; `reload cancel` takes it back. The switch asks
    "Do you want to continue? (y/n) [Y]" and the agent answers "y".

    Cisco's "300 Series Command Line Interface Guide" (release 1.3.5 and later, section "reload") documents
    `reload [[in [hhh:mm|mmm] | at hh:mm [day month]] | cancel]`. PROVEN-IN-LAB on firmware 1.4.11.4 (2026-12-30): the
    help lists `at`, `cancel` and `in`, `in` takes `<1-999>` minutes, and the question is `Do you want to continue ?
    (Y/N)[N]`: see docs/sg300.md, "The watchdog on the real switch", and tests/fixtures/sg300/help/.
    """
    return [f"reload in {int(minutes)}"]


def config_reload_cancel():
    """The command that disarms the watchdog."""
    return ["reload cancel"]


def config_clear_counters(number=None):
    """The command that zeroes the counters of one port, or of every port.

    `clear counters` zeroes the counters of every interface; `clear counters gigabitethernet N` zeroes the
    counters of that one. The 300 series asks for a confirmation ("[confirm]") before it does it, which the
    agent answers.

    Cisco's "300 Series Command Line Interface Guide" (section "clear counters") documents both forms. On
    firmware 1.4.11.4 it is ASSUMED-SYNTAX: the command was not measured on it.
    """
    if number is None:
        return ["clear counters"]
    return [f"clear counters {port_name(number, long=True)}"]

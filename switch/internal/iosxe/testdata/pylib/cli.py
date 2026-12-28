"""Stands in for the cli module of Guest Shell's Python, and for the switch behind it, in the tests. The switch is the
running config in $IOS_DIR/running.txt, its VLANs in vlans.json; saving copies it to startup.txt. $IOS_DIR/faults.json
makes it misbehave: "refuse", "ignore" (regular expressions for lines that fail, or that seem to work) or "die"."""
import collections
import json
import os
import re
import sys

DIR = os.environ["IOS_DIR"]
ConfigResult = collections.namedtuple("ConfigResult", "success command line output notes")
DEFAULTS = ("switchport access vlan 1", "switchport trunk native vlan 1", "switchport trunk allowed vlan 1-4094")


if sys.version_info[0] > 2:  # bytes in and out as they are, as Python 2.7 has them
    import functools
    open = functools.partial(open, encoding="latin-1")
    sys.stdout.reconfigure(encoding="latin-1")


def path(name):
    return os.path.join(DIR, name)


def load(name, default):
    if not os.path.exists(path(name)):
        return default
    with open(path(name)) as fh:
        return json.load(fh)


def sections():
    out = collections.OrderedDict()
    name = ""
    with open(path("running.txt")) as fh:
        for line in fh.read().splitlines():
            if line.startswith(" ") and name:
                out[name].append(line.strip())
            elif line and line != "!":
                name = line
                out[name] = []
    return out


def store(secs, vlans):
    with open(path("running.txt"), "w") as fh:
        for name, lines in secs.items():
            fh.write(name + "\n" + "".join(" %s\n" % l for l in lines) + "!\n")
    with open(path("vlans.json"), "w") as fh:
        json.dump(sorted(vlans), fh)


def start(line):
    """What a line replaces: the same setting with another value."""
    m = re.match(r"switchport (access vlan|trunk native vlan|trunk allowed vlan|mode|nonegotiate)|description|shutdown", line)
    return m.group(0) if m else None


def configure(lines):
    faults = load("faults.json", {})
    secs, vlans, current, out = sections(), set(load("vlans.json", [1])), None, []
    if faults.get("die") == "before":
        raise RuntimeError("the switch did not answer")
    for n, line in enumerate(lines, 1):
        with open(path("sent.txt"), "a") as fh:
            fh.write(line + "\n")
        said = ""
        no, bare = line.startswith("no "), line[3:] if line.startswith("no ") else line
        if faults.get("refuse") and re.search(faults["refuse"], line):
            said = "% Command rejected"
        elif faults.get("ignore") and re.search(faults["ignore"], line):
            pass
        elif line.startswith("interface "):
            current = line if line in secs else None
            said = "" if current else "% Invalid interface"
        elif bare.startswith("vlan "):
            current, v = None, int(bare.split()[1])
            (vlans.discard if no else vlans.add)(v)
        elif line in ("exit", "end"):
            current = None
        elif current and start(bare):
            have = secs[current]
            if line == "switchport nonegotiate" and not any(x in have for x in ("switchport mode access", "switchport mode trunk")):
                said = "% Command rejected: Conflict between 'nonegotiate' and 'dynamic' status."
            elif bare.startswith("switchport trunk allowed vlan add "):
                have.append(bare)
            else:
                have[:] = [x for x in have if start(x) != start(bare)]
                if not no and line not in DEFAULTS:
                    have.append(line)
        else:
            said = "% Invalid input detected at '^' marker."
        out.append(ConfigResult(not said, line, n, said, None))
    store(secs, vlans)
    if faults.get("die") == "after":
        raise RuntimeError("the switch did not answer")
    return out


def execute(command):
    if command != "write memory":
        raise ValueError(command)
    if load("faults.json", {}).get("save"):
        return "% Error opening nvram"
    with open(path("running.txt")) as src, open(path("startup.txt"), "w") as dst:
        dst.write(src.read())
    return "Building configuration...\n[OK]"


def show(command):
    if command == "show running-config":
        with open(path("running.txt")) as fh:
            return "Building configuration...\n\n" + fh.read() + "end\n"
    rows = ["%-4d VLAN%04d                         active    " % (v, v) for v in load("vlans.json", [1])]
    return "\nVLAN Name                             Status    Ports\n---- -------------------------------- --------- ----\n" + \
        "\n".join(rows) + "\n1002 fddi-default                     act/unsup \n1005 trnet-default                    act/unsup \n"


if __name__ == "__main__":
    print(show(sys.argv[1]))

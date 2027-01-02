"""What the agent finds out about its switch by itself, before it starts (docs/setup.md, "What dragoman finds itself").

Runs only when DEVICE_MAC (or RouterOS's ROUTEROS_PORTS) is not set, and never replaces a setting that is. The answers are kept in STATE_DIR/device.json
and used at every later start: worked out again, a port added to the bridge would move the numbers of the ones after it, and
UniFi's VLANs would go to the wrong ports. It only reads from the switch, and stops with a reason rather than guess.
"""

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import urllib.error
from typing import NamedTuple, Optional

import backends
import envfile
import frontports
import portcfg
import uplink

NAME = "device.json"
OUI = "74:83:c2"          # Ubiquiti's, as in examples/
TRIES, PAUSE = 6, 15      # a switch that does not answer yet: both may be starting after a power cut
# (ports, DEVICE_MODEL, its display name, DEVICE_SYSID), from the controller's own device list. With fewer ports than the
# switch has, the controller refuses its port settings.
MODELS = ((5, "USFXG", "USW-Flex-XG", 60736), (8, "USL8LP", "USW-Lite-8-PoE", 60714), (10, "USLP8P", "USW-Pro-8-PoE", 60762),
          (16, "USXG", "US-16-XG", 60192), (18, "USPM16P", "USW-Pro-Max-16-PoE", 60784), (26, "US24PRO2", "USW-Pro-24", 60215),
          (28, "USPH24P", "USW-Pro-HD-24-PoE", 60786), (32, "USAGGPRO", "USW-Pro-Aggregation", 60199),
          (52, "US48PRO2", "USW-Pro-48", 60264))
# The UniFi switch with the same ports, PoE and all, by the name an EdgeSwitch gives itself (docs/edgeswitch.md).
TWINS = {"ES-8-150W": (10, "US8P150", "US-8-150W", 60675), "ES-16-150W": (18, "US16P150", "US-16-150W", 60193),
         "ES-24-250W": (26, "US24P250", "US-24-250W", 60209), "ES-24-500W": (26, "US24P500", "US-24-500W", 60210),
         "ES-48-500W": (52, "US48P500", "US-48-500W", 60258), "ES-48-750W": (52, "US48P750", "US-48-750W", 60259)}
# The backends that find their ports themselves, so that a reading says enough. RouterOS has more to find (below).
READING = ("swos", "swos_full", "tplink", "zyxel", "netgear_web", "horaco", "rtlplayground", "fastiron", "edgeswitch", "dellos6", "sg350", "snmp")
SILENT = {errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ETIMEDOUT}
# And those whose ports have to be named, but can be found (frontports.py): the setting with the list.
LISTED = {"cisco": "CISCO_PORTS", "junos": "JUNOS_PORTS"}
KINDS = ("ether", "combo", "sfp", "qsfp")     # copper first, then the cages


class Stop(Exception):
    """Why the agent cannot find it out."""


class Look(NamedTuple):
    """One reading of a switch."""
    ports: list                # (UniFi number, the switch's name for it, Mbit/s or 0 without a link, clients)
    uplink: Optional[int]      # the port the agent would take for the uplink
    chassis: Optional[str]     # the MAC it sends over LLDP, if the backend knows
    model: str = ""            # what the switch calls itself, if the backend knows


def wanted(env):
    """The settings to find; empty when there is nothing to do."""
    kind = env.get("DEVICE_BACKEND")
    if kind == "routeros":
        if env.get("DEVICE_MAC") and env.get("ROUTEROS_PORTS"):
            return []
        names = ["DEVICE_MAC"] + ([] if env.get("ROUTEROS_PORTS") else ["ROUTEROS_PORTS", "ROUTEROS_BRIDGE"])
    elif kind in LISTED:
        if kind == "cisco" and env.get("CISCO_READ") == "snmp" and not env.get("CISCO_PORTS"):
            return []   # Require an explicit port map even if device.json has one from RESTCONF.
        names = ["DEVICE_MAC", LISTED[kind]]
        if env.get("DEVICE_MAC") and env.get(LISTED[kind]):
            return []
    elif kind in READING and not env.get("DEVICE_MAC"):
        names = ["DEVICE_MAC"]
    else:
        return []
    if not env.get("DEVICE_MODEL"):
        names += ["DEVICE_MODEL", "DEVICE_MODEL_DISPLAY", "DEVICE_SYSID"]
    return [n for n in names if not env.get(n)]


# --- pure: from the switch's answers ---------------------------------------------------------------------------------

def order(factory):
    """Sorts factory names as the ports are on the switch: ether2 before ether10, copper before cages."""
    kind = next((i for i, k in enumerate(KINDS) if factory.startswith(k)), len(KINDS))
    return kind, [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", factory)]


def spec(names):
    """ROUTEROS_PORTS for these interfaces, consecutive ones as a range."""
    parts = []
    for name in names:
        m = re.fullmatch(r"(.*?)(\d+)", name)
        if m and parts and parts[-1][0] == m[1] and parts[-1][2] + 1 == int(m[2]):
            parts[-1][2] += 1
        else:
            parts.append([m[1], int(m[2]), int(m[2])] if m and str(int(m[2])) == m[2] else [name, None, None])
    out = ",".join(p if a is None else f"{p}{a}" if a == b else f"{p}{a}-{b}" for p, a, b in parts)
    try:
        if portcfg.expand_ports(out, bare=True) == names:
            return out
    except ValueError:
        pass
    odd = next((n for n in names if not _alone(n)), names[0])
    raise Stop(f"the port name {odd!r} cannot be put in a list; rename it on the switch, or name the ports yourself")


def _alone(name):
    try:
        return portcfg.expand_ports(name, bare=True) == [name]
    except ValueError:
        return False


def bridge_of(bridges, wish):
    names = [b["name"] for b in bridges]
    if wish:
        if wish not in names:
            raise Stop(f"the switch has no bridge named {wish!r} (ROUTEROS_BRIDGE); it has {', '.join(map(repr, names)) or 'none'}")
        return wish
    if len(names) != 1:
        raise Stop(f"the switch has {len(names)} bridges ({', '.join(map(repr, names))}); name the one with the ports in ROUTEROS_BRIDGE"
                   if names else "the switch has no bridge; put its ports in one (docs/routeros.md)")
    if not names[0].isprintable():
        raise Stop(f"the bridge name {names[0]!r} cannot be kept as a setting; rename it on the switch")
    return names[0]


def ports_of(ethernet, members, bonds, bridge, ours):
    """(the physical ports in `bridge` in the switch's own order, the physical ports left out). `ours` starts the names of
    the bonds the agent makes."""
    hand = [b["name"] for b in bonds if not b["name"].startswith(ours)]
    if hand:
        raise Stop(f"the switch has an aggregation made by hand ({', '.join(map(repr, hand))}); set ROUTEROS_PORTS (docs/routeros.md, \"Link aggregation\")")
    inside = {m["interface"] for m in members if m.get("bridge") == bridge and m.get("dynamic") not in ("true", True)}
    inside |= {s for b in bonds if b["name"] in inside for s in (b.get("slaves") or "").split(",")}
    ports = sorted(ethernet, key=lambda e: order(e.get("default-name") or e["name"]))
    found = [e["name"] for e in ports if e["name"] in inside]
    if not found:
        raise Stop(f"no port is in bridge {bridge!r}; the agent manages the ports of a bridge (docs/routeros.md)")
    return found, [e["name"] for e in ports if e["name"] not in inside]


def identity_of(board, ethernet):
    """Something that is this switch's alone and stays: its serial number, or the lowest of its factory MACs."""
    own = board.get("serial-number") if isinstance(board, dict) else None
    own = own or min((e["orig-mac-address"].lower() for e in ethernet if e.get("orig-mac-address")), default=None)
    if not own:
        raise Stop("the switch gives neither a serial number nor a factory MAC; set DEVICE_MAC")
    return hashlib.sha256(b"dragoman:" + own.encode()).hexdigest()


def model_for(count, switch=""):
    """The UniFi switch to be shown as. Its twin only with the twin's number of ports: a shorter list may number them otherwise."""
    if switch in TWINS and TWINS[switch][0] == count:
        return TWINS[switch][1:]
    for ports, *model in MODELS:
        if ports >= count:
            return model
    raise Stop(f"no UniFi model here has {count} ports; set DEVICE_MODEL, or name fewer ports")


# --- the switch and the file ------------------------------------------------------------------------------------------

def connection(env, state_dir):
    import pin
    import routeros
    pins = pin.Pins(state_dir, repin=env.get("ROUTEROS_REPIN") == "1", repin_var="ROUTEROS_REPIN")
    return routeros.ReadOnly(routeros.Rest(env["ROUTEROS_HOST"], int(env.get("ROUTEROS_PORT") or 443), env["ROUTEROS_USER"],
                                           env["ROUTEROS_PW"], pins))


def ask(rest):
    import routeros
    with rest:
        try:
            board = rest("GET", "/system/routerboard")
        except routeros.Refused as exc:
            if "HTTP 401" in str(exc):
                raise
            board = {}                 # a virtual RouterOS has no such menu
        return {"board": board} | {name: rest("GET", path) for name, path in (
            ("ethernet", "/interface/ethernet"), ("bridges", "/interface/bridge"),
            ("members", "/interface/bridge/port"), ("bonds", "/interface/bonding"))}


@contextlib.contextmanager
def backend(env, state_dir):
    """The switch's own backend, changes off. Its files go to a folder that is thrown away; the identity it pins stays in
    `state_dir`."""
    kind = env["DEVICE_BACKEND"]
    pins, before = os.path.join(state_dir, "pins.json"), dict(os.environ)
    with tempfile.TemporaryDirectory(prefix=".look-", dir=state_dir) as scratch:
        if os.path.exists(pins):
            shutil.copy(pins, scratch)
        try:
            if kind == "cisco" and not env.get("CISCO_ENABLE_PW"):
                os.environ.pop("CISCO_ENABLE_PW", None)   # a different switch may be the one being set up
            os.environ.update({k: v for k, v in env.items() if v or k == "SWOS_PW"} | {f"{envfile.PREFIX[kind]}_APPLY": "0"})
            for control in ("GS348T_CONTROL", "CATALYST_CONTROL"):
                os.environ.pop(control, None)
            yield backends.make(kind, scratch)
        finally:
            os.environ.clear()
            os.environ.update(before)
            if os.path.exists(os.path.join(scratch, "pins.json")):
                os.replace(os.path.join(scratch, "pins.json"), pins)


def look(env, state_dir, chassis=None):
    """Read the switch once."""
    with backend(env, state_dir) as b:
        rows = b.read_state()[0] if hasattr(b, "read_state") else b.table()       # the Catalyst's has only table()
        if not rows:
            raise ValueError("its ports could not be read")
        likely = uplink.Guess().pick(rows, getattr(b, "gateways", ()), getattr(b, "kinds", {}))
        names = list(b.ports) if len(b.ports) == len(rows) else [""] * len(rows)
        return Look([(r["port_idx"], n, r["speed"] if r["up"] else 0, r["mac_table_count"]) for r, n in zip(rows, names)],
                    likely and likely["port_idx"], b.chassis or chassis, b.hardware()[0])


def vlans(env, state_dir):
    """The VLANs the switch's ports are in, or None when its backend does not tell."""
    with backend(env, state_dir) as b:
        if not hasattr(b, "read_config"):
            return None
        if hasattr(b, "read_state"):
            b.read_state()           # some learn their ports there
        live = b.read_config()
    out = set()
    for p in live.ports.values():
        out |= {p.native} - {None} | ((live.vlans or set()) if p.tagged == portcfg.ALL else set(p.tagged))
    return out


def front_ports(env, state_dir, say):
    """(the list for LISTED, a MAC of the switch's own or None)"""
    if env["DEVICE_BACKEND"] == "junos":
        with backend({**env, "JUNOS_PORTS": "ge-0/0/0"}, state_dir) as b:
            return spec(b.front_ports()), None
    if env.get("CISCO_READ") == "snmp":
        raise Stop("CISCO_PORTS: set the physical port list explicitly with CISCO_READ=snmp")
    import cisco
    import pin
    rc = cisco.Restconf(env["CISCO_HOST"], env["CISCO_USER"], env["CISCO_PW"], pin.Pins(state_dir, env.get("CISCO_REPIN") == "1"))
    path, key = "Cisco-IOS-XE-interfaces-oper:interfaces/interface?fields=", "Cisco-IOS-XE-interfaces-oper:interface"
    try:
        found, left = frontports.catalyst(rc.get(path + "name;oper-status").get(key) or [])
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise Stop("the switch has no RESTCONF. A Catalyst with classic IOS (2960, 3560, 3750) has none: use the SNMP backend "
                       "(docs/snmp.md). On IOS XE turn it on with `restconf` (docs/cisco.md)") from None
        raise
    if left:
        say(f"left out, since this backend has no name for that speed: {', '.join(left)}")
    try:
        macs = [m.lower() for i in rc.get(path + "name;phys-address").get(key) or [] if (m := i.get("phys-address"))]
    except (OSError, ValueError):
        macs = []        # not in every release, perhaps; the MAC is then made up
    return found, min(macs, default=None)


def listed(env, have, state_dir, say):
    """(the ports, the Look) of a switch in LISTED."""
    name = LISTED[env["DEVICE_BACKEND"]]
    ports, own = env.get(name) or have.get(name), None
    if not ports:
        ports, own = front_ports(env, state_dir, say)
    return ports, look({**env, name: ports}, state_dir, own)


HELP = "check its address, and what its guide says to turn on"


def reason(exc):
    """Why the switch could not be read, in plain words, with what the backend said in brackets. Backends pass on most errors as
    text only, so this goes by the text too."""
    text = " ".join(str(exc).split()) or type(exc).__name__
    low, said = text.lower(), re.search(r"\[Errno (\d+)\]", text)
    number = exc.errno or (int(said[1]) if said else None)
    if m := re.search(r"No matching (.+?) algorithm found.* received (.*)", text):
        return (f"the switch answers, but its SSH has no {m[1]} in common with dragoman (it offers only: {m[2][:200]}); newer firmware on the switch "
                "may help, and please tell us, so that we can look at adding it")
    if "before its prompt" in low:
        plain = "the switch took the login, but then did not show a command prompt that dragoman knows"
    elif isinstance(exc, PermissionError) or re.search(r"permission denied|http(?: error)? 40[13]|refused the login", low):
        plain = ("the switch answers, but refuses the login: check the user name and password. If they work from another computer, the switch may "
                 "take logins from some addresses only, or ask for the password in a way dragoman does not know")
    elif re.search(r"not complete|end of its answers|login timeout", low):
        plain = "the switch answers, but too slowly; try again when it is less busy"
    elif number == errno.ECONNREFUSED:
        plain = "something is at that address, but it refuses the connection: what dragoman talks to, such as SSH or the web page, is not turned on there"
    elif number in (errno.EHOSTUNREACH, errno.EHOSTDOWN):
        plain = "nothing is at that address, as seen from this computer: is it right, and is the switch on?"
    elif number == errno.ENETUNREACH:
        plain = "this computer has no way to the network of that address"
    elif isinstance(exc, TimeoutError) or number == errno.ETIMEDOUT or "timed out" in low:
        plain = ("nothing answers at that address: it is wrong, the switch is off, or a firewall is in between. That another computer reaches the "
                 "switch does not mean that this one can")
    elif number == errno.ECONNRESET or re.search(r"connection (lost|closed|reset)|closed the session", low):
        plain = "the switch answered, and then ended the connection; it may have too many logins open, so wait a few minutes and try again"
    else:
        return f"the switch could not be read ({text[:300]}); {HELP}"
    return f"{plain} ({text[:300]})"


def patiently(attempt, say, tries=TRIES, sleep=time.sleep):
    """What attempt() returns, tried again while the switch does not answer."""
    import pin
    import routeros
    for left in range(tries - 1, -1, -1):
        try:
            return attempt()
        except routeros.Refused as exc:
            raise Stop("the switch refused the login (ROUTEROS_USER, ROUTEROS_PW)" if "HTTP 401" in str(exc) else str(exc)) from None
        except pin.PinMismatch as exc:
            raise Stop(f"{exc}. If the switch was replaced, reset or given a new certificate, start once with its ..._REPIN=1") from None
        except frontports.Unsure as exc:
            raise Stop(f"{exc} (its ..._PORTS setting)") from None
        except OSError as exc:
            if isinstance(getattr(exc, "reason", None), OSError):        # urllib's wrapping
                exc = exc.reason
            # Only silence is tried again: a login that is refused again and again can lock the switch.
            if not left or not (isinstance(exc, TimeoutError) or exc.errno in SILENT):
                raise Stop(reason(exc)) from None
            say(f"the switch does not answer yet ({exc}); trying again in {PAUSE} s")
            sleep(PAUSE)
        except ValueError as exc:
            raise Stop(f"an answer of the switch cannot be read ({exc})") from None


def load(path):
    try:
        with open(path) as fh:
            kept = json.load(fh)
        kept.setdefault("kind", "routeros")      # 0.26.0-rc.1 did not write it
        if not all(isinstance(kept[k], t) for k, t in (("host", str), ("kind", str), ("switch", str), ("settings", dict))) or \
                not all(isinstance(v, str) for v in kept["settings"].values()):
            raise ValueError
        return kept
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise Stop(f"{path} cannot be read; put it back from a backup, or set DEVICE_MAC and ROUTEROS_PORTS as they were") from None


def adopted(state_dir):
    try:
        with open(os.path.join(state_dir, "state.json")) as fh:
            return json.load(fh).get("adopted") is True
    except (OSError, ValueError, AttributeError):
        return False


def complete(env, state_dir, say, reach=patiently):
    """Fill in what wanted() names. Raises Stop. Returns the Look, when there was one."""
    names, seen = wanted(env), None
    if not names:
        return None
    kind = env["DEVICE_BACKEND"]
    host = env[envfile.own_name(kind, "HOST")]
    path = os.path.join(state_dir, NAME)
    kept = load(path)
    if kept is None and not env.get("DEVICE_MAC") and adopted(state_dir):
        raise Stop("DEVICE_MAC: not set any more, and UniFi knows this switch by it; set it as it was")
    if kept and kept["kind"] != kind:
        raise Stop(f"this state folder is for a switch of kind {kept['kind']!r}, not {kind!r}; give each switch a folder of its own")
    have = dict(kept["settings"]) if kept else {}
    missing = [n for n in names if n not in have]
    asked = bool(missing or kept["host"] != host)
    if asked:
        if kind == "routeros":
            rest = connection(env, state_dir)
            answers = reach(lambda: ask(rest), say)
            own = identity_of(answers["board"], answers["ethernet"])
            found = work_out(env, have, answers, own, say)
        else:
            ports = None
            if kind in LISTED:
                ports, seen = reach(lambda: listed(env, have, state_dir, say), say)
            else:
                seen = reach(lambda: look(env, state_dir), say)
            say("UniFi's port numbers: " + ", ".join(f"{i} is {n or 'port ' + str(i)}" + (f" ({mbps} Mbit/s)" if mbps else "") for i, n, mbps, _ in seen.ports))
            own = hashlib.sha256(b"dragoman:" + seen.chassis.encode()).hexdigest() if seen.chassis else ""
            found = {"DEVICE_MAC": mac_from(own or secrets.token_hex(3)), **model_settings(env, len(seen.ports), seen.model),
                     **({LISTED[kind]: ports} if ports else {})}
        if kept and own and kept["switch"] and kept["switch"] != own:
            raise Stop(f"another switch answers at {host} than the one this state folder is for; give each switch a folder of its own")
        have.update({n: v for n, v in found.items() if n in missing})
        with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({"host": host, "kind": kind, "switch": own or (kept or {}).get("switch", ""), "settings": have}, fh, indent=1)
        os.replace(path + ".tmp", path)
    for n in names:
        env[n] = have[n]
    say(("found on the switch: " if asked else "found on the switch earlier: ") + " ".join(f"{n}={env[n]}" for n in names) + f" (kept in {path})")
    return seen


def mac_from(digits):
    return ":".join([OUI, digits[:2], digits[2:4], digits[4:6]])


def model_settings(env, count, switch=""):
    """DEVICE_MODEL and what belongs to it, for this many ports; nothing when the model is set."""
    if env.get("DEVICE_MODEL"):
        return {}
    code, display, sysid = model_for(count, switch)
    return {"DEVICE_MODEL": code, "DEVICE_MODEL_DISPLAY": display, "DEVICE_SYSID": str(sysid)}


def work_out(env, have, answers, own, say):
    out = {"DEVICE_MAC": mac_from(own)}
    listed = env.get("ROUTEROS_PORTS") or have.get("ROUTEROS_PORTS")
    if not listed:
        import routeros
        bridge = out["ROUTEROS_BRIDGE"] = bridge_of(answers["bridges"], env.get("ROUTEROS_BRIDGE"))
        ports, left = ports_of(answers["ethernet"], answers["members"], answers["bonds"], bridge, routeros.LAG)
        out["ROUTEROS_PORTS"] = listed = spec(ports)
        say("UniFi's port numbers: " + ", ".join(f"{i} is {p}" for i, p in enumerate(ports, start=1)))
        if left:
            say(f"left out, because not in bridge {bridge!r}: {', '.join(left)}")
    return {**out, **model_settings(env, len(portcfg.expand_ports(listed, bare=True)))}

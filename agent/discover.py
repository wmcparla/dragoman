"""What the agent finds out about its switch by itself, before it starts (docs/routeros.md, "What it finds itself").

Runs only when DEVICE_MAC or ROUTEROS_PORTS is not set, and never replaces a setting that is. The answers are kept in STATE_DIR/device.json
and used at every later start: worked out again, a port added to the bridge would move the numbers of the ones after it, and
UniFi's VLANs would go to the wrong ports. It only reads from the switch, and stops with a reason rather than guess.
"""

import hashlib
import json
import os
import re
import time

import portcfg

NAME = "device.json"
OUI = "74:83:c2"          # Ubiquiti's, as in examples/
TRIES, PAUSE = 6, 15      # a switch that does not answer yet: both may be starting after a power cut
# (ports, DEVICE_MODEL, its display name, DEVICE_SYSID), from the controller's own device list. With fewer ports than the
# switch has, the controller refuses its port settings.
MODELS = ((5, "USFXG", "USW-Flex-XG", 60736), (8, "USL8LP", "USW-Lite-8-PoE", 60714), (10, "USLP8P", "USW-Pro-8-PoE", 60762),
          (16, "USXG", "US-16-XG", 60192), (18, "USPM16P", "USW-Pro-Max-16-PoE", 60784), (26, "US24PRO2", "USW-Pro-24", 60215),
          (28, "USPH24P", "USW-Pro-HD-24-PoE", 60786), (32, "USAGGPRO", "USW-Pro-Aggregation", 60199),
          (52, "US48PRO2", "USW-Pro-48", 60264))
KINDS = ("ether", "combo", "sfp", "qsfp")     # copper first, then the cages


class Stop(Exception):
    """Why the agent cannot find it out."""


def wanted(env):
    """The settings to find; empty when there is nothing to do."""
    if env.get("DEVICE_BACKEND") != "routeros" or env.get("DEVICE_MAC") and env.get("ROUTEROS_PORTS"):
        return []
    names = ["DEVICE_MAC"] + ([] if env.get("ROUTEROS_PORTS") else ["ROUTEROS_PORTS", "ROUTEROS_BRIDGE"])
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
    raise Stop(f"the port name {odd!r} cannot be put in a list; rename it on the switch, or set ROUTEROS_PORTS")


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


def model_for(count):
    for ports, *model in MODELS:
        if ports >= count:
            return model
    raise Stop(f"no UniFi model here has {count} ports; set DEVICE_MODEL, or fewer ports in ROUTEROS_PORTS")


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


def patiently(rest, say, tries=TRIES, sleep=time.sleep):
    import pin
    import routeros
    for left in range(tries - 1, -1, -1):
        try:
            return ask(rest)
        except routeros.Refused as exc:
            raise Stop("the switch refused the login (ROUTEROS_USER, ROUTEROS_PW)" if "HTTP 401" in str(exc) else str(exc)) from None
        except pin.PinMismatch as exc:
            raise Stop(f"{exc}. If the switch was replaced, reset or given a new certificate, start once with ROUTEROS_REPIN=1") from None
        except OSError as exc:
            if not left:
                raise Stop(f"the switch does not answer ({exc}); check ROUTEROS_HOST and its HTTPS service (docs/routeros.md)") from None
            say(f"the switch does not answer yet ({exc}); trying again in {PAUSE} s")
            sleep(PAUSE)
        except ValueError as exc:
            raise Stop(f"an answer of the switch cannot be read ({exc})") from None


def load(path):
    try:
        with open(path) as fh:
            kept = json.load(fh)
        if not all(isinstance(kept[k], t) for k, t in (("host", str), ("switch", str), ("settings", dict))) or \
                not all(isinstance(v, str) for v in kept["settings"].values()):
            raise ValueError
        return kept
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        raise Stop(f"{path} cannot be read; put it back from a backup, or set DEVICE_MAC and ROUTEROS_PORTS as they were") from None


def adopted(state_dir):
    try:
        with open(os.path.join(state_dir, "state.json")) as fh:
            return json.load(fh).get("adopted") is True
    except (OSError, ValueError, AttributeError):
        return False


def complete(env, state_dir, say, reach=patiently):
    """Fill in what wanted() names. Raises Stop."""
    names = wanted(env)
    if not names:
        return
    path = os.path.join(state_dir, NAME)
    kept = load(path)
    if kept is None and not env.get("DEVICE_MAC") and adopted(state_dir):
        raise Stop("DEVICE_MAC: not set any more, and UniFi knows this switch by it; set it as it was")
    have = dict(kept["settings"]) if kept else {}
    missing = [n for n in names if n not in have]
    asked = bool(missing or kept["host"] != env["ROUTEROS_HOST"])
    if asked:
        answers = reach(connection(env, state_dir), say)
        own = identity_of(answers["board"], answers["ethernet"])
        if kept and kept["switch"] != own:
            raise Stop(f"another switch answers at {env['ROUTEROS_HOST']} than the one this state folder is for; give each switch a folder of its own")
        have.update({n: v for n, v in work_out(env, have, answers, own, say).items() if n in missing})
        with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({"host": env["ROUTEROS_HOST"], "switch": own, "settings": have}, fh, indent=1)
        os.replace(path + ".tmp", path)
    for n in names:
        env[n] = have[n]
    say(("found on the switch: " if asked else "found on the switch earlier: ") + " ".join(f"{n}={env[n]}" for n in names) + f" (kept in {path})")


def work_out(env, have, answers, own, say):
    out = {"DEVICE_MAC": ":".join([OUI, own[:2], own[2:4], own[4:6]])}
    listed = env.get("ROUTEROS_PORTS") or have.get("ROUTEROS_PORTS")
    if not listed:
        import routeros
        bridge = out["ROUTEROS_BRIDGE"] = bridge_of(answers["bridges"], env.get("ROUTEROS_BRIDGE"))
        ports, left = ports_of(answers["ethernet"], answers["members"], answers["bonds"], bridge, routeros.LAG)
        out["ROUTEROS_PORTS"] = listed = spec(ports)
        say("UniFi's port numbers: " + ", ".join(f"{i} is {p}" for i, p in enumerate(ports, start=1)))
        if left:
            say(f"left out, because not in bridge {bridge!r}: {', '.join(left)}")
    if not env.get("DEVICE_MODEL"):
        code, display, sysid = model_for(len(portcfg.expand_ports(listed, bare=True)))
        out.update(DEVICE_MODEL=code, DEVICE_MODEL_DISPLAY=display, DEVICE_SYSID=str(sysid))
    return out

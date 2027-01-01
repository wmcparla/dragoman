"""Settings from a file in the state folder, and the general SWITCH_* names (docs/deploy.md, "Settings in a file").

STATE_DIR/switch.env is read at every start, before settings.py checks anything, so a restart is enough after an edit.
Its format is that of `docker run --env-file`: NAME=value lines, # comments, and quotes that are part of the value.

SWITCH_TYPE, SWITCH_HOST, SWITCH_USER, SWITCH_PASSWORD and SWITCH_UPLINK stand for the chosen backend's own settings, for
a form that cannot know which backend it is for (the Unraid page). Blank counts as unset: Unraid passes blank fields.
SWITCH_TYPE=file says that the file names the switch: a drop-down there cannot have a blank choice, since Unraid then passes
all its choices.

No message holds a value: the file has the switch's password.
"""

import os
import stat

NAME = "switch.env"
# SWITCH_TYPE -> the prefix of its settings. The others log in another way and keep to their own names.
PREFIX = {"cisco": "CISCO", "routeros": "ROUTEROS", "swos": "SWOS", "swos_full": "SWOS", "tplink": "TPLINK", "zyxel": "ZYXEL",
          "netgear_nsdp": "NETGEAR_NSDP", "netgear_web": "NETGEAR_WEB", "horaco": "HORACO", "rtlplayground": "RTLP",
          "junos": "JUNOS", "fastiron": "FASTIRON", "edgeswitch": "EDGESWITCH", "dellos6": "DELLOS6", "sg350": "SG350", "snmp": "SNMP"}


def parse(text):
    """(values, errors, warnings) of a file's text. A line that is not NAME=value is named by its number only."""
    values, errors, warnings = {}, [], []
    for number, line in enumerate(text.removeprefix("\ufeff").split("\n"), 1):
        line = line.removesuffix("\r").lstrip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or not name or any(c.isspace() for c in name) or "\0" in line:
            errors.append(f"line {number}: expected NAME=value, without spaces around the =")
            continue
        if name in values:
            warnings.append(f"line {number}: {name} again; the last one counts")
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            warnings.append(f"line {number}: the quotes around {name}'s value are part of it; leave them out")
        values[name] = value
    return values, errors, warnings


def read(path):
    """parse() of the file at `path`; nothing when there is none."""
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK), encoding="utf-8", newline="") as fh:   # a pipe must not block
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode):
                return {}, ["is not a file"], []
            text = fh.read()
    except FileNotFoundError:
        return {}, [], []
    except UnicodeDecodeError:
        return {}, ["is not UTF-8 text"], []
    except OSError as exc:
        if not os.access(os.path.dirname(path), os.X_OK):
            return {}, [], []   # the folder is the problem, and settings.check_state_dir() says so
        return {}, [f"cannot be read by uid {os.getuid()} ({exc.strerror}); give it to that user"], []
    values, errors, warnings = parse(text)
    if info.st_mode & 0o077:
        warnings.append("other users of this host can read it, and it may hold a password (chmod 600)")
    return values, errors, warnings


def merge(env, values, known):
    """Put the file's settings into `env`. What the container sets wins, unless it is blank. (errors, warnings, count)"""
    errors, warnings, count = [], [], 0
    for name, value in values.items():
        if name == "STATE_DIR":
            errors.append("STATE_DIR: set it on the container; this file is in that folder")
        elif name in ("WEB_PORT", "WEB_HOSTS"):
            warnings.append(f"{name}: set it on the container; here it does nothing")
        elif not known(name):
            warnings.append(f"{name}: not a setting of this agent, ignored")
        elif env.get(name):
            if env[name] != value:
                warnings.append(f"{name}: also set on the container, and that one counts")
        else:
            env[name] = value
            count += 1
    return errors, warnings, count


def general(env, known):
    """Replace the SWITCH_* names in `env` by the backend's own. Returns errors."""
    given = {"TYPE": env.get("SWITCH_TYPE"), "HOST": env.get("SWITCH_HOST"), "USER": env.get("SWITCH_USER"),
             "PW": env.get("SWITCH_PASSWORD"), "UPLINK": env.get("SWITCH_UPLINK")}
    for name in ("SWITCH_TYPE", "SWITCH_HOST", "SWITCH_USER", "SWITCH_PASSWORD", "SWITCH_UPLINK"):
        env.pop(name, None)
    if given["TYPE"] == "file":
        given["TYPE"] = None
        if not env.get("DEVICE_BACKEND"):   # the default is a simulated switch, which nobody wants from a form
            return [f"SWITCH_TYPE: choose your switch, or name it in {NAME} (DEVICE_BACKEND)"]
    given = {k: v for k, v in given.items() if v}
    if not given:
        return []
    kind = given.pop("TYPE", None)
    if kind and env.get("DEVICE_BACKEND") and env["DEVICE_BACKEND"] != kind:
        return ["SWITCH_TYPE and DEVICE_BACKEND name different switches; set one of them"]
    kind = kind or env.get("DEVICE_BACKEND")
    if not kind:
        return ["SWITCH_TYPE: required with the other SWITCH_ settings"]
    if kind not in PREFIX:
        return [f"SWITCH_TYPE: must be one of {', '.join(PREFIX)}; any other switch is set up with its own settings "
                "(docs/deploy.md)"]
    env["DEVICE_BACKEND"] = kind
    errors = []
    for part, value in given.items():
        shown = "SWITCH_PASSWORD" if part == "PW" else f"SWITCH_{part}"
        own = own_name(kind, part)
        if not known(own):
            errors.append(f"{shown}: {kind} has no such setting; leave it empty")
        elif env.get(own) and env[own] != value:
            errors.append(f"{shown} and {own} differ; set one of them")
        else:
            env[own] = value
    return errors


def chosen(env):
    """Whether somebody has set this container up: a switch is named on it, or there is a settings file. `env` is the container's own."""
    return bool(env.get("DEVICE_BACKEND") or env.get("SWITCH_TYPE") not in (None, "", "file") or
                os.path.lexists(os.path.join(env.get("STATE_DIR") or "/state", NAME)))


def own_name(kind, part):
    """The backend's own setting for "HOST", "PW" and so on. Whether there is one is for the caller to look up."""
    return "SNMP_COMMUNITY" if (kind, part) == ("snmp", "PW") else f"{PREFIX[kind]}_{part}"


def general_name(kind, name):
    """The SWITCH_* name that stands for the setting `name` of backend `kind`, or None."""
    parts = {"HOST": "SWITCH_HOST", "USER": "SWITCH_USER", "PW": "SWITCH_PASSWORD", "UPLINK": "SWITCH_UPLINK"}
    return next((g for part, g in parts.items() if kind in PREFIX and own_name(kind, part) == name), None)

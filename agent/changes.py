#!/usr/bin/env python3
"""Turn changes from UniFi on or off, with the checks that keep it from cutting somebody off (docs/changes.md).

    docker compose exec dragoman python changes.py          # on, by questions
    docker compose exec dragoman python changes.py off

The web page (web.py) does the same with Setup, pending() and protecting(). It edits the settings file in the state folder and nothing
else: it does not talk to the switch or to UniFi. What differs between the two comes from the agent, which writes it to pending.json (polled.py). A restart of the container puts it into effect.
"""

import json
import os
import re
import sys
import time

import configure
import envfile
import polled
import portcfg
import settings

FRESH = 900          # seconds; the agent compares once a minute
SHOWN = 30           # differences listed
FIELDS = {"enabled": "", "native": "untagged VLAN", "name": "name", "edge": "edge port", "guard": "BPDU guard", "stp": "spanning tree", "lag": "aggregation",
          "loop": "loop protection", "isolated": "isolation", "poe": "PoE", "speed": "speed", "egress": "egress limit", "mirror": "mirroring"}
show, ask, yes, Quit = configure.show, configure.ask, configure.yes, configure.Quit


def plain(line):
    """One of the agent's differences in everyday words: what the switch has, and what UniFi wants."""
    if line.startswith("switch: VLANs missing: "):
        return f"the switch: does not have VLAN {line.removeprefix('switch: VLANs missing: ')} yet"
    m = re.fullmatch(r"port (\d+): (\w+) (.*), wanted (.*)", line, re.S)
    if not m or m[2] not in FIELDS:
        m = re.fullmatch(r"(?:port (\d+)|switch): (.*), wanted (.*)", line, re.S)
        return line if not m else f"{f'port {m[1]}' if m[1] else 'the switch'}: {m[2]}; UniFi wants {m[3]}"
    on = {"True": "on", "False": "off", "None": "none"}
    have, want = on.get(m[3], m[3]), on.get(m[4], m[4])
    return f"port {m[1]}: is {have}; UniFi wants it {want}" if m[2] == "enabled" else f"port {m[1]}: {FIELDS[m[2]]} {have}; UniFi wants {want}"


def read(path):
    try:
        with open(path) as fh:
            got = json.load(fh)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def edit(text, values):
    """The settings file with these settings, everything else as it was. A value of None takes the setting out."""
    lines, left = text.split("\n"), dict(values)
    for i, line in enumerate(lines):
        name = line.lstrip().partition("=")[0]
        if name in values and not line.lstrip().startswith("#"):
            lines[i] = None if values[name] is None else f"{name}={values[name]}"
            left.pop(name, None)
    lines = [line for line in lines if line is not None]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines + [f"{k}={v}" for k, v in left.items() if v is not None]) + "\n"


class Setup:
    """The settings file of this container."""

    def __init__(self, folder, container, page=False):
        """For the `page`, a file that is not there yet is an empty one, which save() makes, and every kind of switch will do."""
        self.folder, self.path, self.container = folder, os.path.join(folder, envfile.NAME), container
        try:
            with open(self.path, encoding="utf-8", newline="") as fh:
                self.text = fh.read()
        except FileNotFoundError:
            if not page:
                raise Quit(f"There is no {self.path}. The settings are on the container itself: set the ..._APPLY setting there, as the guide says.") from None
            self.text = ""
        except (OSError, UnicodeDecodeError) as exc:
            raise Quit(f"{self.path} cannot be read ({type(exc).__name__}).") from None
        self.env = envfile.parse(self.text)[0]
        for name, value in container.items():          # what the agent runs with: the container's own settings count first
            if value and (name in settings.BY_NAME):
                self.env[name] = value
        errors = envfile.general(self.env, settings.BY_NAME.__contains__)
        self.kind = self.env.get("DEVICE_BACKEND")
        if page and not errors:
            self.kind = self.kind or "sim"
        elif errors or self.kind not in envfile.PREFIX:
            raise Quit("This command does not know this kind of switch. Its guide says how to turn changes on.")
        self.guide = f"{configure.DOCS}/{next((s[2] for s in configure.SWITCHES if s[1] == self.kind), self.kind if self.kind in envfile.PREFIX else 'deploy')}.md"

    def name(self, part):
        name = envfile.own_name(self.kind, part) if self.kind in envfile.PREFIX else None
        return name if name in settings.BY_NAME else None

    def save(self, values):
        for name in values:
            there = self.container.get(name) or self.container.get(envfile.general_name(self.kind, name) or "")
            if there and there != values[name]:
                raise Quit(f"{name} is set on the container itself, and that one counts. Change it there.")
        text = edit(self.text, values)
        bad = [name for name, value in values.items() if value is not None and not str(value).isprintable()]
        if bad:          # a line break would make a setting of its own
            raise Quit(f"{', '.join(bad)}: a value cannot have a line break or a control character")
        found = {**read(os.path.join(self.folder, "device.json")).get("settings", {}), **self.env, **values}
        errors = settings.validate({k: v for k, v in found.items() if isinstance(v, str)})[0]
        if errors:
            raise Quit("Nothing was changed: with that the agent would not start: " + "; ".join(errors))
        with open(os.open(self.path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(self.path + ".tmp", self.path)


def pending(folder):
    """{"differs": in plain words, "held", "refused"} as the agent compared them last, or None when that is not known."""
    seen = read(os.path.join(folder, polled.PENDING))
    if not isinstance(seen.get("time"), (int, float)) or time.time() - seen["time"] > FRESH:
        return None
    return {"differs": [plain(str(w)) for w in seen.get("differs") or []], "held": bool(seen.get("held")),
            "refused": [str(w) for w in seen.get("refused") or []]}


def differences(setup):
    """Say what turning changes on would do at once, and stop where it should wait."""
    seen = pending(setup.folder)
    if seen is None:
        show("  ?  What differs between UniFi and the switch is not known. Look in the log for lines with \"wanted\" or \"would send\".")
        if not yes("     Go on without", "n"):
            raise Quit("Nothing was changed.")
        return
    words = seen["differs"]
    if not words:
        show("  ok UniFi and the switch agree. Nothing is changed until you change something in UniFi.")
        return
    held = seen["held"]
    show("  !  UniFi and the switch do not agree yet:" if held else "  !  These would be changed on the switch at once:")
    for w in words[:SHOWN]:
        show(f"       {w}")
    if len(words) > SHOWN:
        show(f"       and {len(words) - SHOWN} more, in the log")
    for w in seen["refused"]:
        show(f"     It would refuse them all: {w}")
    if held:
        show("     Until they agree, dragoman changes nothing, and UniFi says that it is waiting for the switch. Set these ports in UniFi as the\n"
             f"     switch has them, or let dragoman copy them: {configure.DOCS}/setup.md#copying-the-port-settings-into-unifi")
    if not yes("     Turn changes on all the same" if held else "     Is that what you want", "n"):
        raise Quit("Nothing was changed.")


def uplink_of(setup):
    uplink = setup.env.get(setup.name("UPLINK") or "")
    if not uplink or uplink == "0":
        raise Quit(f"First name the port that leads to your router: {setup.name('UPLINK')} in {setup.path}. dragoman protects it.")
    return uplink


def protecting(setup, port):
    """The setting that protects `port` too, by which this computer reaches the switch; empty when it is protected already."""
    protect = setup.name("PROTECT")
    if not protect:
        raise Quit(f"Nothing was changed. Read first: {setup.guide}")
    have = setup.env.get(protect) or ""
    if port in portcfg.port_numbers(have):
        return {}
    return {protect: f"{have},{port}" if have else str(port)}


def way_in(setup):
    """The ports that must never change, for a setting that has them."""
    uplink = uplink_of(setup)
    show(f"  ok The port to your router is {uplink}. dragoman never cuts it off.")
    if yes(f"  ?  Does the computer that runs dragoman reach the switch through port {uplink}", "y"):
        return {}
    show("     Then a change to its own port could cut it off for good.")
    if not setup.name("PROTECT"):
        protecting(setup, 0)     # says so
    return protecting(setup, ask("     Which port is it plugged into", configure.number(999)))


def turn_on(setup):
    apply = setup.name("APPLY")
    if not apply:
        raise Quit(f"dragoman only shows this kind of switch. {setup.guide}")
    only = setup.name("READ_ONLY")
    if setup.env.get(apply) == "1":
        show("Changes are on already. To turn them off: python changes.py off")
        return
    if only and setup.env.get(only) == "1":
        show("The switch is only shown so far. The step before changes is a dry run: dragoman logs what it would change, and changes nothing.\n")
        if not yes("Go to the dry run", "y"):
            raise Quit("Nothing was changed.")
        setup.save({only: "0"})
        show("\nDone. Restart the container, wait two minutes, and run this again to turn changes on.")
        return
    show("From then on, what you set in UniFi is set on the switch. First some checks:\n")
    if read(os.path.join(setup.folder, "state.json")).get("adopted") is not True:
        raise Quit("  !  UniFi has not adopted this switch yet. Do that first, and wait a minute.")
    show("  ok UniFi has adopted the switch.")
    values = {apply: "1", **way_in(setup)}
    differences(setup)
    if not yes("  ?  Have you a backup of the switch, and another way in if this goes wrong", "n"):
        raise Quit(f"Nothing was changed. How to get both: {setup.guide}")
    setup.save(values)
    show(f"""
Done: {', '.join(f'{k}={v}' for k, v in values.items())}

  1. Restart the container:  docker compose restart     (on Unraid: click it, Restart)
  2. Try it on a port with nothing plugged in: change its name or VLAN in UniFi, and look at the switch.
  3. To turn changes off again:  python changes.py off, and restart""")


def main(args):
    try:
        setup = Setup(os.environ.get("STATE_DIR") or "/state", dict(os.environ))
        if args == ["off"]:
            if not setup.name("APPLY"):
                raise Quit("dragoman only shows this kind of switch.")
            setup.save({setup.name("APPLY"): "0"})
            show("Changes are off after a restart of the container. What was changed on the switch stays as it is.")
        elif not args:
            turn_on(setup)
        else:
            raise Quit("python changes.py, or python changes.py off")
        return 0
    except Quit as exc:
        show(str(exc))
    except (KeyboardInterrupt, EOFError):
        show("\nStopped. Nothing was changed." + ("" if sys.stdin.isatty() else " It needs a terminal."))
    except OSError as exc:
        show(f"The settings could not be written ({exc}).")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

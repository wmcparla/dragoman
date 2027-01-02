#!/usr/bin/env python3
"""Say in plain words how this container is doing, and what to do next (docs/check.md).

    docker compose run --rm dragoman python check.py

`run` and not `exec`, so that it works when the agent does not start. It changes nothing. It does not log in to the switch, as some take
one login at a time: what it says about the switch comes from the agent. It opens one connection to the switch's address and
one to the controller, and sends neither a password. The web page (web.py) shows the same, with PAGE for what to do.
"""

import errno
import json
import os
import re
import socket
import sys
import time
import urllib.parse

import changes
import configure
import envfile
import polled
import settings

LATE = 120          # seconds without a sign of life from the agent
PORTS = {"routeros": 443, "cisco": 443, "junos": 22, "fastiron": 22, "edgeswitch": 22, "sg350": 22, "dellos6": 22}       # the others: 80; SNMP and NSDP have no connection
DOCS = configure.DOCS
WHY = {errno.ECONNREFUSED: "something is at that address, but it refuses the connection", errno.EHOSTUNREACH: "nothing is at that address",
       errno.ENETUNREACH: "this computer has no way to that network"}


# What to do, for somebody at a terminal and for somebody at the web page.
WORDS = {
    "settings": "Put that right in {file} (or on the container), and restart it.",
    "repin": "start once with its ..._REPIN=1",
    "start": "Start it with `docker compose up -d`, and read why it stops: `docker compose logs`.",
    "start later": "Then start it again: `docker compose up -d`.",
    "inform": "Check the controller's address in INFORM_URL. Port 8080 has to be open from this computer to it.",
    "forgotten": "It was removed there, or this is another controller. To adopt it again, delete {folder}/state.json, restart and adopt it.",
    "on after read only": " To go on: python changes.py",
    "waiting": "Wait a minute. If it stays so, the log says why: `docker compose logs`.",
    "on": " To turn them on: docker compose exec dragoman python changes.py",
    "log": "Read the log: `docker compose logs`."}
PAGE = {
    "settings": "Fix this under Settings.",
    "repin": "restart dragoman under Settings, with \"Accept the switch's new certificate\" ticked",
    "start": "The log on this page says why. When you have fixed it, restart dragoman under Settings.",
    "start later": "After that, dragoman tries again by itself. To try right away, restart it under Settings.",
    "inform": "Check the controller's address under Settings. This computer must be able to reach port 8080 there.",
    "forgotten": "The switch was removed in UniFi, or this is another controller. To adopt it again, choose \"Adopt again\" under Settings, "
                 "then press Adopt in UniFi.",
    "on after read only": " To change that, open Changes.",
    "waiting": "Wait a minute. If it still says this, the log on this page says why.",
    "on": " To turn them on, open Changes.",
    "log": "The log on this page may say more."}


def reach(host, port, timeout=5):
    """None when a connection opens, or why not, in plain words."""
    try:
        socket.create_connection((host, port), timeout).close()
        return None
    except socket.gaierror:
        return "that name is not known here; use the IP address"
    except TimeoutError:
        return "nothing answers there (switched off, another address, or a firewall in between)"
    except OSError as exc:
        return WHY.get(exc.errno, str(exc))


def plain_switch(text, guide, words=WORDS):
    """What to do about the agent's own words for a failed reading."""
    low = text.lower()
    if "pin" in low and "refused" in low:
        return ("The switch shows another certificate or key than before. If you replaced it, reset it or gave it a new certificate, "
                f"{words['repin']}. If not, somebody may be in between.")
    if "before its prompt" in low or "no matching" in low:
        return ("The switch answers, but not in a way dragoman knows. Open an issue with the text above, so that it can be added: "
                "https://github.com/wmcparla/dragoman/issues/new/choose")
    if any(w in low for w in ("401", "403", "login", "password", "permission denied", "auth")):
        return f"The switch refuses the login. Check the user name and password in the settings, and what the guide says about the login: {guide}"
    if "refuses the connection" in low:
        return f"The address is right, but what dragoman talks to is not turned on there, such as SSH or the web page. How: {guide}"
    if "404" in low:
        return f"The switch does not have what this kind needs. Is it the right kind of switch in the settings? {guide}"
    return f"Is it switched on, and is that its address? What it needs: {guide}"


class Report:
    words = WORDS

    def __init__(self):
        self.todo = []

    def ok(self, text):
        configure.show(f"  ok  {text}")

    def bad(self, text, do):
        configure.show(f"  !!  {text}")
        self.todo.append(do)

    def note(self, text):
        configure.show(f"  --  {text}")

    def more(self, text):
        configure.show(f"        {text}")


def look(folder, env, out):
    """Go through it in the order in which one thing needs the other. Stops at what makes the rest meaningless."""
    # The settings
    errors, _, _ = settings.load(env)
    kept = changes.read(os.path.join(folder, "device.json")).get("settings")
    settings.use_discovered(env, kept)
    errors = errors or settings.validate(env)[0]
    first = bool(errors) and all(re.match(r"(DEVICE_MAC|\w+_PORTS): required", e) for e in errors)
    if errors and not first:
        for e in errors:
            out.bad(f"Settings: {e}", out.words["settings"].format(file=os.path.join(folder, envfile.NAME)))
        return
    out.ok("The settings can be read." if first else "The settings are right.")
    kind = env.get("DEVICE_BACKEND", "sim")
    guide = f"{DOCS}/{next((s[2] for s in configure.SWITCHES if s[1] == kind), 'deploy')}.md"

    # The switch's address
    host = env.get(envfile.own_name(kind, "HOST")) if kind in envfile.PREFIX else None
    reached = None
    if host and kind not in ("snmp", "netgear_nsdp"):
        if kind == "cisco" and env.get("CISCO_READ") == "snmp":
            port = 22   # SSH is the TCP service used alongside SNMP.
        else:
            port = int(env.get(envfile.own_name(kind, "PORT")) or PORTS.get(kind, 80))
        reached = reach(host, port)
        if reached:
            out.bad(f"The switch at {host} (port {port}): {reached}.", plain_switch(reached, guide, out.words))
        else:
            out.ok(f"The switch answers at {host}.")

    # The agent
    beat = changes.read(os.path.join(folder, "heartbeat"))
    age = time.time() - beat.get("time", 0)
    if not beat or age > LATE:
        out.bad("dragoman is not running." if not beat else f"dragoman has not run for {ago(age)}.",
                out.words["start later" if reached else "start"])
        return
    out.ok("dragoman is running.")
    problem = beat.get("problem")       # after ten minutes, or before the first reading, this only says "unreachable"
    failing = problem if problem and "REFUSED" in problem else beat.get("switch") or problem
    if failing and not reached:
        out.bad(f"dragoman cannot read the switch: {failing}", plain_switch(failing, guide, out.words))
    elif not failing:
        out.ok("dragoman can read the switch.")

    # The controller
    url = env.get("INFORM_URL") or ""
    parts = urllib.parse.urlsplit(url)
    inform, adopted = str(beat.get("inform")), changes.read(os.path.join(folder, "state.json")).get("adopted") is True
    if inform == "no answer":
        why = reach(parts.hostname, parts.port or 80) or "it did not answer the last time"
        out.bad(f"The controller at {url}: {why}.", out.words["inform"])
        return
    if inform.startswith("not informing"):
        out.note(f"dragoman is not reporting to UniFi right now ({inform.partition(': ')[2]}), so UniFi shows the switch as offline.")
        return
    if not adopted:
        out.bad("UniFi sees the switch but has not adopted it yet." if inform.startswith("HTTP 4") or inform == "HTTP 200" else "UniFi has not adopted the switch yet.",
                "Open UniFi, find the switch under Devices, and press Adopt. If it isn't there, check that this is the right controller and the right site.")
        return
    if inform == "HTTP 400":
        out.bad("UniFi does not know this switch any more.", out.words["forgotten"].format(folder=folder))
        return
    out.ok("UniFi has adopted the switch and is connected to it." if inform == "HTTP 200" else f"UniFi has adopted the switch. Its last answer: {inform}.")

    # What UniFi wants
    apply = envfile.own_name(kind, "APPLY") if kind in envfile.PREFIX else ""
    only = env.get(envfile.own_name(kind, "READ_ONLY")) == "1" if kind in envfile.PREFIX else False
    if apply not in settings.BY_NAME or only:
        out.note("dragoman only shows this switch: what you change in UniFi does not reach it." + ("" if apply not in settings.BY_NAME else out.words["on after read only"]))
        return
    on, seen = env.get(apply) == "1", changes.read(os.path.join(folder, polled.PENDING))
    words = [changes.plain(str(w)) for w in seen.get("differs") or []]
    if words and (seen.get("held") or not on):
        out.note("UniFi and the switch have different settings:")
        for w in words[:changes.SHOWN]:
            out.more(w)
        if len(words) > changes.SHOWN:
            out.more(f"and {len(words) - changes.SHOWN} more, in the log")
    if words and seen.get("held"):
        out.todo.append(f"Change these ports in UniFi to match the switch, or let dragoman copy them: {DOCS}/setup.md#copying-the-port-settings-into-unifi\n"
                        "      Until then nothing from UniFi reaches the switch.")
    elif words and on:
        out.bad("A change from UniFi has not reached the switch yet.", out.words["waiting"])
    elif seen and not words:
        out.ok("UniFi and the switch have the same settings.")
    if on:
        out.ok("Changes are on: what you change in UniFi is changed on the switch.")
    else:
        out.note("Changes are off: what you change in UniFi does not reach the switch." + out.words["on"])


def ago(seconds):
    return f"{int(seconds // 60)} minutes" if seconds < 7200 else f"{int(seconds // 3600)} hours" if seconds < 172800 else f"{int(seconds // 86400)} days"


def main():
    folder, env, out = os.environ.get("STATE_DIR") or "/state", dict(os.environ), Report()
    env["STATE_DIR"] = folder
    configure.show("How dragoman is doing:\n")
    try:
        look(folder, env, out)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        out.bad(f"This could not be checked ({type(exc).__name__}).", out.words["log"])
    if not out.todo:
        configure.show("\nNothing to put right.")
        return 0
    configure.show("\nWhat to do:\n")
    for i, text in enumerate(dict.fromkeys(out.todo), start=1):
        configure.show(f"  {i}.  {text}")
    configure.show(f"\nStill stuck? {DOCS}/check.md")
    return 1


if __name__ == "__main__":
    sys.exit(main())

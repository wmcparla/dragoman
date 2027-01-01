"""What the agent tells the web page (web.py) about the switch's ports: the last reading and, where the backend compares configs,
each port's name and VLANs as read from the switch. Written only when there is a page (WEB_PORT). Both files have names of ports, so
they are not part of a report (facts.py)."""

import json
import logging
import os
import time

import portcfg

log = logging.getLogger("dragoman.live")
PORTS, CONFIG = "ports.json", "config.json"


def on():
    return bool(os.environ.get("WEB_PORT"))


def _write(state_dir, name, data):
    path = os.path.join(state_dir, name)
    try:
        with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({"time": int(time.time()), **data}, fh)
        os.replace(path + ".tmp", path)
    except (OSError, TypeError, ValueError) as exc:      # the page does without; the agent does not depend on it
        log.debug("%s: %s", path, exc)


def ports(state_dir, body):
    """After an inform was built: the ports as UniFi is told about them."""
    if not on():
        return
    rows = [r for r in body.get("port_table") or [] if isinstance(r, dict) and "port_idx" in r]
    _write(state_dir, PORTS, {"ports": [
        {"n": r["port_idx"], "name": str(r.get("name") or ""), "up": bool(r.get("up")), "on": r.get("enable") is not False,
         "speed": r.get("speed") if r.get("up") else 0, "media": str(r.get("media") or ""), "uplink": bool(r.get("is_uplink")),
         "clients": r.get("mac_table_count") or 0, "poe": str(r.get("poe_power") or "")} for r in rows]})


def config(state_dir, live, applies):
    """After the switch's own config was read (polled.py)."""
    if not on():
        return
    _write(state_dir, CONFIG, {"applies": bool(applies), "ports": {
        str(n): {"name": p.name or "", "native": p.native, "tagged": "all" if p.tagged == portcfg.ALL else sorted(p.tagged)}
        for n, p in live.ports.items()}})

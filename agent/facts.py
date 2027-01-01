"""What the agent knows about its switch, for a hardware report its owner may choose to send (report.py, docs/report.md).

STATE_DIR/report.json holds facts from a fixed list: the switch's model and firmware, how many ports of which kind and speed,
which readings it gives, and how often each kind of change was made and read back as right. No address, MAC, serial number or
name of a port, VLAN or device is ever put in, so nothing has to be taken out later. Nothing is sent anywhere.
"""

import collections
import json
import logging
import os
import re
import time

import settings

log = logging.getLogger("dragoman.report")
NAME = "report.json"
SAVE_EVERY = 600          # seconds between saves when nothing but the running time is new
STEP_MAX = 120            # the most seconds one inform adds to the time without a problem
REMIND_AFTER = 7 * 86400  # seconds without a problem before the log says once that a report would help


def clean(text):
    """A word from the switch, made safe to print and to put in Markdown."""
    return re.sub(r" +", " ", re.sub(r"[^A-Za-z0-9 ._()/+,-]", "", str(text or ""))).strip()[:60]


def ports_of(table):
    """[[kind, Mbit/s or 0 without a link, how many]] of the inform's port table."""
    seen = collections.Counter((clean(r.get("media")), int(r.get("speed") or 0) if r.get("up") else 0) for r in table)
    return [[*key, n] for key, n in sorted(seen.items())]


def readings_of(ports, body):
    """{reading: whether the switch gave it, in what the controller was last told}"""
    table = body.get("port_table") or []
    return {"link speeds": any(r.get("up") and r.get("speed") for r in table),
            "traffic": any(r.get("rx_bytes") or r.get("tx_bytes") for r in table),
            "clients": any(r.get("mac_table") for r in table),
            "neighbours (LLDP)": bool(body.get("lldp_table")),
            "spanning tree": any(r.get("stp_role") not in (None, "", "disabled") for r in table),
            "PoE power": any(float(r.get("poe_power") or 0) > 0 for r in table),
            "temperature": bool(ports.environment().get("has_temperature")),
            "uptime": "uptime" in ports.system()}


def options(env):
    """The names of the settings that are switched on. Never a value."""
    return sorted(s.name for s in settings.SPEC if s.check is settings.flag and env.get(s.name) == "1")


class Facts:
    def __init__(self, state_dir, env, model):
        self.path = os.path.join(state_dir, NAME)
        self.on = env.get("DEVICE_BACKEND", "sim") != "sim"
        self.now = {"version": clean(env.get("DRAGOMAN_VERSION") or "dev"), "backend": clean(env.get("DEVICE_BACKEND")),
                    "shown_as": clean(model), "options": options(env)}
        try:
            with open(self.path) as fh:
                old = json.load(fh)
            self.kept = {"switch": [str(x) for x in old["switch"]][:2], "clean": float(old["clean"]), "problems": int(old["problems"]),
                         "changes": {str(k): int(n) for k, n in old["changes"].items()}, "reminded": old["reminded"] is True}
            if old.get("backend") != self.now["backend"]:
                raise ValueError("another kind of switch")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.kept = self.fresh(["", ""])
        self._last = self._saved = self._bad = None
        self._counted = 0

    @staticmethod
    def fresh(switch):
        return {"switch": switch, "clean": 0.0, "problems": 0, "changes": {}, "reminded": False}

    def seen(self, ports, body, now=None):
        """After every inform that could be built. Must not raise: the agent does not depend on it."""
        if not self.on:
            return
        try:
            self._seen(ports, body, time.monotonic() if now is None else now)
        except Exception as exc:
            if str(exc) != self._bad:
                log.info("facts for a report not kept: %s", exc)
            self._bad = str(exc)

    def _seen(self, ports, body, now):
        switch = [clean(x) for x in ports.hardware()]
        old = self.kept["switch"]
        switch = [new or was for new, was in zip(switch, old)]       # a backend may learn one of them later
        if any(was and new != was for new, was in zip(switch, old)):   # what was proven was on the old switch or firmware
            self.kept = self.fresh(switch)
        self.kept["switch"] = switch
        if self._last is not None:
            self.kept["clean"] += min(max(now - self._last, 0), STEP_MAX)
        self._last = now
        for kind, n in ports.proven.items():
            self.kept["changes"][kind] = self.kept["changes"].get(kind, 0) + n
        news = bool(ports.proven)
        ports.proven.clear()
        if not self.kept["reminded"] and (self.kept["changes"] or self.kept["clean"] >= REMIND_AFTER):
            self.kept["reminded"] = news = True
            log.info("this switch works with dragoman so far. If you like, tell the project: %s writes "
                     "the report and shows it to you. Nothing is sent by itself (docs/report.md)",
                     "the web page" if os.environ.get("WEB_PORT") else "`python report.py` in this container")
        if news or self._saved is None or now - self._saved >= SAVE_EVERY:
            self._save({**self.now, **self.kept, "adopted": body.get("default") is False,
                        "ports": ports_of(body.get("port_table") or []), "readings": readings_of(ports, body),
                        "applies": getattr(ports, "apply_enabled", None), "counts": ports.counts_changes})
            self._saved = now

    def trouble(self):
        """The switch behind the agent is not served (Backend.problem())."""
        if self._last is not None:      # once for each time it stopped working
            self.kept["problems"] += 1
            self.kept["clean"] = 0.0
        self._last = None

    def _save(self, facts):
        with open(os.open(self.path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(facts, fh, indent=1)
        os.replace(self.path + ".tmp", self.path)

"""The web page's guided test (docs/web.md): somebody changes the name and the VLAN of an unused port in UniFi and puts them back, and
this watches what the agent reads from the switch (live.py). It changes nothing itself, on the switch or in UniFi.

The result is kept for the hardware report (report.py), without the port's number or any name.
"""

import json
import os
import threading
import time

import changes
import live
import portcfg

NAME = "guided.json"
FRESH = 180          # seconds: the agent reads the switch's config once a minute
LATE = 180           # seconds after which the page says that something does not arrive
LASTS = 3600         # seconds until a test nobody finishes is over
STEPS = ("name", "vlan", "back")


def fresh(folder, name, now=None):
    """What the agent wrote lately, or {}."""
    got = changes.read(os.path.join(folder, name))
    ok = isinstance(got.get("time"), (int, float)) and (time.time() if now is None else now) - got["time"] <= FRESH
    return got if ok else {}


def protected(env):
    """The ports the settings keep from being changed."""
    out = set()
    for name, value in env.items():
        if name.endswith("_PROTECT") and value:
            try:
                out |= portcfg.port_numbers(value)
            except ValueError:
                pass
    return out


def uplinks(env):
    return {int(v) for k, v in env.items() if k.endswith("_UPLINK") and v and v.isascii() and v.isdigit()}


def candidates(folder, env, now=None):
    """(the ports a test may use, why there are none)"""
    config, table = fresh(folder, live.CONFIG, now), fresh(folder, live.PORTS, now)
    if changes.read(os.path.join(folder, "state.json")).get("adopted") is not True:
        return [], "UniFi hasn't adopted the switch yet."
    if not config or not table:
        return [], "dragoman hasn't read the switch's settings in the last few minutes. With some kinds of switch it never does. In that case, test a change yourself and describe it in the report."
    if not config.get("applies"):
        return [], "Changes are off, so what you change in UniFi doesn't reach the switch. Turn them on first, under Changes."
    if (changes.pending(folder) or {}).get("held"):
        return [], "UniFi and the switch have different settings, so dragoman doesn't change anything yet. Status shows the differences."
    no = protected(env) | uplinks(env)
    found = [r["n"] for r in table.get("ports") or [] if not r["up"] and not r["uplink"] and r["n"] not in no and str(r["n"]) in config["ports"]]
    return found, "" if found else "There is no free port: each one is in use, protected, or leads to your router. Unplug something you can do without, and wait a minute."


def named(folder, port):
    """Whether the port has a name on the switch."""
    return bool(((fresh(folder, live.CONFIG).get("ports") or {}).get(str(port)) or {}).get("name"))


def suggested(folder, ports):
    """Of these ports the first with a name on the switch, which can be put back whole; otherwise the first."""
    return next((n for n in ports if named(folder, n)), ports[0] if ports else None)


class Guided:
    def __init__(self, folder):
        self.folder, self.lock, self.now = folder, threading.Lock(), None

    def start(self, port, env):
        """ValueError says why not."""
        ports, why = candidates(self.folder, env)
        if port not in ports:
            raise ValueError(why or "That port can't be used for the test.")
        with self.lock:
            was = fresh(self.folder, live.CONFIG)["ports"][str(port)]
            self.now = {"port": port, "was": was, "started": time.time(), "since": time.time(), "name": "", "vlan": "", "back": "", "left": False}

    def skip(self):
        """This step cannot be done here, such as the VLAN without a second network in UniFi."""
        with self.lock:
            step = self._step()
            if step:
                self._done(step, "no" if step == "back" else "skipped")

    def stop(self):
        with self.lock:
            self.now = None

    def _step(self):
        return next((s for s in STEPS if not self.now[s]), None) if self.now else None

    def _done(self, step, result):
        self.now[step], self.now["since"] = result, time.time()
        # Nothing was changed, or only the name of a port that had none: UniFi's own name for a port replaces no name on a switch
        # (most guides say so), so there is nothing to wait for.
        if step != "back" and self.now["name"] and self.now["vlan"] and not (self.now["vlan"] == "worked" or self.now["name"] == "worked" and self.now["was"]["name"]):
            self.now["back"] = "skipped"
        if not self._step():
            self._keep()

    def look(self):
        """What the page shows of it; None without a test."""
        with self.lock:
            if not self.now:
                return None
            t, step = self.now, self._step()
            if step and time.time() - t["started"] > LASTS:
                self.now = None
                return None
            config, table = fresh(self.folder, live.CONFIG), fresh(self.folder, live.PORTS)
            have = (config.get("ports") or {}).get(str(t["port"]))
            if have and step:
                same = {"name": have["name"] == t["was"]["name"], "vlan": (have["native"], have["tagged"]) == (t["was"]["native"], t["was"]["tagged"])}
                # Somebody may change both at once, or the second before the first.
                for s in ("name", "vlan"):
                    if not t[s] and not same[s]:
                        self._done(s, "worked")
                if self._step() == "back" and same["vlan"] and (same["name"] or not t["was"]["name"]):
                    t["left"] = not same["name"]
                    self._done("back", "worked")
                step = self._step()
            row = next((r for r in table.get("ports") or [] if r["n"] == t["port"]), {})
            return {"port": t["port"], "was": t["was"], "have": have, "step": step, **{s: t[s] for s in STEPS}, "left": t["left"] or t["back"] == "skipped" and t["name"] == "worked", "read": config.get("time"),
                    "late": bool(step) and time.time() - t["since"] > LATE, "linked": bool(row.get("up")), "stale": not have}

    def _keep(self):
        switch = changes.read(os.path.join(self.folder, "report.json")).get("switch")
        path = os.path.join(self.folder, NAME)
        with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({"time": int(time.time()), "switch": switch, **{s: self.now[s] for s in STEPS}, "left": self.now["left"]}, fh)
        os.replace(path + ".tmp", path)


def result(folder, facts):
    """The last finished test, when it was on the switch and firmware of this report."""
    kept = changes.read(os.path.join(folder, NAME))
    return kept if kept and kept.get("switch") == facts.get("switch") else None

#!/usr/bin/env python3
"""One step of setup for the web page (web.py), in a process of its own: the backends read their settings from the environment, some of
them when they are imported. It takes one JSON object on standard input and answers with one on standard output:

    {"do": "certificate" | "read" | "ports" | "controller" | "copy", "env": {...}, "folder": "...", ...}

It only reads from the switch and the controller (onboard.py). Passwords come in over standard input, never as an argument.
"""

import json
import logging
import os
import sys

import controller_api
import discover
import onboard


def seen_words(env, seen):
    kind = env["DEVICE_BACKEND"]
    return {"env": env, "uplink": seen.uplink, "model": env.get("DEVICE_MODEL_DISPLAY", ""), "list": env.get(onboard.PORTS.get(kind), ""),
            "ports": [{"n": n, "name": name, "speed": speed, "up": bool(speed), "clients": clients} for n, name, speed, clients in seen.ports]}


def step(ask):
    env, folder, do = dict(ask.get("env") or {}), ask.get("folder"), ask["do"]
    if do == "certificate":
        return {"certificate": onboard.fingerprint(ask["host"], folder)}
    if do == "read":
        onboard.credentials(env, ask["user"], ask["password"], ask["enable"])
        seen = onboard.read(env, folder)
        env["DEVICE_HOSTNAME"] = onboard.name_of(env, folder) if env["DEVICE_BACKEND"] == "routeros" else env["DEVICE_BACKEND"].replace("_", "-")
        return seen_words(env, seen)
    if do == "ports":
        return seen_words(env, onboard.relist(env, folder, ask["ports"]))
    if do == "controller":
        unifi = onboard.controller(ask["url"])
        found = onboard.console(ask["url"]) if ask["web"] else None
        return {"unifi": unifi, "web": found and dict(zip(("url", "console", "name", "pin"), found))}
    if do == "copy":
        given = ask["given"]
        sites = onboard.sites(given)
        if not given.get("CONTROLLER_SITE"):
            if len(sites) > 1:
                return {"sites": sites}
            if sites and sites[0][0] != "default":
                given["CONTROLLER_SITE"] = sites[0][0]
        elif given["CONTROLLER_SITE"] not in [name for name, _ in sites]:
            raise ValueError("the controller has no such site")
        return {"given": given, "missing": sorted(onboard.lacking(env, folder, onboard.networks(given)))}
    raise ValueError("no such step")


def main():
    logging.disable(logging.CRITICAL)      # the parts used here log for the agent
    os.umask(0o077)
    out, sys.stdout = sys.stdout, sys.stderr          # nothing else may get in between
    try:
        got = step(json.load(sys.stdin))
    except (discover.Stop, controller_api.APIError, ValueError) as exc:
        got = {"error": str(exc)}
    except OSError as exc:
        got = {"error": str(exc), "silent": True}
    except Exception as exc:
        got = {"error": f"something went wrong in dragoman itself ({type(exc).__name__}); please open an issue"}
    json.dump(got, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Set up a container for one switch by questions (docs/setup.md). MikroTik on RouterOS only, so far.

    docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/out" ghcr.io/wmcparla/dragoman python configure.py

It writes compose.yaml and the state folder with switch.env into /out, an empty folder of that switch's own. It only reads
from the switch, leaves changes off, and writes nothing before the last question is answered.
"""

import getpass
import http.client
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import urllib.parse

import discover
import envfile
import pin
import portcfg
import settings

OUT = "/out"
IMAGE = "ghcr.io/wmcparla/dragoman"
DOCS = "https://github.com/wmcparla/dragoman/blob/main/docs"
TIMEOUT = 10

PREPARE = """
The switch does not take the connection yet. In its terminal (WinBox: New Terminal), with a password of your own
in place of ... and this computer's address in place of 192.0.2.5:

  /certificate/add name=rest-ca common-name=rest-ca days-valid=3650 key-usage=key-cert-sign,crl-sign
  /certificate/sign rest-ca
  /certificate/add name=rest common-name={host} days-valid=3650 key-usage=digital-signature,key-encipherment,tls-server
  /certificate/sign rest ca=rest-ca
  /ip/service/set www-ssl certificate=rest disabled=no tls-version=only-1.2
  /user/group/add name=dragoman policy=read,write,test,api,rest-api
  /user/add name=dragoman group=dragoman address=192.0.2.5/32 password=...

More: {docs}/routeros.md#setting-up-the-switch
"""

COMPOSE = """# Written by dragoman's configure.py. The settings are in state/switch.env: edit it, then `docker compose restart`.
services:
  dragoman:
    image: {image}
    restart: unless-stopped
{user}    read_only: true                 # all state is in /state
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    volumes: ["./state:/state"]     # the settings with the password, and the adoption: keep it, and keep it private
    logging:
      driver: local
      options: {{max-size: 10m, max-file: "3"}}
"""

ENV = """# This switch's settings, read at every start ({docs}/deploy.md). No quotes around values.
DEVICE_BACKEND=routeros
DEVICE_HOSTNAME={name}
# An unprivileged port inside the container.
DEVICE_SSH_PORT=2222
INFORM_URL={inform}
ROUTEROS_HOST={host}
ROUTEROS_USER={user}
ROUTEROS_PW={password}
ROUTEROS_UPLINK={uplink}
# 0: only log what would change. Set 1 once that looks right ({docs}/routeros.md).
ROUTEROS_APPLY=0
"""


class Quit(Exception):
    """Setup ends here, with the reason."""


def show(text=""):
    """Print, without what a switch could put into a name to steer the terminal."""
    print("".join(c for c in str(text) if c == "\n" or c.isprintable()))


def ask(words, check, default=None, read=None):
    """Ask until check() takes the answer; what it returns."""
    while True:
        got = (read or input)(f"{words}{f' [{default}]' if default else ''}: ")
        got = got if read else got.strip()
        try:
            return check(got or default or "")
        except ValueError as exc:
            show(f"  {exc}")


def yes(words, default):
    def check(text):
        if text.lower() not in ("y", "yes", "n", "no"):
            raise ValueError("y or n")
        return text.lower()[0] == "y"
    return ask(words, check, default)


# --- the answers ---------------------------------------------------------------------------------------------------

def address(text):
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,252}[A-Za-z0-9])?", text):
        raise ValueError("an IP address or a host name")
    if re.fullmatch(r"[0-9.]+", text):
        settings.ipv4(text)      # a slip in a number, not a name
    return text


def inform_url(text):
    """The controller's inform URL from its address, or from the URL itself."""
    url = text if "://" in text else f"http://{address(text)}:8080/inform"
    settings.inform_url(url)
    return url


def login_name(text):
    if not text or text != text.strip() or not text.isprintable():
        raise ValueError("the name of the login")
    return text


def secret(text):
    if not text or text != text.strip() or not text.isprintable():
        raise ValueError("a password without a space at either end")
    return text


# --- the switch and the controller ------------------------------------------------------------------------------------

def fingerprint(host, folder):
    """The certificate the switch presents, pinned in `folder`. Nothing is sent to it. OSError when there is none."""
    pins = pin.Pins(folder, repin=False, repin_var="ROUTEROS_REPIN")
    conn = pins.https(host, 443, TIMEOUT)
    try:
        conn.connect()
    finally:
        conn.close()
    return next(p["fingerprint"] for p in pins.pins.values())


def name_of(env, folder):
    """The switch's own name, when it can be a host name."""
    try:
        rest = discover.connection(env, folder)
        name = rest("GET", "/system/identity").get("name") or ""
    except (OSError, ValueError, AttributeError):
        name = ""
    return name if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}", name) else "mikrotik"


def likely_uplink(env, folder):
    """The port the agent would take for the uplink, or None."""
    import routeros
    with tempfile.TemporaryDirectory() as scratch:
        shutil.copy(os.path.join(folder, "pins.json"), scratch)
        before = dict(os.environ)
        os.environ.update(env, ROUTEROS_READ_ONLY="1")
        try:
            backend = routeros.RouterOSBackend(scratch)
            backend.tick()
            return next((r["port_idx"] for r in backend.table() if r.get("is_uplink")), None)
        except (OSError, ValueError, KeyError):
            return None
        finally:
            os.environ.clear()
            os.environ.update(before)


def controller(url):
    """Whether what answers at the inform port is a UniFi controller. OSError when nothing does."""
    parts = urllib.parse.urlsplit(url)
    kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = kind(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), timeout=TIMEOUT)
    try:
        conn.request("GET", "/status")
        return json.loads(conn.getresponse().read(65536))["meta"]["rc"] == "ok"
    except (http.client.HTTPException, ValueError, KeyError, TypeError):
        return False
    finally:
        conn.close()


# --- the conversation -------------------------------------------------------------------------------------------------

def free(out):
    """`out` is a folder this can write to, without a setup in it."""
    if not os.path.isdir(out):
        raise Quit(f"No folder is mounted at {out}. Start it as {DOCS}/setup.md says, in a new folder for this switch.")
    there = [n for n in ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml", "state") if os.path.lexists(os.path.join(out, n))]
    if there:
        raise Quit(f"This folder already has {' and '.join(there)}. Each switch needs a folder of its own; nothing was changed.")
    if not os.access(out, os.W_OK | os.X_OK):
        raise Quit(f"User {os.getuid()} cannot write to this folder. Did you leave out --user \"$(id -u):$(id -g)\"?")


def connect(folder):
    """Ask for the switch until it answers; its address."""
    host = None
    while True:
        host = ask("The switch's IP address", address, host)
        try:
            shown = fingerprint(host, folder)
        except OSError as exc:
            show(f"  No secure connection to {host} ({exc}).")
            show(PREPARE.format(host=host, docs=DOCS))
            if not yes("Try again", "y"):
                raise Quit("Nothing was written.") from None
            continue
        show(f"  It answers, with {shown}")
        show("  From now on only this certificate is accepted.")
        return host


def sign_in(env, folder):
    """Ask for the login until the switch takes it, and find out the rest. Fills in `env`."""
    given, quiet = dict(env), lambda text: None
    while True:
        env.clear()
        env.update(given, ROUTEROS_USER=ask("Its user name", login_name, "dragoman"),
                   ROUTEROS_PW=ask("Its password (not shown)", secret, read=getpass.getpass))
        try:
            discover.complete(env, folder, quiet, lambda rest, say: discover.patiently(rest, say, tries=1))
            return
        except discover.Stop as exc:
            show(f"  {exc}")
            if "refused the login" not in str(exc) or not yes("Try again", "y"):
                raise Quit("Nothing was written.") from None


def uplink(env, folder):
    ports = portcfg.expand_ports(env["ROUTEROS_PORTS"], bare=True)
    show(f"\nIn UniFi it will be a {env['DEVICE_MODEL_DISPLAY']}, with these ports:\n")
    for i, name in enumerate(ports, start=1):
        show(f"  {i:>3}  {name}")
    show("\nA port that is missing is not in the switch's bridge.")

    def check(text):
        if not re.fullmatch(r"[0-9]{1,3}", text) or not 1 <= int(text) <= len(ports):
            raise ValueError(f"a number from 1 to {len(ports)}")
        return str(int(text))
    likely = likely_uplink(env, folder)
    return ask("Which number leads to your router", check, str(likely) if likely else None)


def informs():
    url = None
    while True:
        url = ask("\nYour UniFi controller's IP address", inform_url, url)
        try:
            unifi = controller(url)
        except OSError as exc:
            show(f"  Nothing answers at {url} ({exc}).")
            if yes("Use it all the same", "n"):
                return url
            continue
        show("  A UniFi controller answers." if unifi else "  Something answers, but it does not look like a UniFi controller.")
        if unifi or yes("Use it all the same", "n"):
            return url


def write(out, folder, env, version):
    """The settings into `folder`, `folder` to its place, and the compose file last."""
    text = ENV.format(docs=DOCS, name=env["DEVICE_HOSTNAME"], inform=env["INFORM_URL"], host=env["ROUTEROS_HOST"], user=env["ROUTEROS_USER"],
                      password=env["ROUTEROS_PW"], uplink=env["ROUTEROS_UPLINK"])
    found = envfile.parse(text)[0]
    with open(os.path.join(folder, discover.NAME)) as fh:
        errors = settings.validate(json.load(fh)["settings"] | found)[0]
    if errors:
        raise Quit("These settings would not start: " + "; ".join(errors))
    with open(os.open(os.path.join(folder, envfile.NAME), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        fh.write(text)
    uid, user = os.getuid(), ""
    if uid == 0:         # the container runs as the image's own user, never as root
        for name in ("", *os.listdir(folder)):
            os.chown(os.path.join(folder, name), 1000, 1000)
    else:
        user = f'    user: "{uid}:{os.getgid()}"\n'
    os.rename(folder, os.path.join(out, "state"))
    tag = version if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(-rc\.[0-9]+)?", version) else "latest"
    with open(os.path.join(out, "compose.yaml"), "x") as fh:
        fh.write(COMPOSE.format(image=f"{IMAGE}:{tag}", user=user))


def talk(out, version):
    free(out)
    show("dragoman setup, for a MikroTik on RouterOS 7. It only reads from the switch, and writes to this folder at the end.\n"
         f"For any other switch, and for SwOS, start from an example: {DOCS}/deploy.md\n")
    folder = tempfile.mkdtemp(prefix=".setup-", dir=out)      # beside its place, so that a rename moves it there
    try:
        env = {"DEVICE_BACKEND": "routeros", "ROUTEROS_HOST": connect(folder)}
        sign_in(env, folder)
        env["DEVICE_HOSTNAME"] = name_of(env, folder)
        env["ROUTEROS_UPLINK"] = uplink(env, folder)
        env["INFORM_URL"] = informs()
        write(out, folder, env, version)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    show(f"""
Done: compose.yaml, and state/ with the settings and the password. Keep state/ private.

  1. Take a backup of the switch: /system/backup/save name=before-dragoman
  2. Start it:          docker compose up -d
  3. Read its log:      docker compose logs -f
  4. Adopt "{env['DEVICE_HOSTNAME']}" in UniFi, and set its ports there as the switch has them now.

Nothing on the switch is changed until you set ROUTEROS_APPLY=1 in state/switch.env and run `docker compose restart`.
For another switch, run this again in another folder.""")


def main():
    logging.disable(logging.CRITICAL)      # the parts used here log for the agent
    os.umask(0o077)
    try:
        talk(OUT, os.environ.get("DRAGOMAN_VERSION") or "dev")
        return 0
    except Quit as exc:
        show(f"\n{exc}")
    except (KeyboardInterrupt, EOFError):
        show("\nStopped. Nothing was written." + ("" if sys.stdin.isatty() else " It needs a terminal: docker run -it"))
    except OSError as exc:
        show(f"\nThe files could not be written ({exc}).")
    return 1


if __name__ == "__main__":
    sys.exit(main())

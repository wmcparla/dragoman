#!/usr/bin/env python3
"""Set up a container for one switch by questions (docs/setup.md).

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

import controller_api
import discover
import envfile
import pin
import portcfg
import settings

OUT = "/out"
IMAGE = "ghcr.io/wmcparla/dragoman"
DOCS = "https://github.com/wmcparla/dragoman/blob/main/docs"
TIMEOUT = 10

# (what it is called, DEVICE_BACKEND, its guide, settings to begin with). Not here: netgear_nsdp (it answers one source port only,
# which a container's network may change), and what logs in another way.
SWITCHES = (("MikroTik on RouterOS 7", "routeros", "routeros", {}),
            ("MikroTik on SwOS (CRS3xx, CSS3xx, CSS106)", "swos_full", "swos_full", {}),
            ("MikroTik on SwOS Lite (CSS610 and the like)", "swos", "swos", {}),
            ("TP-Link Easy Smart (TL-SG108E and the like)", "tplink", "tplink", {}),
            ("Zyxel GS1200", "zyxel", "zyxel", {}),
            ("Netgear GS308Ev4", "netgear_web", "netgear_web", {}),
            ("Horaco, Sodola, keepLINK and the like, 2.5G with a web page", "horaco", "horaco", {"HORACO_READ_ONLY": "1"}),
            ("RTLPlayground firmware", "rtlplayground", "rtlplayground", {}),
            ("Ubiquiti EdgeSwitch", "edgeswitch", "edgeswitch", {"EDGESWITCH_SAVE": "0"}),
            ("Brocade or Ruckus ICX", "fastiron", "fastiron", {"FASTIRON_SAVE": "0"}),
            ("Cisco Catalyst 3850 or 3650, on IOS XE", "cisco", "cisco", {"CISCO_SAVE": "0"}),
            ("Juniper EX or QFX with the newer command line (ELS)", "junos", "junos", {}),
            ("Cisco SG350, SG550 and the like", "sg350", "sg350", {"SG350_SAVE": "0"}),
            ("Dell N-Series on DNOS 6 (N1500, N2000, N3000)", "dellos6", "dellos6", {"DELLOS6_SAVE": "0"}),
            ("Any other with SNMP, only shown (TP-Link Omada, Netgear, older Catalysts)", "snmp", "snmp", {}))
# The setting with the list of ports, for the switches where it can be put right by hand.
PORTS = {**discover.LISTED, "routeros": "ROUTEROS_PORTS"}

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
DEVICE_BACKEND={kind}
DEVICE_HOSTNAME={name}
# An unprivileged port inside the container.
DEVICE_SSH_PORT=2222
INFORM_URL={inform}
"""
APPLY = """# 0: only log what would change. `python changes.py` in the container turns it on, with some checks ({docs}/changes.md).
{apply}=0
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


def own(kind, part):
    """The switch's own setting for "HOST", "USER", "PW", "UPLINK" or "BRIDGE", or None when it has none."""
    name = envfile.own_name(kind, part)
    return name if name in settings.BY_NAME else None


def choose():
    show("Which switch is it?\n")
    for i, (words, *_) in enumerate(SWITCHES, start=1):
        show(f"  {i:>2}  {words}")
    show(f"\nAnother one, or an access point: https://github.com/wmcparla/dragoman#does-it-work-with-my-switch\n")
    return SWITCHES[ask("Its number", number(len(SWITCHES))) - 1]


def number(most):
    def check(text):
        if not re.fullmatch(r"[0-9]{1,3}", text) or not 1 <= int(text) <= most:
            raise ValueError(f"a number from 1 to {most}")
        return int(text)
    return check


def connect(folder, kind):
    """The switch's address. RouterOS is asked for its certificate first, before there is a password to send."""
    host = None
    while True:
        host = ask("The switch's IP address", address, host)
        if kind != "routeros":
            return host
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


def sign_in(env, folder, guide):
    """Ask for the login until the switch takes it, and find out the rest. Fills in `env`; what the switch looks like."""
    kind = env["DEVICE_BACKEND"]
    kind_ports = PORTS.get(kind)
    given, name = dict(env), {"routeros": "dragoman", "junos": "dragoman"}.get(kind, "admin")
    password = secret if kind != "swos_full" else lambda text: text and secret(text)     # SwOS ships without one
    while True:
        env.clear()
        env.update(given)
        if own(kind, "USER"):
            name = env[own(kind, "USER")] = ask("Its user name", login_name, name)
        words = "Its read-only SNMP community" if kind == "snmp" else "Its password"
        env[own(kind, "PW")] = ask(f"{words} (not shown)", password, read=getpass.getpass)
        enable = envfile.own_name(kind, "ENABLE_PW")
        if enable in settings.BY_NAME:
            again = ask("Its enable password, if it asks for one (not shown, Enter for none)", lambda t: t and secret(t), read=getpass.getpass)
            env.update({enable: again} if again else {})
        if settings.BY_NAME[own(kind, "UPLINK")].required:
            env[own(kind, "UPLINK")] = "1"           # until it is known
        show("  Reading the switch...")
        try:
            seen = discover.complete(env, folder, lambda text: None, lambda attempt, say: discover.patiently(attempt, say, tries=1))
            seen = seen or discover.patiently(lambda: discover.look(env, folder), lambda text: None, tries=1)
            if not kind_ports:
                return seen
            return agree(env, folder, seen, kind_ports)
        except discover.Stop as exc:
            show(f"  {exc}")
            show(f"  How to prepare it: {DOCS}/{guide}.md")
            show("  If you ask for help, send all of the message above: the part in brackets says the most.")
            if not yes("Try the login again", "y"):
                raise Quit("Nothing was written.") from None


def agree(env, folder, seen, setting):
    """Let somebody who sees the switch put right the ports that were found; the Look at the right ones."""
    routeros = env["DEVICE_BACKEND"] == "routeros"
    there = {name for _, name, _, _ in seen.ports}

    def check(text):
        settings.BY_NAME[setting].check(text)
        if routeros and (odd := [n for n in portcfg.expand_ports(text, bare=True) if n not in there]):
            raise ValueError(f"{', '.join(odd)}: not a port in the switch's bridge")
        return text
    while True:
        list_ports(seen)
        show("\nThose are the ports in the switch's bridge. To leave one out, type the list without it." if routeros else
             "\nThat should be every port on the front, in order. If not, type the list as the guide has it.")
        ports = ask("The ports", check, env[setting])
        if ports == env[setting]:
            return seen
        base = {k: v for k, v in env.items() if k not in ("DEVICE_MAC", "DEVICE_MODEL", "DEVICE_MODEL_DISPLAY", "DEVICE_SYSID")} | {setting: ports}
        os.remove(os.path.join(folder, discover.NAME))          # the model goes by the number of ports
        seen = discover.complete(base, folder, lambda text: None, lambda attempt, say: discover.patiently(attempt, say, tries=1))
        seen = seen or discover.patiently(lambda: discover.look(base, folder), lambda text: None, tries=1)
        env.update(base)


def list_ports(seen):
    show()
    for i, name, speed, clients in seen.ports:
        behind = f", {clients} device{'s' * (clients != 1)} behind it" if clients else ""
        link = f"{speed} Mbit/s{behind}" if speed else "no link"
        show(f"  {i:>3}  {name:<16} {link}")


def uplink(env, seen):
    show(f"\nIn UniFi it will be a {env['DEVICE_MODEL_DISPLAY']}.")
    if env["DEVICE_BACKEND"] not in PORTS:         # those have just been shown
        list_ports(seen)
    return str(ask("\nWhich number leads to your router", number(len(seen.ports)), str(seen.uplink) if seen.uplink else None))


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


def copying(env, folder):
    """Offer to let dragoman copy the switch's own port settings into UniFi (seed.py). The settings for it; empty for no."""
    show(f"""
A switch that is new in UniFi has every port at its defaults there. Somebody has to put in the names and VLANs it has now, port by port.
dragoman can do that for you once you have adopted it. For that it needs an administrator's key or login of your controller, which it keeps in
this folder. In UniFi it changes only this one device. More: {DOCS}/seed.md
""")
    if not yes("Let dragoman copy them", "y"):
        return {}
    host = urllib.parse.urlsplit(env["INFORM_URL"]).hostname
    found = controller_api.find(host)
    if not found:
        show(f"  No UniFi web interface was found at {host}, so this is left out. {DOCS}/seed.md has the settings for it.")
        return {}
    url, console, name, digest = found
    show(f"  Found {name} at {url}, with certificate sha256 {digest}")
    show("  From now on only this certificate is accepted.")
    while True:
        given = {"CONTROLLER_URL": url, "CONTROLLER_PIN": digest}
        if console:
            show('  Make a key in UniFi: Integrations (in some versions under Settings > Control Plane), "Create API Key".')
            given["CONTROLLER_API_KEY"] = ask("The API key (not shown)", secret, read=getpass.getpass)
        else:
            given["CONTROLLER_USER"] = ask("A local administrator's user name", login_name)
            given["CONTROLLER_PASS"] = ask("The password (not shown)", secret, read=getpass.getpass)
        try:
            api = controller_api.Controller.from_env(given)
            sites = api.sites()
            if len(sites) > 1:
                show("\n  Which site is the switch for?\n")
                for i, (_, words) in enumerate(sites, start=1):
                    show(f"  {i:>3}  {words}")
                site = sites[ask("\nIts number", number(len(sites))) - 1][0]
            else:
                site = sites[0][0] if sites else "default"
            if site != "default":
                given["CONTROLLER_SITE"] = site
            networks = controller_api.Controller.from_env(given).networks()
        except (controller_api.APIError, ValueError) as exc:
            show(f"  That did not work: {exc}")
            if yes("Try again", "y"):
                continue
            return {}
        show("  It works.")
        missing = sorted(lacking(env, folder, networks))
        if missing:
            one = len(missing) == 1
            show(f"\n  UniFi has no network for VLAN{'' if one else 's'} {', '.join(map(str, missing))}, which the switch uses. Create {'it' if one else 'them'} in UniFi "
                 "first (Settings > Networks);\n  a port in such a VLAN is not copied until then.")
        return given


def lacking(env, folder, networks):
    """The VLANs on the switch's ports that UniFi has no network for."""
    try:
        return (discover.vlans(env, folder) or set()) - set(networks)
    except (OSError, ValueError, KeyError):
        return set()             # a hint only


def write(out, folder, env, version, guide, extra):
    """The settings into `folder`, `folder` to its place, and the compose file last."""
    kind = env["DEVICE_BACKEND"]
    text = ENV.format(docs=DOCS, kind=kind, name=env["DEVICE_HOSTNAME"], inform=env["INFORM_URL"])
    mine = [own(kind, part) for part in ("HOST", "USER", "PW")] + [PORTS.get(kind), own(kind, "BRIDGE")] + [envfile.own_name(kind, "ENABLE_PW"), own(kind, "UPLINK")]
    lines = {name: env[name] for name in mine if name in env} | extra
    bad = [name for name, value in lines.items() if not str(value).isprintable()]
    if bad:      # a line break in a value would be a setting of its own
        raise Quit(f"{', '.join(bad)}: a value with a line break or a control character cannot be put in the settings file")
    text += "".join(f"{name}={value}\n" for name, value in lines.items())
    apply = envfile.own_name(kind, "APPLY")
    if apply in settings.BY_NAME:
        text += APPLY.format(docs=DOCS, apply=apply)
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
    show("dragoman setup. It only reads from the switch, and writes to this folder at the end.\n")
    _, kind, guide, extra = choose()
    show(f"First prepare the switch and take a backup of it: {DOCS}/{guide}.md\n")
    folder = tempfile.mkdtemp(prefix=".setup-", dir=out)      # beside its place, so that a rename moves it there
    try:
        env = {"DEVICE_BACKEND": kind, envfile.own_name(kind, "HOST"): connect(folder, kind)}
        seen = sign_in(env, folder, guide)
        env["DEVICE_HOSTNAME"] = name_of(env, folder) if kind == "routeros" else kind.replace("_", "-")
        env[own(kind, "UPLINK")] = uplink(env, seen)
        env["INFORM_URL"] = informs()
        copied = copying(env, folder) if kind != "snmp" else {}          # that one tells UniFi no names or VLANs
        extra = {**extra, **copied}
        write(out, folder, env, version, guide, extra)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    show(f"""
Done: compose.yaml, and state/ with the settings and the password. Keep state/ private.

  1. Start it:          docker compose up -d
  2. Read its log:      docker compose logs -f
  3. Adopt "{env['DEVICE_HOSTNAME']}" in UniFi{", and set its ports there as the switch has them now" if not copied else ""}.{
"""
     dragoman then copies its port settings there. The log says what it wrote, and what it could not.""" if copied else ""}

Nothing on the switch is changed until you turn changes on, once it looks right in UniFi{":  docker compose exec dragoman python changes.py" if envfile.own_name(kind, "APPLY") in settings.BY_NAME else "; this kind is only shown"}
When something is not right:  docker compose run --rm dragoman python check.py
The guide for this switch: {DOCS}/{guide}.md
To change a setting, edit state/switch.env and run `docker compose restart`. For another switch, run this again in another folder.""")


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

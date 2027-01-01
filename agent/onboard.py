"""Setting up a switch, without the questions: what the setup command (configure.py) and the web page (webprobe.py, web.py) share.

It only reads from the switch and the controller. `folder` is where the switch's identity and device.json go until setup is done.
"""

import http.client
import json
import os
import re
import urllib.parse

import controller_api
import discover
import envfile
import pin
import portcfg
import settings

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

ENV = """# This switch's settings, read at every start ({docs}/deploy.md). No quotes around values.
DEVICE_BACKEND={kind}
DEVICE_HOSTNAME={name}
INFORM_URL={inform}
"""
SSH = """# An unprivileged port inside the container.
DEVICE_SSH_PORT=2222
"""
APPLY = """# 0: only log what would change. The web page turns it on, or `python changes.py` in the container, with some checks ({docs}/changes.md).
{apply}=0
"""


class Quit(Exception):
    """Setup ends here, with the reason."""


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


def own(kind, part):
    """The switch's own setting for "HOST", "USER", "PW", "UPLINK" or "BRIDGE", or None when it has none."""
    name = envfile.own_name(kind, part)
    return name if name in settings.BY_NAME else None


def begin(kind, host):
    """The settings setup starts from."""
    return {"DEVICE_BACKEND": kind, envfile.own_name(kind, "HOST"): host}


def credentials(env, user, password, enable=""):
    """Put the login into `env`."""
    kind = env["DEVICE_BACKEND"]
    if own(kind, "USER"):
        env[own(kind, "USER")] = user
    env[own(kind, "PW")] = password
    if enable:
        env[envfile.own_name(kind, "ENABLE_PW")] = enable
    if settings.BY_NAME[own(kind, "UPLINK")].required:
        env[own(kind, "UPLINK")] = "1"           # until it is known


def read(env, folder):
    """Read the switch once and fill in `env` with what was found. Raises discover.Stop."""
    seen = discover.complete(env, folder, lambda text: None, lambda attempt, say: discover.patiently(attempt, say, tries=1))
    return seen or discover.patiently(lambda: discover.look(env, folder), lambda text: None, tries=1)


def port_check(kind, seen):
    """Checks a list of ports somebody typed for the switch that was `seen`; ValueError says what is wrong."""
    there = {name for _, name, _, _ in seen.ports}

    def check(text):
        settings.BY_NAME[PORTS[kind]].check(text)
        if kind == "routeros" and (odd := [n for n in portcfg.expand_ports(text, bare=True) if n not in there]):
            raise ValueError(f"{', '.join(odd)}: not a port in the switch's bridge")
        return text
    return check


def relist(env, folder, ports):
    """Read the switch again with this list of ports. `env` is changed only when that works."""
    base = {k: v for k, v in env.items() if k not in ("DEVICE_MAC", "DEVICE_MODEL", "DEVICE_MODEL_DISPLAY", "DEVICE_SYSID")} | {PORTS[env["DEVICE_BACKEND"]]: ports}
    path = os.path.join(folder, discover.NAME)
    os.replace(path, path + ".before")          # the model goes by the number of ports
    try:
        seen = read(base, folder)
    except discover.Stop:
        os.replace(path + ".before", path)
        raise
    os.remove(path + ".before")
    env.update(base)
    return seen


def console(inform):
    """What controller_api.find() says of the web interface beside this inform URL."""
    return controller_api.find(urllib.parse.urlsplit(inform).hostname)


def sites(given):
    """[(short name, the name people see)] for these CONTROLLER_ settings. controller_api.APIError or ValueError when they do not work."""
    return controller_api.Controller.from_env(given).sites()


def networks(given):
    return controller_api.Controller.from_env(given).networks()


def lacking(env, folder, networks):
    """The VLANs on the switch's ports that UniFi has no network for."""
    try:
        return (discover.vlans(env, folder) or set()) - set(networks)
    except (OSError, ValueError, KeyError):
        return set()             # a hint only


def settings_text(env, folder, extra, ssh=True):
    """The settings file for what setup found out. Quit when the agent would not start with it. Without `ssh` the agent listens on port 22."""
    kind = env["DEVICE_BACKEND"]
    text = ENV.format(docs=DOCS, kind=kind, name=env["DEVICE_HOSTNAME"], inform=env["INFORM_URL"]) + (SSH if ssh else "")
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
    return text

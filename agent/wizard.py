"""Setup on the web page (web.py, docs/web.md): what configure.py asks at a terminal, one step at a time. Each step that talks to the switch or
the controller runs in a process of its own (webprobe.py). Nothing is kept before the last step, and no password goes back to the browser."""

import hmac
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

import discover
import envfile
import onboard
import settings

PROBE = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "webprobe.py")]
PATIENCE = 240          # seconds one step may take
LASTS = 3600            # seconds until a setup nobody finishes is forgotten, with the passwords typed into it
PREFIX = ".setup-"


def text_of(body, name, most=2000):
    value = body.get(name, "")
    if not isinstance(value, str) or len(value) > most:
        raise ValueError(f"{name}: not a text")
    return value


def probe(ask):
    """webprobe.py's answer. ValueError when there is none."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR") or k.startswith(("PYTHON", "SSL_"))}
    try:
        done = subprocess.run(PROBE, input=json.dumps(ask).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=PATIENCE)
        return json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        raise ValueError("That took too long. Is the switch busy? Try again in a few minutes.") from None
    except ValueError:
        raise ValueError("Something went wrong in dragoman itself; please open an issue.") from None


def port_22():
    """Whether the agent can listen on port 22 here, where a controller on the same Docker network logs in to adopt it."""
    try:
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", 22))
        return True
    except OSError:
        return False


class Wizard:
    def __init__(self, folder, container):
        self.state_dir, self.container = folder, container
        self.busy, self.id, self.dir = threading.Lock(), None, None
        for name in os.listdir(folder):        # of a container that was stopped during setup
            if name.startswith(PREFIX):
                shutil.rmtree(os.path.join(folder, name), ignore_errors=True)

    def handle(self, do, body):
        steps = {"start": self.start, "address": self.address, "login": self.login, "ports": self.ports, "uplink": self.uplink,
                 "controller": self.controller, "copy": self.copy}
        if do not in steps:
            raise ValueError("no such step")
        if not self.busy.acquire(blocking=False):
            raise ValueError("dragoman is still busy with the step before. Wait a moment.")
        try:
            if do != "start":
                self.mine(body)
            return steps[do](body)
        finally:
            self.busy.release()

    def mine(self, body):
        if not self.id or not hmac.compare_digest(text_of(body, "id").encode(errors="replace"), self.id.encode()) or time.monotonic() - self.begun > LASTS:
            raise ValueError("This setup is over: it was started again, here or on another computer. Reload the page.")

    def ask(self, do, **more):
        """One probe. An error is told without the passwords that went in."""
        got = probe({"do": do, "folder": self.dir, **more})
        if "error" in got:
            for value in (more.get("password"), more.get("enable"), *(more.get("given") or {}).values()):
                if value and len(value) > 3:
                    got["error"] = got["error"].replace(value, "(hidden)")
        return got

    def start(self, body):
        found = [s for s in onboard.SWITCHES if s[1] == body.get("kind")]
        if not found:
            raise ValueError("Choose a switch from the list.")
        self.drop()
        _, self.kind, self.guide, self.extra = found[0]
        self.id, self.begun = secrets.token_urlsafe(24), time.monotonic()
        self.dir = tempfile.mkdtemp(prefix=PREFIX, dir=self.state_dir)
        self.given = self.env = self.seen = self.web = None
        self.copied, self.inform, self.port = {}, None, None
        kind = self.kind
        return {"id": self.id, "guide": f"{onboard.DOCS}/{self.guide}.md", "user": bool(onboard.own(kind, "USER")),
                "name": {"routeros": "dragoman", "junos": "dragoman"}.get(kind, "admin"), "snmp": kind == "snmp",
                "enable": envfile.own_name(kind, "ENABLE_PW") in settings.BY_NAME, "empty": kind == "swos_full"}

    def tidy(self):
        """Forget a setup nobody finished, unless it is at work."""
        if self.id and time.monotonic() - self.begun > LASTS and self.busy.acquire(blocking=False):
            try:
                self.drop()
            finally:
                self.busy.release()

    def drop(self):
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)
        self.id = self.dir = self.env = self.given = self.web = None
        self.copied = {}

    def clear(self, but=""):
        """An empty folder, but for what an earlier setup here found out: UniFi knows the switch by the MAC in it."""
        for name in os.listdir(self.dir):
            if name != but:
                os.remove(os.path.join(self.dir, name))
        before = os.path.join(self.state_dir, discover.NAME)
        if os.path.exists(before):
            shutil.copy(before, self.dir)

    def address(self, body):
        host = onboard.address(text_of(body, "host").strip())
        self.clear()
        self.given, self.env = onboard.begin(self.kind, host), None
        if self.kind != "routeros":
            return {}
        got = self.ask("certificate", host=host)
        if "error" in got:
            self.given = None
            return {"error": f"No secure connection to {host} ({got['error']}).", "prepare": onboard.PREPARE.format(host=host, docs=onboard.DOCS).strip()}
        return got

    def login(self, body):
        if not self.given:
            raise ValueError("The address comes first.")
        password, enable, user = text_of(body, "password"), text_of(body, "enable"), text_of(body, "user").strip()
        if password or self.kind != "swos_full":      # SwOS ships without one
            onboard.secret(password)
        if enable:
            onboard.secret(enable)
        if onboard.own(self.kind, "USER"):
            onboard.login_name(user)
        self.env = self.seen = None
        self.clear(but="pins.json" if self.kind == "routeros" else "")      # the certificate that was shown stays the only one
        return self.read(self.ask("read", env=self.given, user=user, password=password, enable=enable))

    def read(self, got):
        if "error" in got:
            return {"error": got["error"], "guide": f"{onboard.DOCS}/{self.guide}.md"}
        self.env = got.pop("env")
        if self.seen is None:
            self.seen = {"there": got["ports"]}
        self.seen["ports"] = got["ports"]
        return {**got, "listed": self.kind in onboard.PORTS, "bridge": self.kind == "routeros"}

    def ready(self):
        if not self.env:
            raise ValueError("The login comes first.")

    def ports(self, body):
        self.ready()
        if self.kind not in onboard.PORTS:
            raise ValueError("The ports of this switch are not named.")
        there = discover.Look([(p["n"], p["name"], p["speed"], p["clients"]) for p in self.seen["there"]], None, None)
        ports = onboard.port_check(self.kind, there)(text_of(body, "ports").strip())
        return self.read(self.ask("ports", env=self.env, ports=ports))

    def uplink(self, body):
        self.ready()
        if body.get("port") not in [p["n"] for p in self.seen["ports"]] or isinstance(body.get("port"), bool):
            raise ValueError("Choose the port that leads to your router.")
        self.port = str(body["port"])
        return {}

    def controller(self, body):
        self.ready()
        url = onboard.inform_url(text_of(body, "address").strip())
        self.web, self.copied = None, {}
        got = self.ask("controller", url=url, web=self.kind != "snmp")       # that one tells UniFi no names or VLANs to copy
        if "error" in got or not got["unifi"]:
            words = f"Nothing answers at {url} ({got['error']})." if "error" in got else f"Something answers at {url}, but it does not look like a UniFi controller."
            if body.get("anyway") is not True:
                return {"error": words, "anyway": True}
        self.inform, self.web = url, got.get("web")
        return {"web": self.web}

    def copy(self, body):
        if not self.web:
            raise ValueError("No UniFi web interface was found.")
        given = {"CONTROLLER_URL": self.web["url"], "CONTROLLER_PIN": self.web["pin"]}
        if self.web["console"]:
            given["CONTROLLER_API_KEY"] = onboard.secret(text_of(body, "key").strip())
        else:
            given["CONTROLLER_USER"] = onboard.login_name(text_of(body, "user").strip())
            given["CONTROLLER_PASS"] = onboard.secret(text_of(body, "password"))
        if site := text_of(body, "site"):
            given["CONTROLLER_SITE"] = site
        self.copied = {}
        got = self.ask("copy", env=self.env, given=given)
        if "given" in got:
            self.copied = got.pop("given")
        return got

    def finish(self, body, keep):
        """Write everything, the settings file last: with it this container is set up. `keep` sets the page's password."""
        with self.busy:
            self.mine(body)
            if not self.env or not self.port or not self.inform:
                raise ValueError("Not every step is done yet.")
            copied = self.copied if body.get("copy") is True else {}
            env = {**self.env, onboard.own(self.kind, "UPLINK"): self.port, "INFORM_URL": self.inform}
            try:
                text = onboard.settings_text(env, self.dir, {**self.extra, **copied}, not self.container.get("DEVICE_SSH_PORT") and not port_22())
            except onboard.Quit as exc:
                raise ValueError(str(exc)) from None
            self.agree(text)
            keep()
            for name in (discover.NAME, "pins.json"):
                if os.path.exists(os.path.join(self.dir, name)):
                    os.replace(os.path.join(self.dir, name), os.path.join(self.state_dir, name))
            path = os.path.join(self.state_dir, envfile.NAME)
            with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                fh.write(text)
            os.replace(path + ".tmp", path)
            self.drop()

    def agree(self, text):
        """What the container itself sets counts before the file, so the two must not differ."""
        values = envfile.parse(text)[0]
        env = {**self.container, "STATE_DIR": self.state_dir}
        other = [n for n, v in values.items() if env.get(n) and env[n] != v]
        if other:
            raise ValueError(f"{', '.join(other)}: set on the container itself, to something else, and that one counts. Clear it there, and go on here.")
        envfile.merge(env, values, settings.BY_NAME.__contains__)
        if errors := envfile.general(env, settings.BY_NAME.__contains__):
            raise ValueError(f"{'; '.join(errors)}. Clear the SWITCH_ settings on the container itself, and go on here.")

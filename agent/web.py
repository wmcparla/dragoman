"""The web page (docs/web.md): setup, how the container is doing, its settings, changes on or off, the guided test and the report.

supervise.py starts it when WEB_PORT is set. Who may do what:

  no switch chosen yet     setup is open to whoever opens the page
  afterwards, to anybody   how it is doing, the log, the guided test and the report: read only, and without a secret
  with the page's password settings, changes on or off, a restart, the adoption started over

A saved password is never sent to the browser. Only the standard library, and nothing is loaded from elsewhere.
"""

import http.server
import json
import os
import re
import sys
import threading
import time

import changes
import check
import discover
import envfile
import guided
import live
import onboard
import report
import settings
import webauth
import wizard

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css"),
         "/icon.svg": ("icon.svg", "image/svg+xml")}
BODY_MAX = 65536
THREADS = 32             # requests at a time; more are turned away
TIMEOUT = 20             # seconds a browser may be silent
LOOK_EVERY = 10          # seconds an answer of check.py is good for: every look opens a connection to the switch
STARTING = 150           # seconds the agent may take until its first sign of life
HEADERS = (("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
                                       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
           ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"),
           ("Cross-Origin-Resource-Policy", "same-origin"), ("Cache-Control", "no-store"))
# In the order the page shows them, before all the others.
MAIN = ("HOST", "USER", "PW", "ENABLE_PW", "UPLINK", "PROTECT")
FIXED = ("DEVICE_BACKEND", "STATE_DIR", "WEB_PORT", "WEB_HOSTS")        # another kind of switch is another setup
NAMED = re.compile(r"(\b[A-Za-z_]*(?:PASS|PW|PASSWORD|SECRET|TOKEN|COMMUNITY|API_KEY|AUTHKEY)[A-Za-z_]*\s*[=:]\s*)(?!\(hidden\))\S+", re.I)


class Refused(Exception):
    def __init__(self, status, text, **more):
        super().__init__(text)
        self.status, self.more = status, more


class PageReport(check.Report):
    """check.py's findings as a list, with what to do on the page instead of at a terminal."""
    words = check.PAGE

    def __init__(self):
        super().__init__()
        self.lines = []

    def ok(self, text):
        self.lines.append(["ok", text])

    def bad(self, text, do):
        self.lines.append(["bad", text])
        self.todo.append(do)

    def note(self, text):
        self.lines.append(["note", text])

    def more(self, text):
        self.lines.append(["more", text])


def hide(text, values):
    """`text` without these secrets, and without what follows a name like PASSWORD=."""
    for value in sorted(values, key=len, reverse=True):
        # A short one only as a word of its own: as a part of others it would only point itself out.
        text = text.replace(value, "(hidden)") if len(value) > 3 else re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", "(hidden)", text)
    return NAMED.sub(r"\1(hidden)", text)


def choices(s):
    """The words a setting can have, when it is one of a few."""
    if s.check is settings.flag:
        return ["0", "1"]
    for cell in getattr(s.check, "__closure__", None) or ():
        if isinstance(cell.cell_contents, tuple) and cell.cell_contents and all(isinstance(x, str) for x in cell.cell_contents):
            return list(cell.cell_contents)
    return None


class App:
    """What the page can ask for, apart from HTTP. `boss` is the Supervisor."""

    def __init__(self, boss):
        self.boss, self.folder = boss, boss.base.get("STATE_DIR") or "/state"
        self.auth, self.guided = webauth.Auth(self.folder), guided.Guided(self.folder)
        self.wizard, self.lock = wizard.Wizard(self.folder, boss.base), threading.Lock()
        self._look, self._looked = None, 0.0
        self.files = {}
        for name, _ in FILES.values():
            with open(os.path.join(HERE, "web", name), "rb") as fh:
                self.files[name] = fh.read()
        self.looking = threading.Lock()

    # --- what is known ---
    def env(self):
        """The settings the agent runs with, what it found out itself included."""
        env = {**self.boss.base, "STATE_DIR": self.folder}
        settings.load(env)
        kept = changes.read(os.path.join(self.folder, discover.NAME)).get("settings")
        settings.use_discovered(env, kept)
        return env

    def secrets(self, env):
        out = {env.get(s.name) for s in settings.SPEC if s.secret} | {self.boss.base.get(s.name) for s in settings.SPEC if s.secret}
        out.add(changes.read(os.path.join(self.folder, "state.json")).get("authkey"))
        return {str(v) for v in out if v}

    def switch_passwords(self, env):
        """What the owner of the switch knows: its password, the one for `enable`, or its communities."""
        kind = env.get("DEVICE_BACKEND")
        # Keep Cisco proof tied to the SSH login, even when a separate enable password is set.
        out = [env.get(s.name) for s in settings.SPEC if s.secret and s.name not in ("CISCO_SNMP_COMMUNITY", "CISCO_ENABLE_PW")
               and (s.scope == kind or s.scope == "swos_any" and kind in ("swos", "swos_full"))]
        for name in ("TPLINK_LOGIN_FILE", "SG200_LOGIN_FILE"):       # two lines: user, password
            if env.get(name) and name.startswith(str(kind).upper()):
                try:
                    with open(env[name]) as fh:
                        out.append(fh.read(4096).split("\n")[1].strip())
                except (OSError, ValueError, IndexError):
                    pass
        return [v for v in out if v]

    def look(self, env):
        """check.py's findings, at most every LOOK_EVERY seconds."""
        with self.looking:
            key = self.boss.state, self.boss.since, tuple(self.boss.errors)
            if self._look and self._look[0] == key and time.monotonic() - self._looked < LOOK_EVERY:
                return self._look[1]
            out, boss = PageReport(), self.boss
            beat = changes.read(os.path.join(self.folder, "heartbeat")).get("time", 0)
            if boss.state in ("waiting", "stopped"):
                for error in boss.errors or [f"dragoman stopped by itself (exit code {boss.code})."]:
                    out.bad(error, check.PAGE["settings"] if boss.errors else check.PAGE["log"])
                out.note("dragoman is not running." + (" It will try again by itself." if boss.state == "waiting" else " Restart it under Settings."))
            elif beat < boss.since and time.time() - boss.since < STARTING:
                out.note("dragoman is starting. It reads the switch first, which can take a minute or two.")
            else:
                try:
                    check.look(self.folder, env, out)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    out.bad(f"This could not be checked ({type(exc).__name__}).", check.PAGE["log"])
            hidden = self.secrets(env)
            self._look = key, {"lines": [[k, hide(t, hidden)] for k, t in out.lines], "todo": [hide(t, hidden) for t in dict.fromkeys(out.todo)]}
            self._looked = time.monotonic()
            return self._look[1]

    def changing(self, env):
        """What the page needs to offer changes on or off."""
        try:
            setup = changes.Setup(self.folder, self.boss.base, page=True)
        except changes.Quit as exc:
            return {"can": False, "why": str(exc)}
        apply, only = setup.name("APPLY"), setup.name("READ_ONLY")
        guide = setup.guide
        if not apply:
            why = "dragoman can show this kind of switch, but not change it."
            if setup.kind == "snmp":
                why = "Over SNMP, dragoman can show most switches but not change them. The guide says which ones it can change. You turn that on under Settings."
            return {"can": False, "why": why, "guide": guide}
        uplink = env.get(setup.name("UPLINK") or "")
        return {"can": True, "guide": guide, "on": env.get(apply) == "1", "shown": bool(only) and env.get(only) == "1", "uplink": uplink if uplink != "0" else "",
                "unsaved": setup.name("SAVE") if env.get(setup.name("SAVE") or "") == "0" else "",
                "protect": bool(setup.name("PROTECT")), "protected": sorted(guided.protected(env)),
                "adopted": changes.read(os.path.join(self.folder, "state.json")).get("adopted") is True, "pending": self.pending(env)}

    def pending(self, env):
        """What UniFi and the switch do not agree about, as the page shows it."""
        seen, hidden = changes.pending(self.folder), self.secrets(env)
        return seen and {k: [hide(w, hidden) for w in v] if isinstance(v, list) else v for k, v in seen.items()}

    def state(self, known):
        boss = self.boss
        out = {"version": boss.base.get("DRAGOMAN_VERSION") or "dev", "docs": onboard.DOCS}
        self.wizard.tidy()
        if not boss.chosen():
            return out | {"phase": "setup", "switches": [[words, kind] for words, kind, _, _ in onboard.SWITCHES], "inform": boss.base.get("INFORM_URL") or ""}
        env = self.env()
        kind = env.get("DEVICE_BACKEND") or "sim"
        table = changes.read(os.path.join(self.folder, live.PORTS))
        usable, why = guided.candidates(self.folder, env)
        facts = changes.read(os.path.join(self.folder, report.facts.NAME))
        return out | {
            "phase": "run", "agent": boss.state, "next": boss.next and max(0, int(boss.next - time.time())), "known": known, "password": self.auth.has_password(),
            "proof": bool(self.auth.proofs(self.switch_passwords(env))),
            "name": env.get("DEVICE_HOSTNAME") or "dragoman", "kind": next((w for w, k, _, _ in onboard.SWITCHES if k == kind), kind), "switch": facts.get("switch") or ["", ""],
            "shown": env.get("DEVICE_MODEL_DISPLAY") or "", "check": self.look(dict(env)),
            "ports": table.get("ports") or [], "read": table.get("time"), "changes": self.changing(env),
            "test": {"now": self.guided.look(), "ports": usable, "suggest": guided.suggested(self.folder, usable), "why": why,
                     "named": [n for n in usable if guided.named(self.folder, n)]}, "report": bool(facts)}

    def log(self):
        hidden = self.secrets(self.env())
        return {"lines": [hide(line, hidden) for line in list(self.boss.lines)[-500:]]}

    # --- for anybody ---
    def write_report(self, body):
        try:
            facts = report.load(self.folder)
            answers = {name: report.answer(wizard.text_of(body, name, 4000)) for name, _ in report.questions(facts)}
            title, text = report.write(facts, answers, guided.result(self.folder, facts))
        except FileNotFoundError:
            raise ValueError("Nothing to report yet: dragoman hasn't read the switch. Wait a minute, or look at Status.") from None
        except (KeyError, TypeError, AttributeError):
            raise ValueError("The facts about the switch can't be read. Restart dragoman, wait a minute and try again.") from None
        return {"title": title, "text": text, "link": report.link(title, text), "issues": report.ISSUES, "ask": report.questions(facts)}

    def test(self, body):
        do = body.get("do")
        if do == "start":
            self.guided.start(body.get("port"), self.env())
        elif do == "skip":
            self.guided.skip()
        elif do == "stop":
            self.guided.stop()
        else:
            raise ValueError("no such step")
        return {"now": self.guided.look()}

    # --- with the password ---
    def allowed(self, env):
        """The settings of this switch that the page shows, the main ones first."""
        kind = env.get("DEVICE_BACKEND") or "sim"
        scopes = {"all", "image", kind} | ({"real"} if kind != "sim" else set()) | ({"swos_any"} if kind in ("swos", "swos_full") else set())
        first = ["INFORM_URL", "DEVICE_HOSTNAME", *(envfile.own_name(kind, p) for p in MAIN if kind in envfile.PREFIX)]
        found = [s for s in settings.SPEC if s.scope in scopes and s.name not in FIXED]
        return sorted(found, key=lambda s: first.index(s.name) if s.name in first else len(first) + s.name.startswith("CONTROLLER_") * -0.5), first

    def settings(self):
        env = self.env()
        own = envfile.read(os.path.join(self.folder, envfile.NAME))[0]
        kind, rows = env.get("DEVICE_BACKEND") or "sim", []
        for s in (got := self.allowed(env))[0]:
            on_it = self.boss.base.get(s.name) or self.boss.base.get(envfile.general_name(kind, s.name) or "")
            value = env.get(s.name)
            rows.append({"name": s.name, "doc": s.doc, "secret": s.secret, "set": value is not None and (value != "" or s.name in own), "value": None if s.secret else value or "",
                         "default": s.default or "", "from": "container" if on_it else "file" if s.name in own else "found" if value else "", "main": s.name in got[1],
                         "choices": choices(s)})
        return {"rows": rows, "repin": bool(self.repin(env))}

    def repin(self, env):
        kind = env.get("DEVICE_BACKEND")
        name = envfile.own_name(kind, "REPIN") if kind in envfile.PREFIX else None
        return name if name in settings.BY_NAME else None

    def setup(self):
        try:
            return changes.Setup(self.folder, self.boss.base, page=True)
        except changes.Quit as exc:
            raise ValueError(str(exc)) from None

    def save(self, setup, values):
        try:
            setup.save(values)
        except changes.Quit as exc:
            raise ValueError(str(exc)) from None
        self.boss.restart()

    def put_settings(self, body):
        env, values = self.env(), body.get("values")
        by_name = {s.name: s for s in self.allowed(env)[0]}
        if not isinstance(values, dict) or not values:
            raise ValueError("Nothing was changed.")
        new = {}
        for name, value in values.items():
            if name not in by_name or not (value is None or isinstance(value, str) and len(value) <= 4000):
                raise ValueError(f"{str(name)[:60]}: not a setting of this switch")
            new[name] = None if value is None or value == "" and name != "SWOS_PW" else value
        self.same_place(env, by_name, new)
        self.save(self.setup(), new)
        return {}

    @staticmethod
    def same_place(env, by_name, new):
        """A saved password goes to no other address than the one it was typed for, so that nobody can have it sent to them."""
        for name, value in new.items():
            if not (name.endswith("_HOST") or name == "CONTROLLER_URL") or value is None or value == env.get(name):
                continue
            group = [s for s in by_name.values() if s.secret and (s.name.startswith("CONTROLLER_") if name == "CONTROLLER_URL" else s.scope == by_name[name].scope)]
            again = [s.name for s in group if env.get(s.name) and s.name not in new]
            if again:
                raise ValueError(f"{name} has changed, so enter {' and '.join(again)} again, or remove it.")

    def put_changes(self, body):
        setup, do = self.setup(), body.get("do")
        apply, only = setup.name("APPLY"), setup.name("READ_ONLY")
        if not apply:
            raise ValueError("dragoman can show this kind of switch, but not change it.")
        if do == "off":
            self.save(setup, {apply: "0"})
        elif do == "dry":
            if not only:
                raise ValueError("no such step")
            self.save(setup, {only: "0"})
        elif do == "on":
            if only and setup.env.get(only) == "1":
                raise ValueError("Start with the dry run.")
            if changes.read(os.path.join(self.folder, "state.json")).get("adopted") is not True:
                raise ValueError("UniFi hasn't adopted this switch yet. Do that first, then wait a minute.")
            if setup.env.get(setup.name("UPLINK") or "") in (None, "", "0"):
                raise ValueError("First enter the port that leads to your router, under Settings.")
            through, port = body.get("through_uplink"), body.get("port")
            if through is not True and (not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 99):
                raise ValueError("Enter the port the computer that runs dragoman is plugged into.")
            seen = self.pending(self.env())
            # What somebody agreed to has to be what would happen now.
            if (seen is None or seen["differs"]) and (body.get("agreed") is not True or body.get("differs") != (seen and seen["differs"])):
                raise ValueError("The list of changes is not confirmed, or is different now. Reload the page and check it again.")
            if body.get("backup") is not True:
                raise ValueError("First make a backup of the switch, and make sure you have another way to reach it.")
            try:
                more = {} if through is True else changes.protecting(setup, port)
            except changes.Quit as exc:
                raise ValueError(str(exc)) from None
            self.save(setup, {apply: "1", **more})
        else:
            raise ValueError("no such step")
        return {}

    def restart(self, body):
        once = {}
        if body.get("repin") is True:
            name = self.repin(self.env())
            if not name:
                raise ValueError("This kind of switch has no certificate or key.")
            once = {name: "1"}
        self.boss.restart(once)
        return {}

    def forget(self, _):
        """Start the adoption over: without state.json the agent is a new device to UniFi, with the same MAC."""
        try:
            os.remove(os.path.join(self.folder, "state.json"))
        except FileNotFoundError:
            pass
        self.boss.restart()
        return {}


OPEN = {"/api/report": App.write_report, "/api/test": App.test}
CLOSED = {"/api/settings": App.put_settings, "/api/changes": App.put_changes, "/api/restart": App.restart, "/api/forget": App.forget}


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = TIMEOUT
    server_version, sys_version = "dragoman", ""
    app = names = None

    def log_message(self, *args):
        pass                # the agent's log is for the switch

    # --- answers ---
    def answer(self, status, body, kind="application/json", **headers):
        self.send_response(status)
        for name, value in (("Content-Type", f"{kind}; charset=utf-8"), ("Content-Length", str(len(body))), *HEADERS, *headers.items()):
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def give(self, data, status=200, **headers):
        self.answer(status, json.dumps(data).encode(), **headers)

    def send_error(self, code, message=None, explain=None):      # the base class writes HTML for a request it cannot read
        try:
            self.answer(code, (message or "refused").encode("ascii", "replace"), "text/plain")
        except (OSError, AttributeError):
            pass
        self.close_connection = True

    # --- who asks ---
    def token(self):
        want = webauth.cookie_name(self.headers.get("Host"))
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == want:
                return value
        return None

    def cookie(self, token, age=webauth.LASTS):
        return {"Set_Cookie": f"{webauth.cookie_name(self.headers.get('Host'))}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={age}"}

    def known(self):
        return self.app.auth.known(self.token())

    def checked(self, change):
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or not webauth.host_ok(hosts[0], self.names):
            raise Refused(403, "This page can't be opened with that name. Use the computer's IP address, or add the name to WEB_HOSTS on the container.")
        if change and not webauth.origin_ok(self.headers.get("Origin"), hosts[0]):
            raise Refused(403, "That request did not come from this page.")
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site") and (change or self.path.startswith("/api/")):
            raise Refused(403, "That request did not come from this page.")

    def serve(self, work):
        try:
            work()
        except Refused as exc:
            self.give({"error": str(exc), **exc.more}, exc.status)
        except webauth.Wait as exc:
            self.give({"error": f"Too many wrong passwords. Wait {exc.args[0]} seconds."}, 429, Retry_After=str(exc.args[0]))
        except ValueError as exc:
            self.give({"error": str(exc)}, 400)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except OSError as exc:
            self.give({"error": f"The state folder cannot be read or written ({exc.strerror})."}, 500)
        except Exception as exc:
            self.app.boss.say(f"{self.command} {self.path.partition('?')[0][:80]!r} failed: {type(exc).__name__}")
            self.give({"error": "Something went wrong in dragoman. Please open an issue on GitHub."}, 500)

    def do_GET(self):
        self.serve(self._get)

    do_HEAD = do_GET

    def do_POST(self):
        self.serve(self._post)

    def _get(self):
        self.checked(False)
        path = self.path.partition("?")[0]
        if path in FILES:
            name, kind = FILES[path]
            return self.answer(200, self.app.files[name], kind)
        if path == "/api/state":
            return self.give(self.app.state(self.known()))
        if path == "/api/log":
            return self.give(self.app.log())
        if path == "/api/settings":
            self.need()
            return self.give(self.app.settings())
        raise Refused(404, "There is nothing here.")

    def need(self):
        if not self.app.boss.chosen():
            raise Refused(409, "This container is not set up yet.")
        if not self.known():
            raise Refused(401, "Log in first.", login=True)

    def body(self):
        if (self.headers.get("Content-Type") or "").partition(";")[0].strip().lower() != "application/json":
            raise Refused(415, "JSON only.")
        size = self.headers.get("Content-Length") or ""
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,6}", size) or int(size) > BODY_MAX:
            self.close_connection = True
            raise Refused(413, "That is too much.")
        try:
            got = json.loads(self.rfile.read(int(size)))
        except (ValueError, RecursionError):
            raise Refused(400, "That cannot be read.") from None
        if not isinstance(got, dict):
            raise Refused(400, "That cannot be read.")
        return got

    def _post(self):
        self.checked(True)
        path, app = self.path, self.app
        if path not in OPEN and path not in CLOSED and path not in ("/api/setup", "/api/login", "/api/logout", "/api/password"):
            raise Refused(404, "There is nothing here.")
        if path in CLOSED:
            self.need()
        body = self.body()
        if path == "/api/setup":
            return self.set_up(body)
        if path == "/api/logout":
            app.auth.forget(self.token())
            return self.give({}, **self.cookie("", 0))
        if not app.boss.chosen():
            raise Refused(409, "This container is not set up yet.")
        if path == "/api/login":
            token = app.auth.login(body.get("password"))
            if not token:
                raise Refused(403, "Wrong password.")
            return self.give({}, **self.cookie(token))
        if path == "/api/password":
            if not app.auth.reset(body.get("switch"), app.switch_passwords(app.env()), body.get("new")):
                raise Refused(403, "That isn't the switch's password.")
            return self.give({}, **self.cookie(app.auth.session()))
        if path in CLOSED:
            with app.lock:          # one change of the settings file at a time
                return self.give(CLOSED[path](app, body))
        return self.give(OPEN[path](app, body))

    def set_up(self, body):        # not setup(): the base class has one
        app = self.app
        if app.boss.chosen():
            raise Refused(409, "This container is already set up. Reload the page.")
        if body.get("do") != "finish":
            return self.give(app.wizard.handle(body.get("do"), body))
        password = webauth.good(body.get("password"))
        with app.lock:
            if app.boss.chosen():
                raise Refused(409, "This container is already set up. Reload the page.")
            app.wizard.finish(body, lambda: app.auth.set(password))
            token = app.auth.session()
        app.boss.say("set up on the web page; starting the agent")
        app.boss.restart()
        return self.give({}, **self.cookie(token))


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, *args):
        super().__init__(*args)
        self.room = threading.BoundedSemaphore(THREADS)

    def process_request(self, request, address):
        if not self.room.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except RuntimeError:            # no thread left
            self.room.release()
            self.shutdown_request(request)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.room.release()

    def handle_error(self, request, address):
        what = sys.exception()
        if not isinstance(what, OSError):        # a browser that went away
            print(f"web: a request failed: {type(what).__name__}", flush=True)


def start(boss, port, host="0.0.0.0"):
    """Serve the page in threads of its own. OSError when the port cannot be opened."""
    app, env = App(boss), boss.base
    handler = type("Page", (Handler,), {"app": app, "names": tuple((env.get("WEB_HOSTS") or "").split(","))})
    server = Server((host, port), handler)
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    boss.say(f"the web page is at port {server.server_address[1]} of this container" + ("" if boss.chosen() else ": open it to set up the switch"))
    return server

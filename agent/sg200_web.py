"""The Cisco 200 series web interface used by the SG200-08 and SG200-08P (docs/sg200.md).

The switch gives every login write access. No general form submission: POST can only log in, log out, or
select a port on the interface statistics page. Switching ports there is not clearing the counters.
"""

import contextlib
import hashlib
import http.client
import http.cookies
import json
import os
import re
import stat
import time
import urllib.parse

import webread

TIMEOUT = 8
MAX_PAGE = 1024 * 1024
REFUSED = 600            # seconds without another try after a refused login
LOGIN, LOGOUT = "/nikola_login.html", "/nikola_main.html"
SUMMARY = "/SetupSystemSummary.html"
PORTS = "/PortManagementPortSettingsLayer2.html"
POWER, BUDGET = "/PoESettingsPortLimit.html", "/PoEProperties.html"
ADDRESSES = "/AddressTablesDynamicArray.html"
COUNTERS = "/StatisticsInterface.html/a1"
READING = {SUMMARY: "System Summary", PORTS: "Port Settings", POWER: "Port Settings",
           BUDGET: "Properties", ADDRESSES: "Dynamic Addresses", COUNTERS: "Interface"}
SCRIPTS = ("/scripts/jquery.js", "/scripts/jquery.cookie.js")
SIGN_OUT = b"err_flag=0&err_msg=&mainpage=nikola_main.html&loginpage=nikola_login.html&submit_flag=8"


class Expired(OSError):
    """A status request got the login page instead."""


def login_form(form, user):
    """Accept just the fields of the English login page. The form is itself a secret."""
    if not isinstance(form, str) or not form.isascii() or not user:
        raise ValueError("invalid SG200 login form")
    try:
        fields = urllib.parse.parse_qs(form, strict_parsing=True, keep_blank_values=True, max_num_fields=8, errors="strict")
    except ValueError:
        raise ValueError("invalid SG200 login form") from None
    password = fields.pop("pwd2", [])
    if fields != {"uname": [user], "language_selector": ["en-US"], "err_flag": ["0"], "err_msg": [""],
                  "passpage": ["nikola_main2.html"], "failpage": ["nikola_login.html"], "submit_flag": ["0"]} or \
            len(password) != 1 or not re.fullmatch(r"[A-Za-z0-9+/=]{4,256}", password[0]):
        raise ValueError("unexpected SG200 login fields or user")
    # Re-encode the checked fields, never send an arbitrary POST body from disk.
    return urllib.parse.urlencode(dict(fields, pwd2=password), doseq=True).encode()


def load_login(path, host, port, user):
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) not in (0o400, 0o600) or info.st_size > 4096:
                raise ValueError("expected an owner-only file")
            data = json.loads(f.read(4096))
        if data["host"] != host or data["port"] != port or not re.fullmatch("[a-f0-9]{64}", data["sha256"]):
            raise ValueError("wrong endpoint")
        return data["sha256"], login_form(data["form"], user)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError("check SG200_LOGIN_FILE (tools/sg200-login.py), its permissions, host, port and user") from None


def selection(port):
    if not isinstance(port, str) or not re.fullmatch(r"g[1-8]", port):
        raise ValueError("invalid SG200 counter port")
    return urllib.parse.urlencode({"v_1_1_1": "Enable", "v_1_1_2": "1", "v_1_1_3": port, "v_1_23_1": port,
                                   "v_1_17_1": "No Refresh", "submit_flag": "1", "submit_target": "StatisticsInterface.html",
                                   "err_flag": "0", "err_msg": "", "dbgopt": "0"}).encode()


def _request(host, port, path, *, login=None, cookie=None, counter=None):
    """The complete list of requests, checked before opening a connection. No arbitrary form or URL."""
    if path not in ("/", *SCRIPTS, LOGIN, LOGOUT) and path not in READING:
        raise ValueError("unknown SG200 request")
    if (login is not None) != (path == LOGIN) or (counter is not None) != (path == COUNTERS) or \
            bool(cookie) != (path in READING or path == LOGOUT):
        raise ValueError("wrong SG200 request parameters")
    body = selection(counter) if counter is not None else SIGN_OUT if path == LOGOUT else login
    origin = f"http://{host}" + ("" if port == 80 else f":{port}")
    referer = {COUNTERS: "/StatisticsInterface.html", LOGOUT: LOGOUT}.get(path, "/")
    headers = {"Connection": "close", "Referer": origin + referer}
    if body is not None:
        headers.update({"Content-Type": "application/x-www-form-urlencoded", "Origin": origin})
    if cookie:
        headers["Cookie"] = cookie
    conn = http.client.HTTPConnection(host, port, timeout=TIMEOUT)
    try:
        with webread.deadline(conn, TIMEOUT):
            conn.request("GET" if body is None else "POST", path, body, headers)
            answer = conn.getresponse()
            return answer.status, webread.read(answer, MAX_PAGE), answer.getheaders()
    except (http.client.HTTPException, ValueError) as exc:    # header text can carry a cookie
        raise OSError(f"{path}: {type(exc).__name__}") from None
    finally:
        conn.close()


def public(host, port, path):
    """The agent checks just the page. The one-time setup also needs the scripts."""
    if path != "/" and path not in SCRIPTS:
        raise ValueError("unknown SG200 login resource")
    status, body, _ = _request(host, port, path)
    if status != 200 or not body:
        raise OSError(f"{path}: expected a login resource, got HTTP {status}")
    return body


class Web:
    def __init__(self, host, port, user, path):
        self.host, self.port = host, port
        self.digest, self.form = load_login(path, host, port, user)
        self.cookie, self.refused = None, None      # refused: when the switch last refused the login

    def login(self):
        if self.refused is not None and time.monotonic() - self.refused < REFUSED:
            raise PermissionError(f"SG200 login refused; tried again {REFUSED // 60} minutes after that")
        if self.cookie:
            return
        if hashlib.sha256(public(self.host, self.port, "/")).hexdigest() != self.digest:
            raise OSError("SG200 login page changed: verify the switch before making a new login file")
        status, body, headers = _request(self.host, self.port, LOGIN, login=self.form)
        if status not in (200, 302, 401, 403):      # not an answer to the login, as from a switch that is starting
            raise OSError(f"SG200 login: HTTP {status}")
        cookies = http.cookies.SimpleCookie()
        try:
            for name, value in headers:
                if name.lower() == "set-cookie":
                    cookies.load(value)
        except http.cookies.CookieError:
            raise OSError("invalid SG200 session cookie") from None
        if status != 200 or not cookies.get("SID") or not cookies["SID"].value or \
                not re.search(rb"""top\.location\.href\s*=\s*["']/nikola_main\.html["']""", body):
            self.refused = time.monotonic()
            raise PermissionError("SG200 login refused: a wrong or changed password (make a new login file), or too many sessions")
        self.refused = None
        self.cookie = "; ".join(f"{k}={cookies[k].coded_value}" for k in ("SID", "Language_In_Use") if k in cookies)

    def logout(self):
        if self.cookie:
            cookie, self.cookie = self.cookie, None
            with contextlib.suppress(OSError):
                _request(self.host, self.port, LOGOUT, cookie=cookie + "; LogOutFlag=5")

    def page(self, path, port=None):
        if path not in READING or (port is not None) != (path == COUNTERS):
            raise ValueError("unknown SG200 status request")
        if not self.cookie:
            raise Expired("no SG200 login")
        # Some status pages occasionally stall partway through a chunk. Retry only a read.
        for attempt in range(2):
            try:
                status, body, _ = _request(self.host, self.port, path, counter=port, cookie=self.cookie)
                break
            except (TimeoutError, webread.AnswerTooSlow):
                if attempt:
                    raise
        if status in (302, 401, 403) or b'name="uname"' in body.lower():
            self.cookie = None
            raise Expired("the SG200 session ended")
        if status != 200:
            raise OSError(f"{path}: HTTP {status}")
        return body.decode("latin-1")

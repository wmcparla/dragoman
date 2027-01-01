"""Who may do what on the web page (web.py, docs/web.md): its password, the sessions, and which requests come from the page itself."""

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time
import urllib.parse

NAME = "web.json"
MIN, MAX = 8, 256               # characters of a password
COST = {"n": 1 << 15, "r": 8, "p": 1}
LASTS = 12 * 3600               # seconds a session lasts
SESSIONS = 50
FREE, WAIT = 5, 30              # wrong tries before one has to wait, and the longest wait in seconds
# Names that no outsider can own, beside those without a dot.
LOCAL = (".local", ".lan", ".home", ".internal", ".localdomain", ".home.arpa", ".localhost")
WEAK = ("public", "private")    # SNMP communities everybody knows


class Wait(Exception):
    """Too many wrong tries; the seconds to wait."""


def _hash(password, salt, cost):
    return hashlib.scrypt(password.encode(), salt=salt, n=cost["n"], r=cost["r"], p=cost["p"], dklen=32, maxmem=256 * cost["n"] * cost["r"])


def good(password):
    """The password, or ValueError with what is wrong with it."""
    if not isinstance(password, str) or not MIN <= len(password) <= MAX:
        raise ValueError(f"Choose a password of at least {MIN} characters.")
    try:
        password.encode()
    except UnicodeEncodeError:
        raise ValueError("That password has a character that cannot be used.") from None
    return password


class Auth:
    """One lock around every try: the tries of everybody count together, as behind Docker all may come from one address, and a scrypt
    at a time is all a small NAS has to do."""

    def __init__(self, folder):
        self.path, self.lock = os.path.join(folder, NAME), threading.Lock()
        self.sessions, self.wrong, self.until = {}, 0, 0.0

    def has_password(self):
        return os.path.lexists(self.path)

    def set(self, password):
        salt = secrets.token_bytes(16)
        kept = {"salt": salt.hex(), "hash": _hash(good(password), salt, COST).hex(), **COST}
        with open(os.open(self.path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(kept, fh)
        os.replace(self.path + ".tmp", self.path)
        self.sessions.clear()

    def _right(self, password):
        try:
            with open(self.path) as fh:
                kept = json.load(fh)
            return hmac.compare_digest(_hash(password, bytes.fromhex(kept["salt"]), kept), bytes.fromhex(kept["hash"]))
        except (OSError, ValueError, KeyError, TypeError):       # none, or a broken file: nobody gets in by that
            return False

    def _try(self, check):
        with self.lock:
            left = self.until - time.monotonic()
            if left > 0:
                raise Wait(int(left) + 1)
            if check():
                self.wrong = 0
                return True
            self.wrong += 1
            if self.wrong >= FREE:
                self.until = time.monotonic() + min(WAIT, 2 ** (self.wrong - FREE + 1))
            return False

    def login(self, password):
        """A new session, or None for a wrong password. Wait after too many."""
        ok = isinstance(password, str) and len(password) <= MAX
        return self.session() if self._try(lambda: ok and self._right(password)) else None

    @staticmethod
    def proofs(passwords):
        """Those of the switch's passwords that can stand in for a forgotten one. Without any, only a new file can: `web.json` is then
        deleted by somebody who can reach the state folder."""
        return [p for p in passwords if p and p.lower() not in WEAK]

    def reset(self, given, passwords, new):
        """Set a new password for somebody who knows one of the switch's. True when it is set."""
        good(new)
        right = self.proofs(passwords)
        if not right:
            if self.has_password():
                raise ValueError("The switch has no password, or one that everybody knows, so it proves nothing. Delete web.json in the state folder, and open this page again.")
            self.set(new)
            return True
        ok = self._try(lambda: isinstance(given, str) and any([hmac.compare_digest(given.encode(errors="replace"), p.encode(errors="replace")) for p in right]))
        if ok:
            self.set(new)
        return ok

    def session(self):
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        self.sessions = {t: end for t, end in sorted(self.sessions.items(), key=lambda x: x[1])[-SESSIONS + 1:] if end > now}
        self.sessions[token] = now + LASTS
        return token

    def known(self, token):
        return bool(token) and self.sessions.get(token, 0) > time.monotonic()

    def forget(self, token):
        self.sessions.pop(token, None)


# --- where a request comes from ---------------------------------------------------------------------------------------

def split(host):
    """(name, port or None) of a Host header, or None when it is not one."""
    m = re.fullmatch(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_.-]{1,253})(?::([0-9]{1,5}))?", host or "")
    return (m[1].lower().rstrip("."), m[2]) if m else None


def host_ok(host, names=()):
    """Whether the page may be opened by this name. An outsider can point a name of their own at this computer (DNS rebinding), and
    the browser would then take their page and this one for the same."""
    got = split(host)
    if not got or not got[0]:
        return False
    name = got[0]
    try:
        ipaddress.ip_address(name.strip("[]"))
        return True
    except ValueError:
        pass
    return "." not in name or name.endswith(LOCAL) or name in {n.lower().rstrip(".") for n in names if n}


def origin_ok(origin, host):
    """Whether a request that changes something was sent by this page. A browser always says so; without it, no."""
    try:
        parts = urllib.parse.urlsplit(origin or "")
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and parts.netloc.lower() == (host or "").lower() and not parts.path


def cookie_name(host):
    """A browser sends a cookie to every port of a computer, so that of a second container must have another name."""
    got = split(host)
    return f"dragoman_{(got and got[1]) or '0'}"

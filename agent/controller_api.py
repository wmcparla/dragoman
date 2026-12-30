"""Optional access to the controller's REST API, for what the inform protocol cannot carry (docs/seed.md).

The agent writes the switch's own port settings into its device record (`port_overrides`, name, spanning-tree
priority) after an adoption, so the controller's next config describes the switch as it is (seed.py). Nothing
else is written, and nothing is read but the device record and the site's networks.

Configured from the environment, with no defaults for where or who:
  CONTROLLER_URL       https://<controller>[:port] (a UniFi OS console, or a self-hosted controller's :8443)
  CONTROLLER_API_KEY   a UniFi OS console's API key (sent as X-API-KEY; paths go through /proxy/network), or
  CONTROLLER_USER, CONTROLLER_PASS   a local admin of a self-hosted controller (cookie login at /api/login)
  CONTROLLER_SITE      the site's short name (default `default`, the name UniFi gives its first site)
  CONTROLLER_CA        a PEM file to verify the controller's certificate with; CONTROLLER_INSECURE=1 skips the
                       check (a self-signed lab controller)
  CONTROLLER_PIN       instead: the SHA-256 fingerprint of the certificate the controller must present (hex, colons
                       optional). For a UniFi OS console: its own certificate is self-signed for unifi.local with no
                       CA flag, so neither a CA file nor its address can verify it, but a pin can
Device records hold the device's authkey: they are never logged, only the fields named here are read.
"""

import hashlib
import http.client
import http.cookiejar
import json
import os
import re
import ssl
import urllib.error
import urllib.request

import webread


SITE = re.compile(r"[A-Za-z0-9_-]{1,64}")   # a site's short name: UniFi's are `default` or eight letters and digits


class APIError(Exception):
    pass


class PinMismatch(ConnectionError):
    pass


def _pin(value):
    """A CONTROLLER_PIN as 64 lower-case hex characters (colons and spaces dropped), or ValueError."""
    digest = value.replace(":", "").replace(" ", "").lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("CONTROLLER_PIN must be a SHA-256 fingerprint (64 hex characters)")
    return digest


class _PinnedHTTPS(urllib.request.HTTPSHandler):
    """HTTPS that accepts exactly one certificate: no CA or name check, the fingerprint is the identity. It is
    checked right after the handshake, before a request (and the API key in its headers) is sent."""

    def __init__(self, digest):
        super().__init__(context=ssl._create_unverified_context())
        self.digest = digest

    def https_open(self, req):
        want = self.digest

        class Conn(http.client.HTTPSConnection):
            def connect(self):
                super().connect()
                got = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
                if got != want:
                    self.sock.close()
                    raise PinMismatch(f"certificate sha256 {got} is not the pinned {want} (CONTROLLER_PIN)")
        return self.do_open(Conn, req, context=self._context)


class Controller:
    def __init__(self, url, site, api_key=None, user=None, password=None, ca=None, insecure=False, pin=None,
                 timeout=20):
        if not url.startswith("https://"):
            raise ValueError("CONTROLLER_URL must start with https://")
        if bool(api_key) == bool(user):
            raise ValueError("set either CONTROLLER_API_KEY or CONTROLLER_USER and CONTROLLER_PASS")
        self.base = url.rstrip("/")
        self.site = site
        self.api_key, self.user, self.password = api_key, user, password
        self.prefix = "/proxy/network" if api_key else ""   # UniFi OS serves Network under /proxy/network
        if pin and (ca or insecure):
            raise ValueError("CONTROLLER_PIN replaces CONTROLLER_CA and CONTROLLER_INSECURE; set only one")
        if pin:
            handlers = [_PinnedHTTPS(_pin(pin))]
        elif insecure:
            handlers = [urllib.request.HTTPSHandler(context=ssl._create_unverified_context())]
        else:
            handlers = [urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca or None))]
        if not api_key:
            handlers.append(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        # Redirects are not followed: urllib would resend the API key to wherever the answer points.
        self.opener = urllib.request.build_opener(*handlers, webread.NoRedirect)
        self.timeout = timeout
        self._logged_in = False

    @classmethod
    def from_env(cls, env=os.environ):
        """A Controller, or None when CONTROLLER_URL is not set. A half-done configuration raises ValueError."""
        url = env.get("CONTROLLER_URL", "").strip()
        if not url:
            return None
        site = env.get("CONTROLLER_SITE", "").strip() or "default"
        user, password = env.get("CONTROLLER_USER") or None, env.get("CONTROLLER_PASS") or None
        if bool(user) != bool(password):
            raise ValueError("CONTROLLER_USER and CONTROLLER_PASS go together")
        return cls(url, site, api_key=env.get("CONTROLLER_API_KEY") or None, user=user, password=password,
                   ca=env.get("CONTROLLER_CA") or None, insecure=env.get("CONTROLLER_INSECURE", "0") == "1",
                   pin=env.get("CONTROLLER_PIN") or None)

    def describe(self):
        return f"{self.base} site {self.site} ({'API key' if self.api_key else 'local admin'})"

    # --- transport ------------------------------------------------------------------------------------
    def _request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["X-API-KEY"] = self.api_key
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        with self.opener.open(req, timeout=self.timeout) as r:
            raw = webread.read(r)
        return json.loads(raw) if raw.strip() else {}

    def _login(self):
        try:
            self._request("POST", "/api/login", {"username": self.user, "password": self.password})
        except urllib.error.HTTPError as exc:
            raise APIError(f"login refused (HTTP {exc.code})") from None
        except (OSError, ValueError) as exc:
            raise APIError(f"login failed: {exc}") from None
        self._logged_in = True

    def call(self, method, path, body=None):
        """One API call on the site (`path` after /api/s/<site>/); the controller's `data` list. Errors name the
        HTTP status and the controller's message, never a request body."""
        full = f"{self.prefix}/api/s/{self.site}/{path}"
        for attempt in (1, 2):
            if not self.api_key and not self._logged_in:
                self._login()
            try:
                answer = self._request(method, full, body)
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and not self.api_key and attempt == 1:
                    self._logged_in = False   # the session expired: log in again once
                    continue
                raise APIError(f"{method} {path}: HTTP {exc.code} {_message(exc)}") from None
            except (OSError, ValueError) as exc:
                raise APIError(f"{method} {path}: {exc}") from None
            meta = answer.get("meta", {})
            if meta.get("rc", "ok") != "ok":
                raise APIError(f"{method} {path}: {meta.get('msg', 'refused')}")
            return answer.get("data", [])
        raise APIError(f"{method} {path}: not authorised")

    # --- what setup uses (configure.py) ---------------------------------------------------------------
    def sites(self):
        """[(short name, the name people see)] of the sites this login can see."""
        if not self.api_key and not self._logged_in:
            self._login()
        try:
            answer = self._request("GET", f"{self.prefix}/api/self/sites")
        except urllib.error.HTTPError as exc:
            raise APIError(f"the key or login is refused (HTTP {exc.code})") from None
        except (OSError, ValueError) as exc:
            raise APIError(str(exc)) from None
        sites = [(str(s["name"]), str(s.get("desc") or s["name"])) for s in answer.get("data", []) if s.get("name")]
        for name, _ in sites:
            if not SITE.fullmatch(name):    # setup writes it to the settings file, and it is part of every URL
                raise APIError(f"the controller names a site {name[:64]!r}, which is no site's short name")
        return sites

    # --- what the agent uses --------------------------------------------------------------------------
    def device(self, mac):
        """The device record for `mac` (stat/device; Network 11 has no GET on rest/device), or None."""
        for d in self.call("GET", "stat/device"):
            if str(d.get("mac", "")).lower() == mac.lower():
                return d
        return None

    def networks(self):
        """{VLAN id: network record id} for the networks a switch port can carry; the untagged one is VLAN 1."""
        out = {}
        for n in self.call("GET", "rest/networkconf"):
            if n.get("purpose") not in ("corporate", "guest", "vlan-only") or n.get("enabled") is False:
                continue
            try:
                tagged = n.get("vlan_enabled", bool(n.get("vlan")))   # 10.6 keeps a stale `vlan` when untagged
                vlan = int(n.get("vlan") or 0) if tagged else 0
            except (TypeError, ValueError):
                continue
            out.setdefault(vlan or 1, n["_id"])
        return out

    def update_device(self, device_id, fields):
        """PUT fields onto the device record. The controller replaces port_overrides whole, so it is sent whole."""
        if not device_id:
            raise APIError("the device has no record id yet (still pending adoption)")
        self.call("PUT", f"rest/device/{device_id}", fields)


WEB = ((443, "/api/system"), (11443, "/api/system"), (8443, "/status"))      # a console, UniFi OS Server, a self-hosted controller


def find(host, timeout=5):
    """(URL, whether it is a UniFi OS console, what it calls itself, its certificate's SHA-256) of the controller at `host`, or
    None. Nothing secret is sent: a console says its name, and a self-hosted controller its version, to anybody."""
    for port, path in WEB:
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl._create_unverified_context())
        try:
            conn.connect()
            digest = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
            conn.request("GET", path)
            answer = json.loads(conn.getresponse().read(1 << 20))
            if path == "/status" and answer["meta"]["rc"] == "ok":
                return f"https://{host}:{port}", False, f"UniFi Network {answer['meta'].get('server_version', '')}".strip(), digest
            if path == "/api/system" and "hardware" in answer:
                return f"https://{host}" + (f":{port}" if port != 443 else ""), True, str(answer.get("name") or "a UniFi console"), digest
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            continue
        finally:
            conn.close()
    return None


def _message(exc):
    try:
        body = json.loads(exc.read(webread.MAX_ERROR) or b"{}")
        return body.get("meta", {}).get("msg", "") or ""
    except (OSError, ValueError, AttributeError):
        return ""

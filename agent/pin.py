"""Trust on first use for the switch's identity: its RESTCONF TLS certificate and its SSH host key (docs/cisco.md,
"Identity pinning").

The agent sends the switch's admin password over both. The first connection to each (host, port) stores what the
switch presented in STATE_DIR/pins.json; every later connection must present the same, or it is refused before a
password is sent and the agent logs an error. CISCO_REPIN=1 replaces the stored identity with whatever the switch
presents on the first connection of each kind after the agent starts (after a switch was replaced, reset or given
a new certificate); unset it again afterwards. The other backends that use TLS or SSH pin the same way,
each with its own *_REPIN.

SSH: with a pin, asyncssh checks the host key during the key exchange (known_hosts given as a list of trusted
keys), so the password is never offered to another key. TLS: the certificate is checked right after the handshake,
before the HTTP request (and its Authorization header) is written. The certificate itself is not validated against
a CA: the Catalyst's is self-signed, so its SHA-256 fingerprint is the identity.
"""

import asyncio
import datetime
import functools
import getpass
import hashlib
import http.client
import json
import logging
import os
import ssl
import threading
import time
import urllib.request

import asyncssh

log = logging.getLogger("dragoman.pin")
LOUD_EVERY = 300   # seconds between repeats of the same mismatch error (each read would log it otherwise)
CLOSE_TIMEOUT = 5  # seconds an SSH connection gets to close
# The clock the SSH gap is read from (a name of its own, so a test can move it without moving the event loop's).
_monotonic = time.monotonic


class PinMismatch(ConnectionError):
    """The switch presented an identity other than the pinned one. An OSError, so callers that survive a failed
    connection survive this too, and nothing more is sent."""


class Pins:
    def __init__(self, state_dir, repin=None, repin_var="CISCO_REPIN"):
        self.path = os.path.join(state_dir, "pins.json")
        self.repin = os.environ.get("CISCO_REPIN", "0") == "1" if repin is None else repin
        self.repin_var = repin_var   # the setting the log tells the operator to use
        self.repinned = set()   # identities re-pinned in this run (CISCO_REPIN acts once per identity)
        self.lock = threading.Lock()
        # A switch that answers a connection that follows the last one too closely with the plain text "Protocol
        # mismatch." (the SG300 does, about one connect in twenty; found 2026-12-29: none in 30 connects 3 s apart).
        # asyncssh reads the text as a packet length and fails with "Max packet size exceeded". It happens before any
        # login, so nothing has been sent: `ssh_gap` seconds are left between two connections to the same switch,
        # and a connect that still fails that way is tried `ssh_retries` more times. Off (0) unless a backend sets them.
        self.ssh_gap = 0.0
        self.ssh_retries = 0
        self._touched = {}      # ident -> the time of the last connect or close
        self._said = {}
        self._refused = set()   # identities whose last connection was refused (the health check reports them)
        try:
            with open(self.path) as fh:
                self.pins = json.load(fh)
        except FileNotFoundError:
            self.pins = {}
        except (OSError, ValueError) as exc:
            # An unreadable pin file must not turn into "nothing pinned, trust anything".
            raise RuntimeError(f"{self.path} is unreadable ({exc}); fix or delete it to pin again") from None

    def _save(self):
        tmp = self.path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(self.pins, fh, indent=1)
        os.replace(tmp, self.path)

    def expected(self, ident):
        """The pinned value for ident, or None while it is to be (re)pinned."""
        with self.lock:
            if self.repin and ident not in self.repinned:
                return None
            return self.pins.get(ident, {}).get("value")

    def check(self, ident, value, shown):
        """Compare what the switch presented with the pin; pin it when there is none (or CISCO_REPIN is on).
        `shown` is a human-readable fingerprint for the log. Raises PinMismatch."""
        with self.lock:
            old = self.pins.get(ident, {}).get("value")
            if self.repin and ident not in self.repinned:
                self.repinned.add(ident)
                if old != value:
                    was = self.pins.get(ident, {}).get("fingerprint")
                    self.pins[ident] = {"value": value, "fingerprint": shown, "pinned": _now()}
                    self._save()
                    log.warning("pin: %s RE-PINNED to %s (%s=1)%s; unset %s now", ident, shown, self.repin_var,
                                f", replacing {was}" if was else "", self.repin_var)
                return
            if old is None:
                self.pins[ident] = {"value": value, "fingerprint": shown, "pinned": _now()}
                self._save()
                log.info("pin: first connection to %s, pinned %s", ident, shown)
                return
            if old == value:
                self._refused.discard(ident)
                return
            self._loud(ident, f"pin: REFUSED {ident}: it presented {shown}, pinned is {self.pins[ident]['fingerprint']}"
                              f" (since {self.pins[ident].get('pinned')}). Someone may be intercepting the switch's "
                              "management traffic. Nothing was sent. If the switch was replaced, reset or given a new "
                              f"key or certificate, restart the agent once with {self.repin_var}=1")
        raise PinMismatch(f"{ident} presented {shown}, not the pinned identity")

    def _loud(self, ident, msg):
        self._refused.add(ident)
        now = time.time()
        if now - self._said.get(ident, 0) >= LOUD_EVERY:
            self._said[ident] = now
            log.error(msg)

    def mismatch(self, ident, msg):
        with self.lock:
            self._loud(ident, msg)

    def ok(self, ident):
        """A connection to ident presented the pinned identity."""
        with self.lock:
            self._refused.discard(ident)

    def refused(self):
        """The identities whose last connection was refused, sorted."""
        with self.lock:
            return sorted(self._refused)

    # --- SSH -----------------------------------------------------------------------------------------------
    def touch(self, ident):
        with self.lock:
            self._touched[ident] = _monotonic()

    async def gap(self, ident):
        """Wait until `ssh_gap` seconds have passed since the last connect or close to ident."""
        if self.ssh_gap <= 0:
            return
        with self.lock:
            wait = self._touched.get(ident, float("-inf")) + self.ssh_gap - _monotonic()
        if wait > 0:
            await asyncio.sleep(wait)

    def ssh(self, host, port=22, **kw):
        """asyncssh.connect() with the host key pinned; awaitable and usable with `async with`, like connect()."""
        return _PinnedSSH(self, host, port, kw)

    # --- TLS -----------------------------------------------------------------------------------------------
    def https_handler(self):
        """A urllib handler whose connections check the server certificate against the pin."""
        return _Handler(self)

    def https(self, host, port, timeout):
        """An http.client connection that checks the server certificate against the pin each time it connects, before
        it sends a request."""
        return _PinnedHTTPS(self, host, port, timeout=timeout, context=ssl._create_unverified_context())


def _named():
    """asyncssh looks up the name of the user this runs as, and fails when there is none, though every login here has a name of its
    own. A container run as another user than the image's (99:100 on Unraid, or one's own with `--user`) has none."""
    try:
        getpass.getuser()
    except (KeyError, OSError):      # KeyError before Python 3.13
        os.environ["LOGNAME"] = "dragoman"


def _now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


class _PinnedSSH:
    def __init__(self, pins, host, port, kw):
        self.pins, self.host, self.port, self.kw = pins, host, port, kw
        self.conn = None

    async def _connect(self, ident, known):
        """asyncssh.connect(), `ssh_gap` seconds after the last use of the switch, tried again when the switch answers
        with text instead of an SSH packet (see Pins.__init__). Only that error is retried: it comes before any login."""
        _named()
        tries = 1 + self.pins.ssh_retries
        for attempt in range(1, tries + 1):
            await self.pins.gap(ident)
            try:
                conn = await asyncssh.connect(self.host, self.port, known_hosts=known, **self.kw)
            except asyncssh.ProtocolError as exc:
                self.pins.touch(ident)
                if "Max packet size exceeded" not in str(exc) or attempt == tries:
                    raise
                log.info("pin: %s answered with text instead of an SSH packet (attempt %d of %d); trying again",
                         ident, attempt, tries)
                await asyncio.sleep(max(self.pins.ssh_gap, 1.0))
                continue
            self.pins.touch(ident)
            return conn

    async def _open(self):
        ident = f"ssh {self.host}:{self.port}"
        want = self.pins.expected(ident)
        known = ([asyncssh.import_public_key(want)], [], []) if want else None
        try:
            conn = await self._connect(ident, known)
        except asyncssh.HostKeyNotVerifiable as exc:
            self.pins.mismatch(ident, f"pin: REFUSED {ident}: its host key is not the pinned "
                                      f"{self.pins.pins.get(ident, {}).get('fingerprint')} ({exc}). Someone may be "
                                      "intercepting the switch's management traffic; no password was sent. If the "
                                      "switch was replaced or reset, restart the agent once with "
                                      f"{self.pins.repin_var}=1")
            raise PinMismatch(f"{ident}: host key is not the pinned one") from None
        except asyncssh.KeyExchangeFailed as exc:
            if want:   # the switch offers no host key of the pinned key's type: a new key, as far as we can tell
                self.pins.mismatch(ident, f"pin: REFUSED {ident}: it offers no host key of the pinned type ({exc}); "
                                          "if the switch was replaced or reset, restart the agent once with "
                                          f"{self.pins.repin_var}=1")
                raise PinMismatch(f"{ident}: no host key of the pinned type") from None
            raise
        if want:
            self.pins.ok(ident)
        else:
            key = conn.get_server_host_key()
            try:
                self.pins.check(ident, key.export_public_key("openssh").decode().strip(), key.get_fingerprint("sha256"))
            except PinMismatch:   # a second identity seen between our expected() and check(): drop it
                conn.close()
                raise
        return conn

    def __await__(self):
        return self._open().__await__()

    async def __aenter__(self):
        self.conn = await self._open()
        return self.conn

    async def __aexit__(self, *exc):
        self.conn.close()
        try:
            await asyncio.wait_for(self.conn.wait_closed(), CLOSE_TIMEOUT)
        except (OSError, asyncssh.Error):   # a timeout is an OSError
            self.conn.abort()
        self.pins.touch(f"ssh {self.host}:{self.port}")


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, pins, *args, **kw):
        super().__init__(*args, **kw)
        self.pins = pins

    def connect(self):
        super().connect()
        digest = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
        try:
            self.pins.check(f"tls {self.host}:{self.port}", digest, f"certificate sha256 {digest}")
        except PinMismatch:
            self.close()
            raise


class _Handler(urllib.request.HTTPSHandler):
    def __init__(self, pins):
        # The certificate is self-signed: no CA check, the fingerprint is the identity.
        super().__init__(context=ssl._create_unverified_context())
        self.pins = pins

    def https_open(self, req):
        return self.do_open(functools.partial(_PinnedHTTPS, self.pins), req, context=self._context)

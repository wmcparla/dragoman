"""The inform lifecycle rules a device must keep to stay adopted (docs/protocol.md, "Lifecycle").

  cfgversion   A pushed config's cfgversion is reported only once the backend has applied it. Until then the old
               one is reported, with `commit_errors`, and the controller keeps the device in Provisioning and
               sends the config again with every answer; the agent retries it with a growing pause, not on every
               inform (ConfigApply).
  authkey      `mgmt_cfg.authkey` is taken only while the device still holds the default key (adoption over
               inform). Once adopted, a stray or replayed one is ignored: taking it is the stuck-adopt bug. The
               SSH `set-adopt` key is not gated.
  Replay       Every answer but a noop carries the controller's clock (`server_time_in_utc`). On an adopted key one that
               is not newer than the last one taken is a recording played back, and is ignored (replayed).
  Forget       Network 10.6.109 sends a forgotten device one setdefault (in one lab trial none at all) and answers
               every later inform on its key with HTTP 400 and an empty body. Anyone on the path can send
               those, so a run of them on an adopted key is only logged, unless DEVICE_FORGET_ON_REJECT=1 has it
               treated as the setdefault it missed (RejectedKey).
  URLs         An inform URL the controller hands over (mgmt_cfg, set-adopt) must be http(s) with an IP-literal
               host; anything else is ignored and the old URL kept. The URL the agent reports always carries an IP
               literal: the controller refuses a hostname there ("invalid inform_ip", HTTP 400).

The authkey gate and the missed-Forget rule follow unifi-emu (docs/PROTOCOL.md) and disunified
(internal/informloop/rejectedkey.go), both MIT (NOTICE); the behaviour was checked against our lab controller.
"""

import ipaddress
import logging
import re
import socket
import time
import urllib.parse

import inform

log = logging.getLogger("dragoman")

# A pushed config that failed is applied again after RETRY_FIRST seconds, doubling up to RETRY_MAX.
RETRY_FIRST, RETRY_MAX = 30, 600
# Missed Forget: this many empty-body 400s on an adopted key, spread over at least this many seconds (disunified's
# recorded run: three informs over 2 min 28 s; the time keeps a fast start-up cadence from reaching the count).
REJECTED_INFORMS, REJECTED_AFTER = 3, 120
MAX_URL = 2048


def accept_authkey(state, key):
    """Whether a mgmt_cfg authkey may replace the device's key: only while it still holds the default key."""
    return bool(key) and key != inform.DEFAULT_KEY and state.get("authkey") == inform.DEFAULT_KEY


def url_problem(url):
    """Why a controller-supplied inform URL is refused, or None when it is acceptable: absolute http(s), an IP
    literal host, a valid port, no credentials, query or fragment, at most 2048 characters."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        return "empty or too long"
    if any(c.isspace() or not c.isprintable() for c in url):
        return "contains whitespace or control characters"
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port   # raises ValueError for a port outside 0-65535 or not a number
    except ValueError as exc:
        return f"not a URL ({exc})"
    if parts.scheme not in ("http", "https"):
        return f"scheme {parts.scheme!r} is not http or https"
    if parts.username is not None or parts.password is not None:
        return "carries credentials"
    if parts.query or parts.fragment:
        return "carries a query or fragment"
    if port == 0:
        return "port 0"
    try:
        ipaddress.ip_address(parts.hostname or "")
    except ValueError:
        return f"host {parts.hostname!r} is not an IP address"
    return None


def replayed(state, reply):
    """Whether an answer on an adopted key is one the agent has had before (or older): its server_time_in_utc is not
    past the newest one taken. Otherwise its time is kept as state["last_answer"] (saved by the caller). A controller
    that never sent a time is not checked; once one has, an answer without it is refused.

    The mark only rises, whatever our own clock shows: a time server's word is not sealed with the key, so a clock set
    back to the day of a recording must not let it in. A controller whose clock was ahead is therefore not heard until
    it passes the mark, or until the device is adopted again (docs/protocol.md, "No answer twice")."""
    last = state.get("last_answer")
    try:
        sent = int(reply["server_time_in_utc"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return last is not None
    if last is not None and sent <= last:
        return True
    state["last_answer"] = sent
    return False


_resolved = {}   # url -> (time, url with an IP literal)
RESOLVE_TTL = 300


def ip_literal(url):
    """`url` with its host replaced by the IPv4 address it resolves to, for the inform's `inform_url` field (the
    controller refuses a hostname there). Cached for five minutes; left as it is when it cannot be resolved."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        ipaddress.ip_address(host or "")
        return url
    except ValueError:
        pass
    t, out = _resolved.get(url, (0, None))
    if out is None or time.time() - t >= RESOLVE_TTL:
        try:
            addr = socket.getaddrinfo(host, parts.port or 8080, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            netloc = addr + (f":{parts.port}" if parts.port else "")
            out = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        except (OSError, IndexError, TypeError):
            out = out or url
        _resolved[url] = (time.time(), out)
    return out


SAID = {"vlan-access": r"switch\.vlan\.", "stp": r"switch\.(port\.\d+\.)?stp\.", "poe": r"switch\.port\.\d+\.poe="}


def outdated(text, offers, had=None):
    """Whether a saved system_cfg is from before the backend offered all of `offers`, as after an upgrade: the controller wrote
    nothing about the new ones, and sends a config that does only for a cfgversion it does not know. `had` is what was offered when
    the config came; None: not written down, and then the config itself shows it."""
    if had is not None:
        return bool(set(offers) - set(had))
    return any(name in offers and not re.search("^ *" + line, text, re.M) for name, line in SAID.items())


class ConfigApply:
    """Which pushed config is applied and which is still owed.

    The state dict (saved by the caller) holds `cfgversion`, the last config applied (or claimed: claim()),
    `applied_cfg`, the last one really applied, and `pending_cfg` while a
    pushed one has failed: {"cfgversion", "error", "tries", "next_try"}. The controller sends a config it has not
    seen confirmed with every answer; a failed one is tried again only when its pause is over."""

    def __init__(self, state):
        self.state = state

    @property
    def pending(self):
        return self.state.get("pending_cfg") or None

    def due(self, version, now=None):
        """Whether to apply a pushed config with this cfgversion now.

        A version the agent really applied (`applied_cfg`: `cfgversion` alone is also set by claim(), for a version
        that came without a config) is not due again when nothing else is owed: the controller sends the config it
        has not seen confirmed with every answer, so it would be pushed over and over. While another config is owed
        (v2 was refused, and some of its lines may be on the device), the applied one is due: applying it again puts
        back what part of v2 went in, and sets what the backend works towards (drift repair) to v1, not v2.
        """
        p = self.pending
        if not p and version and version == self.state.get("cfgversion") == self.state.get("applied_cfg"):
            return False
        if not p or p.get("cfgversion") != version:
            return True
        return (time.time() if now is None else now) >= p.get("next_try", 0)

    def waiting(self, version, now=None):
        """Whether a pushed config with this cfgversion is the one that failed and its pause is not over yet."""
        p = self.pending
        return bool(p) and p.get("cfgversion") == version and not self.due(version, now)

    def done(self, version, ok, error=None, now=None):
        """Record the outcome of applying `version`."""
        now = time.time() if now is None else now
        if ok:
            if version:
                self.state["cfgversion"] = self.state["applied_cfg"] = version
            self.state.pop("pending_cfg", None)
            return
        p = self.pending if self.pending and self.pending.get("cfgversion") == version else {"tries": 0}
        tries = p["tries"] + 1
        pause = min(RETRY_FIRST * 2 ** (tries - 1), RETRY_MAX)
        self.state["pending_cfg"] = {"cfgversion": version, "error": error or "apply failed", "tries": tries,
                                     "next_try": now + pause}
        log.info("config %s not applied (%s); still reporting %s, next try in %d s", version,
                 error or "apply failed", self.state.get("cfgversion"), pause)

    def claim(self, version):
        """A cfgversion that came without a config (mgmt_cfg only): reported at once, unless it names the config
        that failed."""
        p = self.pending
        if version and not (p and p.get("cfgversion") == version):
            if version != self.state.get("cfgversion"):
                self.state.pop("applied_cfg", None)   # from before a Forget or a new adoption, it says nothing about this one
            self.state["cfgversion"] = version

    def report(self):
        """Inform fields: the applied cfgversion, and commit_errors while a pushed config is owed. (Network 10.6.109
        reads commit_errors only from gateways; a switch's is ignored, but it costs nothing and says why.)"""
        v = self.state.get("cfgversion", "?")
        out = {"cfgversion": v, "cfgversion_effective": v, "cfgversion_saved": v}
        if self.pending:
            out["commit_errors"] = f"cfgversion {self.pending['cfgversion']}: {self.pending['error']}"[:500]
        return out


# A backend's apply() result for a config it is holding back on purpose (cisco.py: the first push after an
# adoption, until the controller's config matches the switch). Not applied: the controller keeps the device in
# Provisioning, which is the only place the operator sees it without reading the agent's log.
HELD = "held"


def apply_result(result):
    """A backend's apply() result as (ok, error): True is success; False means the switch refused lines, None that
    the push broke off, HELD that the backend holds the config back (cisco.py)."""
    if result is True:
        return True, None
    return False, {False: "the switch refused some lines", None: "the push to the switch broke off",
                   HELD: "held: the first config after adoption differs from the switch (agent log: first push)"}.get(
        result, f"backend returned {result!r}")


class RejectedKey:
    """A Forget the agent did not hear about.

    In the lab (Network 10.6.109) a device forgotten in the controller got one setdefault, in one trial none, and
    every later inform on its key HTTP 400 with an empty body (51 over eight minutes, until stopped). disunified saw
    the same on 11.0.99, and no such 400 in about 500 000 informs on keys that had not been forgotten. A controller that is down refuses or resets the connection or answers 503, and
    a 400 with a body is about the inform itself; neither counts. The other empty-body 400 we have seen, "invalid
    inform_ip", cannot happen on an adopted key while the agent reports an IP-literal inform_url.

    note() returns True once the run reads as a Forget (and `act` is set); without `act` it logs a warning once."""

    def __init__(self, act=False, informs=REJECTED_INFORMS, after=REJECTED_AFTER):
        self.act, self.informs, self.after = act, informs, after
        self.run, self.since, self.warned = 0, 0.0, False

    def note(self, status, body_len, adopted_key, now=None):
        """One answered inform: its HTTP status, body length and whether it was sent on an adopted key. Call it for
        every answer; an inform that got none (connection refused, timeout) should not be passed."""
        now = time.time() if now is None else now
        if status != 400 or body_len or not adopted_key:
            self.run, self.warned = 0, False
            return False
        if self.run == 0:
            self.since = now
        self.run += 1
        if self.run < self.informs or now - self.since < self.after:
            return False
        span = int(now - self.since)
        if self.act:
            log.info("the controller has refused this device's key %d times over %d s (HTTP 400, empty body): it "
                     "has forgotten the device; back to the default key (DEVICE_FORGET_ON_REJECT=1)",
                     self.run, span)
            self.run = 0
            return True
        if not self.warned:
            self.warned = True
            log.info("WARNING: the controller has refused this device's key %d times over %d s (HTTP 400, empty "
                     "body), which is how it answers a forgotten device. Keeping the key, since anyone on the path "
                     "could answer so; if you did forget it, remove state.json from STATE_DIR and restart to adopt "
                     "it again", self.run, span)
        return False

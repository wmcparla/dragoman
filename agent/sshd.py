"""The agent's SSH side: how a UniFi controller adopts a device, and the device's console.

When an admin presses Adopt, the controller logs in to the device over SSH with the factory login
(ubnt / ubnt) and runs a command that hands over the new inform URL and authkey (seen in the lab controller's
log: "SSH adopt ... uses_default_credentials[true]"). Without this the controller marks the device
ADOPT_FAILED and rejects its default-key informs. Once adopted, the login is the site's device credentials
instead (devauth.py).

Commands run nothing: the server parses the ones it recognises, answers exit 0 to every command, and logs each
one with any 32-hex key replaced by <key>. An interactive session gets the backend's console (the Catalyst's
CLI, cisco_cmd.py), and only after a login with the site's credentials: the factory login is public knowledge.

A backend that drives real hardware can refuse an adoption made with the factory login (`adopt_guard`): whoever
adopts the agent then runs the switch behind it, and before adoption, or after a Forget, that login is ubnt/ubnt.
"""

import asyncio
import collections
import logging
import os
import re
import shlex
import threading
import weakref

import asyncssh

from devauth import DeviceAuth
from settings import printable

log = logging.getLogger("dragoman.ssh")
HEX_KEY = re.compile(r"\b[0-9a-fA-F]{32}\b")
FAIL_DELAY = 2         # seconds before a refused password is answered
LOGIN_TIMEOUT = 30     # seconds a client has to authenticate
MAX_PENDING = 32       # connections not logged in yet, in all; one more drops the oldest from the address with the most
MAX_PENDING_SOURCE = 8 # from one address; one more drops its oldest (behind Docker's port publishing every client may share one)
MAX_OPEN = 32          # connections logged in, in all, and from one address: one more closes one the same way. The
MAX_OPEN_SOURCE = 8    # controller opens one for an adoption; without a limit the public login could use up every descriptor
MAX_COMMAND = 4096     # characters; set-adopt with a URL and a key is about 150


class Gate:
    """What the connections of one server share: those not logged in yet, those that are, and a lock per source address that lets one
    password be checked at a time. A refusal holds the lock for FAIL_DELAY, so guessing over many connections is no
    faster than over one. At the limit the oldest waiting connection goes, not the new one: idle connections
    cannot keep the controller out. At the limit for all it is the oldest from the address that has the most: clients that
    keep reconnecting from a few addresses drop each other, not the controller's login from its own address. From more
    addresses than the limit, one connection each, they still can: nothing tells them from the controller."""

    def __init__(self):
        self.pending = {}   # connection -> source address, oldest first
        self.open = {}      # the same for those logged in
        self.locks = weakref.WeakValueDictionary()

    @staticmethod
    def _add(table, conn, source, per_source, total):
        table[conn] = source
        counts = collections.Counter(table.values())
        if counts[source] > per_source:
            old = next(c for c, s in table.items() if s == source)
        elif len(table) > total:
            most = max(counts.values())
            old = next(c for c, s in table.items() if counts[s] == most)
        else:
            return
        del table[old]
        old.abort()

    def add(self, conn, source):
        self._add(self.pending, conn, source, MAX_PENDING_SOURCE, MAX_PENDING)

    def logged_in(self, conn, source):
        self.pending.pop(conn, None)
        self._add(self.open, conn, source, MAX_OPEN_SOURCE, MAX_OPEN)

    def done(self, conn):
        self.pending.pop(conn, None)
        self.open.pop(conn, None)

    def close_ended(self):
        """Close the sessions whose login the site no longer has."""
        for conn in list(self.open):
            if conn.get_owner().ended():
                log.info("ssh: session closed: its login is no longer the site's")
                conn.close()

    def lock(self, source):
        lock = self.locks.get(source)
        if lock is None:
            lock = self.locks[source] = asyncio.Lock()
        return lock


class Server(asyncssh.SSHServer):
    def __init__(self, auth, gate=None):
        self.auth, self.gate = auth, gate or Gate()
        self.conn = self.source = None
        self.login = None    # 'factory' or 'site' once a password was accepted
        self.user = self.account = None   # the site's user it was, and the password hash it had then

    def connection_made(self, conn):
        self.conn, self.source = conn, (conn.get_extra_info("peername") or ("?",))[0]
        self.gate.add(conn, self.source)

    def connection_lost(self, exc):
        self.gate.done(self.conn)

    def auth_completed(self):
        self.gate.logged_in(self.conn, self.source)

    def ended(self):
        """Whether this is a site login the site has since changed or taken back (a Forget, another password)."""
        return self.login == "site" and (self.account is None or self.auth.account(self.user) != self.account)

    def begin_auth(self, username):
        return True

    def password_auth_supported(self):
        return True

    async def validate_password(self, username, password):
        # The crypt check runs off the event loop, and a refusal costs the client FAIL_DELAY: guessing is slow and
        # cannot stall the other sessions.
        async with self.gate.lock(self.source):
            self.user, self.account = username, self.auth.account(username)
            self.login = await asyncio.to_thread(self.auth.check, username, password)
            if self.login is None:
                log.info("ssh: password refused (%s)",
                         "site credentials only" if self.auth.adopted else "factory login only")
                await asyncio.sleep(FAIL_DELAY)
        return self.login is not None


def parse(command, on_adopt):
    """Act on the commands we understand. Returns the text to send back."""
    for part in re.split(r"[;&|]+", command):
        try:
            words = shlex.split(part)
        except ValueError:
            continue
        if not words:
            continue
        name = os.path.basename(words[0])
        if name in ("syswrapper.sh", "mca-cli-op") and len(words) >= 3 and words[1] in ("set-adopt", "set-inform"):
            url = words[2]
            key = words[3] if words[1] == "set-adopt" and len(words) > 3 else None
            on_adopt(url, key)
    return ""


# The controller's SSH client is old (no ed25519 host keys), so offer RSA and ECDSA host keys and keep the
# older key exchanges and ciphers it may need, as a real UniFi device's server does. The weak ones protect only the
# factory login (public anyway) and the controller's set-adopt; keep the port off networks you do not trust.
HOST_KEYS = (("ssh_host_rsa_key", "ssh-rsa", {"key_size": 2048}), ("ssh_host_ecdsa_key", "ecdsa-sha2-nistp256", {}))
def _names(algs):
    return [a.decode("ascii") for a in algs]


LEGACY = dict(
    kex_algs=_names(asyncssh.kex.get_kex_algs()),
    encryption_algs=_names(asyncssh.encryption.get_encryption_algs()),
    mac_algs=_names(asyncssh.mac.get_mac_algs()),
    signature_algs=_names(asyncssh.public_key.get_public_key_algs()),
)


NO_CONSOLE = "This device has no console.\r\n"


async def handle(process, on_adopt, shell, adopt_guard=None):
    if process.get_extra_info("connection").get_owner().ended():
        process.stderr.write("the device login has changed: log in again\n")
        process.exit(1)
        return
    if process.command is None:
        # An interactive session: the controller's debug console, or an admin with ssh.
        login = process.get_extra_info("connection").get_owner().login
        if login == "site" and shell:
            log.info("ssh: console session opened")
            try:
                await shell(process)
            finally:
                log.info("ssh: console session closed")
            return
        process.stdout.write(NO_CONSOLE if shell is None else
                             "Log in with the site's device credentials for the console.\r\n")
        process.exit(1)
        return
    command = process.command
    log.info("ssh command: %s", printable(HEX_KEY.sub("<key>", command)[:300]))
    if len(command) > MAX_COMMAND:
        process.stderr.write("command too long\n")
        process.exit(1)
        return
    login = process.get_extra_info("connection").get_owner().login
    refused = []

    def guarded(url, key):
        reason = adopt_guard(login, url) if adopt_guard else None
        if reason:
            refused.append(reason)
            log.info("ssh: adoption refused: %s", reason)
        else:
            on_adopt(url, key, login)
    out = parse(command, guarded)
    if refused:
        process.stderr.write(f"adoption refused: {refused[0]}\n")
        process.exit(1)
        return
    if out:
        process.stdout.write(out)
    process.exit(0)


async def create(on_adopt, state_dir, port=22, auth=None, shell=None, adopt_guard=None):
    """The SSH server: auth decides logins (factory only by default); shell(process) serves a console and
    ends the process; adopt_guard(login, url) returns a reason to refuse set-adopt/set-inform (url: the new inform
    URL), or None."""
    auth = auth or DeviceAuth()
    paths = []
    for name, alg, kwargs in HOST_KEYS:
        path = os.path.join(state_dir, name)
        if not os.path.exists(path):
            asyncssh.generate_private_key(alg, **kwargs).write_private_key(path)
            os.chmod(path, 0o600)
        paths.append(path)
    # No line editor: a console passes keystrokes through raw, so IOS does its own echo, "?" help and completion.
    # max_startups: asyncssh's own limit refuses new connections at random once ten wait, which would let idle ones keep
    # the controller out. The gate limits them, and drops an old one.
    gate = Gate()
    server = await asyncssh.create_server(lambda: Server(auth, gate), "", port, server_host_keys=paths,
                                          process_factory=lambda p: handle(p, on_adopt, shell, adopt_guard),
                                          encoding="utf-8", line_editor=False, login_timeout=LOGIN_TIMEOUT,
                                          max_startups=None, **LEGACY)
    loop = asyncio.get_running_loop()
    auth.on_change = lambda: loop.call_soon_threadsafe(gate.close_ended)   # called from the inform loop's thread
    return server


async def serve(*args):
    await create(*args)
    log.info("ssh listening on port %d", args[2])
    await asyncio.Event().wait()


def start(on_adopt, state_dir, port=22, auth=None, shell=None, adopt_guard=None):
    """Run the SSH server in a background thread."""
    thread = threading.Thread(target=lambda: asyncio.run(serve(on_adopt, state_dir, port, auth, shell, adopt_guard)),
                              daemon=True, name="sshd")
    thread.start()
    return thread

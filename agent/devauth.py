"""Who may log in to the agent's SSH server, the way a real UniFi device decides it (docs/protocol.md).

Unadopted, or reset with setdefault: the factory login ubnt / ubnt, which the controller uses to adopt.
Once the controller's system_cfg arrives, only the site's device credentials it carries: users.N.name and
users.N.password, a crypt hash (the site's Device SSH Authentication setting). Factory credentials stop working
then, as on a real switch, and come back only with setdefault.

Logs never name the site's user: it is half of the credential.
"""

import logging
import re
import threading

from passlib.context import CryptContext

log = logging.getLogger("dragoman.ssh")
FACTORY = ("ubnt", "ubnt")
# Hashes a controller may send; "x" or "*" (a disabled account such as users.N.name=nobody) matches none.
CRYPT = CryptContext(schemes=["sha512_crypt", "sha256_crypt", "md5_crypt"])
NO_LOGIN_SHELLS = ("/bin/false", "/sbin/nologin", "/usr/sbin/nologin")


def site_users(system_cfg):
    """{name: hash} of the accounts system_cfg allows to log in, or None when it has no users section at all."""
    kv = {}
    for line in system_cfg.split("\n"):
        k, sep, v = line.partition("=")
        if sep:
            kv[k.strip()] = v.strip()
    if not any(k.startswith("users.") for k in kv):
        return None
    if kv.get("users.status", "enabled") != "enabled":
        return {}
    users = {}
    for idx in sorted({m.group(1) for k in kv if (m := re.fullmatch(r"users\.(\d+)\.name", k))}, key=int):
        name, pw = kv[f"users.{idx}.name"], kv.get(f"users.{idx}.password", "")
        if kv.get(f"users.{idx}.status", "enabled") != "enabled" or kv.get(f"users.{idx}.shell") in NO_LOGIN_SHELLS:
            continue
        if name and CRYPT.identify(pw):
            users[name] = pw
    return users


class DeviceAuth:
    """The current login rule; configure() and reset() come from the inform loop, check() from the SSH thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._users = None          # None: factory login; a dict: the site's accounts
        self._passwords = True      # sshd.auth.passwd
        self.on_change = lambda: None   # called after each configure() and reset(): sshd.py ends the logins that no longer count

    @property
    def adopted(self):
        with self._lock:
            return self._users is not None

    def configure(self, system_cfg):
        users = site_users(system_cfg)
        passwords = not re.search(r"(?m)^sshd\.auth\.passwd=disabled\s*$", system_cfg)
        with self._lock:
            changed = (users is not None) != (self._users is not None) or passwords != self._passwords
            if users is not None:
                self._users = users
            self._passwords = passwords
        if users is None:
            log.info("ssh: system_cfg carries no device credentials; factory login stays")
        elif changed:
            log.info("ssh: site device credentials in use (%d account%s)%s; factory login off", len(users),
                     "" if len(users) == 1 else "s", "" if passwords else ", password login disabled by the site")
        self.on_change()

    def reset(self):
        with self._lock:
            had, self._users, self._passwords = self._users is not None, None, True
        if had:
            log.info("ssh: back to the factory login")
        self.on_change()

    def account(self, username):
        """The password hash with which the site lets this user in now, or None."""
        with self._lock:
            return self._users.get(username) if self._users and self._passwords else None

    def check(self, username, password):
        """'site', 'factory' or None (refused)."""
        with self._lock:
            users, passwords = self._users, self._passwords
        if users is None:
            return "factory" if (username, password) == FACTORY else None
        if not passwords:
            return None
        # An unknown name is checked against a login the site has: refused at once, or by a hash with other rounds, it would
        # show in the time which names are right.
        h = users.get(username) or next(iter(users.values()), None)
        try:
            right = h is not None and CRYPT.verify(password, h)
        except ValueError:
            return None
        return "site" if right and username in users else None

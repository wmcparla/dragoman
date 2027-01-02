"""What the agent reports after the controller's one-off messages (docs/protocol.md, "One-off messages").

  locate   "locating": true from set-locate until unset-locate (or a restart), as a real switch reports it; the
           backend lights whatever it has (cisco_cmd.py).
  upgrade  the agent has no firmware to install, and behaves like a device that upgraded, so the controller stops
           showing the update as pending: no informs for DEVICE_UPGRADE_SILENCE seconds (default 90), then an uptime
           that starts again from zero and the requested version. Nothing is downloaded. The version is kept in the
           state file for as long as DEVICE_VERSION stays the same; a new DEVICE_VERSION wins. DEVICE_ACCEPT_UPGRADE=0
           ignores the message, and a scheduled update then holds the device as upgrading.
"""

import logging
import os
import re
import time

log = logging.getLogger("dragoman")
ACCEPT_UPGRADE = os.environ.get("DEVICE_ACCEPT_UPGRADE", "1") == "1"
UPGRADE_SILENCE = int(os.environ.get("DEVICE_UPGRADE_SILENCE", "90"))


class Device:
    def __init__(self, base_version):
        self.base = base_version
        self.locating = False
        self.restarted = None   # when a pretended restart ended (uptime counts from here)

    def note_cmd(self, reply):
        if reply.get("cmd") in ("set-locate", "unset-locate"):
            self.locating = reply["cmd"] == "set-locate"

    def note_restart(self):
        self.locating = False

    def version(self, state):
        fw = state.get("firmware") or {}
        return fw["version"] if fw.get("base") == self.base and fw.get("version") else self.base

    def uptime(self, uptime, now):
        return uptime if self.restarted is None else max(0, min(uptime, int(now - self.restarted)))

    def upgrade(self, reply, state):
        """Act on an upgrade message; returns the seconds until the next inform. Updates state (caller saves it)."""
        version = str(reply.get("version", ""))
        if not ACCEPT_UPGRADE:
            log.info("upgrade to %s requested: ignored (DEVICE_ACCEPT_UPGRADE=0)", version)
            return 10
        if not re.fullmatch(r"\d+(\.\d+){2,3}", version):
            log.info("upgrade: version %r not understood; ignored", version)
            return 10
        log.info("upgrade to %s: pretending to install it (nothing downloaded); silent for %d s", version,
                 UPGRADE_SILENCE)
        state["firmware"] = {"version": version, "base": self.base}
        self.restarted = time.time() + UPGRADE_SILENCE
        self.note_restart()
        return UPGRADE_SILENCE

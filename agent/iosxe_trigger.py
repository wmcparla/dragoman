"""Request one switch-owned EEM cycle from a user EXEC session.

The caller authorises one pinned physical port, journals the request before
transmission and verifies delivery independently. Never retry an uncertain reply.
"""

import asyncio
import inspect
import re

import cisco_session
from iosxe_power import PowerCLI, PowerError


TIMEOUT = 45
_PORT = re.compile(r"GigabitEthernet[1-8]/0/([1-9]|[1-3][0-9]|4[0-8])")


async def _prompt(process, host=None, expected=None):
    """Read a short, echoed transaction ending at the same user EXEC prompt.
    A privilege change or even one unexpected output line invalidates the reply."""
    text = ""
    while len(text) < 8192:
        part = await process.stdout.read(1024)
        if not part:
            raise PowerError("closed EEM session")
        text += part
        match = cisco_session.PROMPT_RE.search(text)
        if not match:
            continue
        if match[2] or match[3] != ">" or (host is not None and match[1] != host):
            raise PowerError("unexpected EEM user prompt")
        if expected is not None:
            lines = [line.strip(" \t\r") for line in text[:match.start()].split("\n")]
            if [line for line in lines if line] != expected:
                raise PowerError("unconfirmed EEM response")
        return match[1]
    raise PowerError("excessive EEM response")


class CycleTrigger:
    """The only mutating request is dgmcyclepN, where N comes from the verified
    physical interface. Restrict the account and the trigger on the switch too."""

    def __init__(self, host, user, password, pins, fingerprint, *, port=22):
        self._auth = PowerCLI(host, user, password, pins, fingerprint, port=port)

    async def _session(self, panel, before_write):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TIMEOUT
        auth = self._auth
        await auth._pin()
        async with auth.pins.ssh(auth.host, auth.port, username=auth.user, password=auth.password, config=None,
                                 agent_path=None, client_keys=None, preferred_auth="password") as conn:
            process = await conn.create_process(term_type="vt100", term_size=(200, 50))
            host = await _prompt(process)
            process.stdin.write("show privilege\n")
            await _prompt(process, host, ["show privilege", "Current privilege level is 1"])
            # Leave time for the switch's own wait and the final acknowledgement.
            # The local journal callback can block the loop, so recheck afterwards.
            if loop.time() + 15 >= deadline:
                raise PowerError("insufficient time to trigger EEM")
            if before_write() is not None or loop.time() + 15 >= deadline:
                raise PowerError("EEM journal or deadline check failed")
            command = "dgmcyclep" + panel
            process.stdin.write(command + "\n")
            await _prompt(process, host, [command, "DG" + panel + "AUTO"])

    def trigger(self, ifname, before_write):
        """Require a synchronous callback that returns None on success or raises."""
        match = _PORT.fullmatch(ifname) if isinstance(ifname, str) else None
        if not match or not callable(before_write) or inspect.iscoroutinefunction(before_write):
            raise PowerError("expected a verified built-in copper interface and journal callback")
        try:
            asyncio.run(asyncio.wait_for(self._session(match[1], before_write), TIMEOUT))
        except Exception as exc:
            # Include neither raw terminal output nor details of the local journal.
            raise PowerError(f"EEM cycle not confirmed ({type(exc).__name__})") from None

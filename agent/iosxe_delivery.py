"""One fresh read after a Catalyst cycle. Later ticks can check again without writing."""

import re
import time

import snmp


def confirm_delivery(client, port, target=None, uplink_index=None):
    """Check the recorded port identity against live tables under a single deadline.

    Negotiation can finish before the watt meter updates or the client is learned.
    False leaves the cycle pending. Never infer delivery from the displayed port table.
    """
    from iosxe_poe import CycleTarget, Port, physical

    if client.end is not None or not isinstance(port, Port) or not isinstance(port.name, str):
        return False
    match = re.fullmatch(r"GigabitEthernet([1-8])/0/([1-9]|[1-3][0-9]|4[0-8])", port.name)
    if not match or port.index == uplink_index:
        return False
    if target is not None and (not isinstance(target, CycleTarget) or not uplink_index):
        return False

    client.end, client.late = time.monotonic() + 10, False
    try:
        ifs = {k: client.walk(snmp.PORT_COLUMNS[k]) for k in ("type", "admin", "oper", "name", "descr")}
        aliases = client.walk(snmp.ALIAS)
        poe = {k: client.walk(snmp.POE_COLUMNS[k]) for k in ("admin", "enable", "detect", "entity")}
        live = physical(int(match[2]), match[1], port.index, ifs, aliases, poe)
        if live.identity != port.identity or live.mode != "auto" or not live.delivering:
            return False
        if target is not None:
            # Includes the meter, uplink and the full learned client table.
            target.verify(client, live, ifs, uplink_index)
        else:
            drawn = client.walk(snmp.POE_COLUMNS["drawn"]).get(live.pse)
            if type(drawn) is not int or not 0 < drawn <= 30000:
                return False
        return not client.late and time.monotonic() <= client.end
    except (OSError, ValueError, AttributeError, LookupError, TypeError, OverflowError):
        # A missing, malformed or unreachable table is never a positive recovery.
        return False
    finally:
        client.end = None

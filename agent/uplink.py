"""Which port leads to the router, when the backend's _UPLINK setting does not say. UniFi draws the switch under whatever is on the
port flagged as its uplink: under its own access point, if that is the port picked (issue #160)."""
import logging

import identity

log = logging.getLogger("dragoman.switch")

ACCESS_POINT, ROUTER = "access point", "router"


def kind(enabled):
    """What an LLDP neighbour is, from the system capabilities it has enabled (a BITS value, first octet: other, repeater, bridge,
    WLAN access point, router). A UniFi access point enables bridge, access point and router, a UniFi gateway router alone; both
    list an access point among those they support."""
    bits = enabled[0] if enabled else 0
    return ACCESS_POINT if bits & 0x10 else ROUTER if bits & 0x08 and not bits & 0x20 else None


class Guess:
    """Picks the uplink's row and logs each new choice once."""

    def __init__(self):
        self._said = None

    def pick(self, rows, gateways=(), kinds=None):
        """`gateways` are MACs of the router besides the one the agent's own host uses, `kinds` {UniFi port: kind()}."""
        live, kinds = [r for r in rows if r["up"]], kinds or {}
        macs = {m.lower() for m in (*gateways, identity.network().get("gateway_mac")) if m}
        row, why = next((r for r in live if any(m["mac"].lower() in macs for m in r["mac_table"])), None), "the router's MAC is on it"
        if row is None:
            routers = [r for r in live if kinds.get(r["port_idx"]) == ROUTER]
            row, why = routers[0] if len(routers) == 1 else None, "its LLDP neighbour is a router"
        if row is None:
            # A router with Wi-Fi of its own looks like an access point, but only it can be the way to the spanning tree's root.
            left = [r for r in live if kinds.get(r["port_idx"]) != ACCESS_POINT or r.get("stp_role") == "root"]
            row = max(left, key=lambda r: (r["mac_table_count"], r.get("stp_role") == "root"), default=None)
            why = "it has learned the most MACs"
        said = row and (row["port_idx"], why)
        if said and said != self._said:
            log.info("uplink: taken to be port %d (%s): %s. If that is wrong, name the port in the backend's _UPLINK setting",
                     row["port_idx"], row["name"], why)
        self._said = said or self._said
        return row

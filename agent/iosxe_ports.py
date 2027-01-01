"""Constrained 3850 port profiles. A matching fresh push arms one change.
No drift repair, controller writes, SNMP SET or automatic command retries.
"""

import logging
import os
import time

import iosxe_profiles
import lifecycle
import snmp
from iosxe_poe import ControllerGuard, IosXePoeBackend, Refused, reason
from iosxe_port_cli import PortCLI

log = logging.getLogger("dragoman.iosxe_ports")


class IosXePortsBackend(ControllerGuard, snmp.SnmpBackend):
    label, docs = "iosxe_port", "docs/iosxe-ports.md"
    read_only, skip_saved_config = False, True
    features = snmp.SnmpBackend.features | {"vlan-access", "vlan-tagging"}
    with_power = False

    def __init__(self, state_dir, mac=None):
        self.policy = iosxe_profiles.from_env(os.environ)
        if not self.policy or (os.environ.get("IOSXE_POE_CONTROL") == "1") != self.with_power:
            raise ValueError("inconsistent IOS XE writer selection")
        self.previous = None
        if self.with_power:
            # The PoE backend also constructs the shared SNMP client, pin store and first-push guard.
            super().__init__(state_dir, mac)
        else:
            super().__init__(state_dir, mac, os.environ.get("IOSXE_PORT_APPLY") == "1")
        if self.sfp and self.sfp.member != self.policy.member:
            raise ValueError("IOSXE_PORT_MEMBER must match IOSXE_SFP_PORTS")
        self.port_cli = None
        if self.apply_enabled:
            self.port_cli = PortCLI(self.host, os.environ["IOSXE_PORT_USER"], os.environ["IOSXE_PORT_PASSWORD"],
                                    self.pins, os.environ["IOSXE_PORT_HOST_KEY"])

    def adopted(self):
        self.previous = None
        super().adopted()

    def forgotten(self):
        self.previous = None
        super().forgotten()

    def _interface(self, n):
        return self.sfp.interface(n) if self.sfp else f"GigabitEthernet{self.policy.member}/0/{n}"

    def command(self, reply):
        if self.with_power and self.previous is not None:
            super().command(reply)

    @snmp.in_time
    def _verify_map(self, profiles):
        start = time.monotonic()
        ifs = self._ports()
        if self.ports != self.policy.indices or self._stale_since:
            raise Refused("incomplete, changed or stale port map")
        if not self.sfp:
            # With optics the entire plan was already checked by _ports().
            for n, idx in enumerate(self.ports, 1):
                for field, expected in (("name", f"Gi{self.policy.member}/0/{n}"), ("descr", self._interface(n))):
                    matches = [i for i, v in ifs[field].items() if snmp.label(v) == expected]
                    if matches != [idx] or ifs["type"].get(idx) not in snmp.ETHERNET:
                        raise Refused("expected a unique Ethernet interface at each ifIndex")
        if ifs["oper"].get(self.ports[self.uplink - 1]) != 1:
            raise Refused("uplink is down or missing")
        for n, profile in profiles.items():
            if ifs["admin"].get(self.ports[n - 1]) != (1 if profile.enabled else 2):
                raise Refused(f"port {n}: administrative state differs from baseline")
        if (any(set(members) & profiles.keys() for members in self._channels().values())
                or any(row["port_idx"] in profiles and (row.get("is_uplink") or row.get("lag_member"))
                       for row in self.table())):
            raise Refused("an allowed port is an uplink or aggregation member")
        if self.client.late or time.monotonic() - start > 10:
            raise Refused("incomplete or slow port read")

    def apply(self, system_cfg):
        # A failed push never leaves the backend armed for a controller retry.
        guard = self._guard()
        previous, self.previous = self.previous, None
        try:
            # Pinned profiles are veto-only. Even a pending cycle or an unrelated
            # config error must not hide an unsafe change on a pinned port.
            if self.with_power and self.pinned and super().apply(system_cfg) is not True:
                return False
            if self.with_power and self._pending():
                raise Refused("unfinished PoE cycle")
            want = iosxe_profiles.snapshot(system_cfg, self.policy, self.allowed if self.with_power else ())
            before = previous or want
            changed = [n for n, p in want.profiles.items() if before.profiles[n] != p]
            if len(changed) > 1 or want.other != before.other or (changed and want.power != before.power):
                raise Refused("expected just one approved change and no unrelated profile changes")
            if changed:
                n = changed[0]
                old, new = before.profiles[n], want.profiles[n]
                want.verify_transition(n, before, self.policy.admin)
            if self.port_cli:
                for idx, expected in before.profiles.items():
                    if self.port_cli.inspect(self._interface(idx)) != expected:
                        log.warning("IOS XE port %d: align controller and live profile before applying", idx)
                        return lifecycle.HELD if not previous else False
                self._verify_map(before.profiles)
            else:
                # Preview is local to the config. It never opens a port SSH session.
                for idx, profile in want.profiles.items():
                    log.info("IOS XE preview: port %d profile %s enabled=%s", idx,
                             self.policy.permit(idx, profile), profile.enabled)

            guard()
            if self.with_power and not self.pinned:
                # Only call into the power writer after checking the entire surrounding
                # profile. A fresh baseline cannot change a mode on either side.
                result = super().apply(system_cfg)
                if result is not True:
                    return result
            if self.port_cli and changed:
                name = self._interface(n)
                guard()
                self.port_cli.change(name, old, new, guard=guard)
                self._read_t = 0
                if self.port_cli.inspect(name) != new:
                    raise Refused("port readback on a fresh session failed")
                self._verify_map(want.profiles)
                log.info("IOS XE port %d: verified profile %s enabled=%s", n, self.policy.permit(n, new), new.enabled)
            guard()
            if self.port_cli and self.first.held:
                self.first.release()
            guard()
            self.previous = want
            return True
        except Exception as exc:
            log.warning("IOS XE port change held: %s",
                        str(exc) if isinstance(exc, iosxe_profiles.InvalidProfile) else reason(exc))
            return False
        finally:
            if self.with_power and self.previous is None:
                self._baseline = self._unmanaged = None


class IosXePortsWithPower(IosXePortsBackend, IosXePoeBackend):
    """One inform identity and one poller. Distinct credentials and disjoint port sets."""
    with_power = True

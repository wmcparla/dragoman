"""A base for backends (docs/backends.md, "The shared base"): everything between the agent and a switch that can be read into a portcfg.Config.

  read     once per tick (at most every READ_EVERY seconds) into the port table; failed reads repeat the last table
           for STALE_MAX seconds, then the agent stops informing
  apply    compare the controller's config with the switch's own, and push only when they differ
  hold     the first config after an adoption waits until it matches the switch (seed.py, docs/seed.md)
  drift    the switch's config is compared again every CHECK_EVERY seconds and repaired

A backend sets `label` and `docs`, and implements read_state(), read_config() and push(). Any of them may raise one of
ERRORS for a switch that did not answer.
"""

import abc
import json
import logging
import os
import time

from backend import Backend
import controller_api
import lifecycle
import live as page
import pin
import portcfg
import seed
import uplink as uplinks

log = logging.getLogger("dragoman.switch")

READ_EVERY = 0         # seconds; a backend whose switch answers slowly raises it
CHECK_EVERY = 60       # seconds between comparisons of the switch's config (drift, a held first push)
REPAIR_EVERY = 600     # seconds between drift repairs
STALE_MAX = 600        # seconds of failed reads before the agent stops informing
ERRORS = (OSError, ValueError, TimeoutError)
PENDING = "pending.json"   # what differs between the controller and the switch, for changes.py


class NotCompared(ValueError):
    """The switch was read, but does not say enough to compare its config: no fault, and nothing to put right."""


class PolledBackend(Backend, abc.ABC):
    label = docs = ""
    optional = frozenset()
    counts_changes = True
    read_every = READ_EVERY
    read_only = False          # the backend cannot change its switch: every config is only compared and logged
    can_seed = True            # writing the switch's settings into the controller is safe in this mode

    def __init__(self, state_dir, mac, host, ports, uplink, apply, repin, repin_var):
        self.host, self.ports, self.apply_enabled = host, ports, apply
        self.uplink = uplink or None
        self.vlans_off = portcfg.vlan_numbers(os.environ.get("DEVICE_VLANS_OFF", ""))
        self._guess = uplinks.Guess()
        self.gateways, self.kinds = (), {}      # what a backend knows for it: the router's MACs, {UniFi port: uplink.kind()}
        self.limits = {"max_vlan_count": 1000}
        self.pins = pin.Pins(state_dir, repin=repin, repin_var=repin_var)
        self.record = os.path.join(state_dir, f"{self.label}-applied.json")
        self._pending_path = os.path.join(state_dir, PENDING)
        self.first = seed.FirstPush(state_dir, os.path.exists(self.record))
        api = controller_api.Controller.from_env() if self.can_seed else None
        self.seeder = seed.Seeder(api, mac) if api and mac else None
        self._cfg, self._rows, self._sys, self._lldp, self._env = None, [], {}, [], {}
        self.table_stale, self._stale_since, self._read_t, self._check_t, self._repair_t = False, 0, 0, 0, 0
        self._said = None
        log.info("%s backend: %s, %d ports mapped, apply %s, first push %s", self.label, host, len(ports),
                 "ON" if apply else "off (read-only)" if self.read_only else "off (dry run)",
                 "never sent" if self.read_only else "HELD until it matches the switch" if self.first.held
                 else self.first.policy)

    # --- what a backend implements ---------------------------------------------------------------------------------
    @abc.abstractmethod
    def read_state(self):
        """(port table rows, system(), lldp(), environment()) read from the switch now."""

    @abc.abstractmethod
    def read_config(self):
        """The switch's own configuration as a portcfg.Config."""

    @abc.abstractmethod
    def push(self, want, live):
        """Make the switch run `want`; `live` is read_config()'s last answer. True once the switch was read back
        over a new connection and runs it; False when it refused or went back to its old config; None when the push
        broke off."""

    def refused(self, want, live):
        """Why push() would not send `want`, in words; empty when it would. A dry run logs it."""
        return []

    def differences(self, want, live):
        """Every way `live` differs from `want`, as portcfg.diff; a backend may add differences its switch cares about."""
        return portcfg.diff(want, live)

    def rehearse(self, want, live):
        """Log what push() would send. Called in a dry run for a config it would not refuse."""

    def unsettled(self):
        """Whether the switch may still undo an earlier change by itself. Until it has, or has not, its config says
        nothing: compared now, a change about to be undone would be reported as applied."""
        return False

    def fit(self, want, notes):
        """`want` with what this switch cannot do replaced by what it does instead, each with a note."""
        return want

    # --- read side ----------------------------------------------------------------------------------------------
    def tick(self):
        now = time.time()
        if now - self._read_t >= self.read_every:
            self._read_t = now
            self._read(now)
        elif self._rows:
            self.table_stale = True   # an old reading: our own rates repeat (the controller's read 0, rates.py)
        if self._cfg and not self._stale_since and now - self._check_t >= CHECK_EVERY:
            try:
                self._reconcile(drift=not self.first.held)
            except Exception as exc:   # the main loop does not catch exceptions from tick()
                log.info("%s: config check failed: %s", self.label, exc)

    def _read(self, now):
        try:
            self._rows, self._sys, self._lldp, self._env = self.read_state()
        except Exception as exc:   # an answer the parser does not know is a failed read, not the end of the agent
            self._stale_since = self._stale_since or now
            self.failing = str(exc) or type(exc).__name__
            if now - self._stale_since < STALE_MAX:
                self.table_stale = True
                log.info("%s: read of %s failed (%s); reporting the last port table", self.label, self.host, exc)
            elif self.table_stale:
                self.table_stale = False
                log.info("WARNING: reads of %s have failed for %d s (%s): not informing until one works, so the "
                         "controller shows the switch disconnected", self.host, int(now - self._stale_since), exc)
            return
        if self._stale_since:
            log.info("%s: reads of %s work again after %d s", self.label, self.host, int(now - self._stale_since))
        self._stale_since, self.table_stale, self.failing = 0, False, None
        up = next((r for r in self._rows if r["port_idx"] == self.uplink), None) if self.uplink else \
            self._guess.pick(self._rows, self.gateways, self.kinds)
        if up and not up["up"] and up.get("lag_member"):        # an aggregation is the uplink as long as one of its links is up
            up = next((r for r in self._rows if r["up"] and r.get("lag_idx") == up["lag_idx"]), up)
        if up:
            up["is_uplink"] = True

    def table(self):
        return self._rows

    def system(self):
        return self._sys

    def lldp(self):
        return self._lldp

    def environment(self):
        """Only what was read: no made-up sensor or fan."""
        return {"has_temperature": False, "has_fan": False, "overheating": False, "general_temperature": None,
                "fan_level": None, **self._env}

    def offline(self):
        # Before the first good read there is nothing true to report either.
        return bool(self._stale_since) and (not self._rows or time.time() - self._stale_since >= STALE_MAX)

    def problem(self):
        refused = self.pins.refused()
        if refused:
            return f"pin REFUSED: {', '.join(refused)} ({self.docs}, \"Identity pinning\")"
        if self.offline():
            return f"{self.host} unreachable for {int(time.time() - self._stale_since)} s: not informing"
        return None

    # --- write side ---------------------------------------------------------------------------------------------
    def forgotten(self):
        self._cfg, self._said = None, None
        self.first.forgotten()

    def adopt_guard(self, login, url=None):
        return self.first.refusal(login, url, f"{self.label.upper()}_APPLY") if self.apply_enabled else None

    def adopted(self):
        self._cfg, self._said = None, None
        self.first.adopted()
        if self.seeder:
            self.seeder.written.clear()

    def apply(self, system_cfg):
        self._cfg = system_cfg
        return self._reconcile()

    def _reconcile(self, drift=False):
        self._check_t = time.time()
        try:
            if self.apply_enabled and self.unsettled():
                if self._said != "unsettled":
                    log.info("translator: %s has an earlier change to undo first; later", self.host)
                self._said = "unsettled"
                return None
            live = self.read_config()   # first: a backend may learn its ports from the switch (SNMP_PORTS=auto)
        except ERRORS as exc:
            if str(exc) != self._said:   # once, not every minute
                if self.read_only and isinstance(exc, NotCompared):
                    log.info("%s: note about %s: %s. Its ports are shown all the same", self.label, self.host, exc)
                else:
                    log.info("%s: cannot read the config of %s (%s); nothing sent", self.label, self.host, exc)
            self._said = str(exc)
            return None
        page.config(os.path.dirname(self._pending_path), live, self.apply_enabled)
        want, notes = portcfg.parse(self._cfg, len(self.ports))
        want, silent = portcfg.left_alone(portcfg.limit(want, self.features, notes), live, self._cfg, spell_out=True)
        want, off_native, off_tagged = portcfg.leave_vlans(want, live, self.vlans_off, spell_out=True)
        off_native = [i for i in off_native if i not in silent]
        off_tagged = [i for i in off_tagged if i not in silent]
        want, _ = portcfg.left_alone(self.fit(want, notes), live, self._cfg)     # again: fit() has defaults of its own
        want, _, _ = portcfg.leave_vlans(want, live, self.vlans_off)
        if silent:
            notes.append(f"UniFi has no settings for ports {portcfg.ranges(silent)}, which its model does not have; they stay as "
                         "they are on the switch")
        if off_native:
            notes.append(f"ports {portcfg.ranges(off_native)}: native VLAN is in DEVICE_VLANS_OFF; they stay as they are on the switch")
        if off_tagged:
            notes.append(f"ports {portcfg.ranges(off_tagged)}: VLANs in DEVICE_VLANS_OFF stay on those ports")
        found = self.differences(want, live)
        shown = found
        if self.read_only:   # it claims neither VLANs nor spanning tree, so the controller may say nothing about them
            shown = portcfg.diff(portcfg.as_said(want, live, self._cfg, notes), live)
        words = [f"{'port ' + str(w) if isinstance(w, int) else w}: {t}" for w, t, _ in shown]
        news = (words, notes) != self._said
        self._said = (words, notes)
        if news:
            for n in notes:
                log.info("translator: %s", n)
        # A held config is let through further down when what differs is harmless.
        held = self.first.held and any(not harmless for *_, harmless in found)
        self._tell(held, words, [] if held or self.read_only or self.apply_enabled or not found else self.refused(want, live))
        if self.first.held:
            if self.read_only:
                # `found`, not `shown`: the switch's settings are still written into the controller
                self._hold([f for f in found if not f[2]], live, words if news else [], shown)
                return True   # nothing will ever be sent: holding would show the switch as Provisioning for good
            if any(not harmless for *_, harmless in found):
                held = self._hold(found, live, words if news else [], shown)
                if news and not self.apply_enabled:
                    self._dry_run(want, live)
                return held if self.apply_enabled else True     # a dry run changes nothing either way: no Provisioning for good
            log.info("first push: the controller's config matches %s; %s", self.host, seed.released(self.apply_enabled))
            self.first.release()
        if not found:
            if news:
                log.info("translator: nothing to change on %s", self.host)
            if self.apply_enabled:
                self._write_record()
            return True
        if news:
            for w in words:
                log.info("%s on %s: %s", "drift" if drift else "translator", self.host, w)
        if not self.apply_enabled:
            if news:
                self._dry_run(want, live)
            return True
        if drift and time.time() - self._repair_t < REPAIR_EVERY:
            return True
        self._repair_t = time.time()
        linked = {r["port_idx"] for r in self._rows if r.get("up")}   # before the push: it may turn a port off
        result = self.push(want, live)
        self._check_t = time.time()
        if result is True:
            self._write_record()
            self._tell(False, [], [])
            self._said = None
            for kind in portcfg.kinds(want, live, linked):
                self.proven[kind] = self.proven.get(kind, 0) + 1
            log.info("translator: applied to %s, read back over a new connection", self.host)
        return result

    def _tell(self, held, words, refused):
        """Note for changes.py what differs. It has the names of ports, so it is not part of a report (facts.py)."""
        try:
            with open(os.open(self._pending_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                json.dump({"time": int(time.time()), "held": held, "differs": words, "refused": list(refused)}, fh)
            os.replace(self._pending_path + ".tmp", self._pending_path)
        except OSError as exc:
            log.debug("%s: %s", self._pending_path, exc)

    def differs(self, want, seconds):
        """What still differs from `want` after so many seconds, in words; empty once the switch reads back as it."""
        end, left = time.monotonic() + seconds, "never read back"
        while time.monotonic() < end:
            try:
                left = "; ".join(f"{w}: {t}" for w, t, _ in self.differences(want, self.read_config()))
                if not left:
                    return ""
            except ERRORS as exc:
                left = str(exc)
            time.sleep(2)
        return left

    def _dry_run(self, want, live):
        log.info("translator: dry run, nothing sent to %s", self.host)
        no = [] if self.read_only else self.refused(want, live)
        if no:
            log.info("translator: dry run: this config would be REFUSED: %s", "; ".join(no))
        elif not self.read_only:
            self.rehearse(want, live)

    def _hold(self, found, live, words, shown):
        """The first config after an adoption would change the switch: nothing is sent, and the switch's own
        settings for the ports that differ are written into the controller, when there is access to it. `words` are
        the differences to log, from `shown`: of a read-only switch those the controller's config says something about."""
        if words:
            log.info("first push: %s the controller's config, which differs from %s:",
                     "NOT SENDING (read-only)" if self.read_only else "HOLDING", self.host)
            for w in words:
                log.info("first push: %s", w)
            hard = {(i, t) for i, t, harmless in shown if not harmless}
            beyond = hard & {(i, p.odd) for i, p in live.ports.items()}      # what UniFi has no setting for
            odd = sorted(i for i, _ in beyond)
            if hard - beyond and not self.seeder:
                log.info("first push: set these in the controller to match the switch%s%s",
                         ", or set CONTROLLER_URL to have the agent do it" if self.can_seed else "",
                         "" if self.read_only else ", or FIRST_PUSH=apply to let the controller's config through")
            if odd:
                log.info("first push: UniFi has no setting for what ports %s do (%s), and CONTROLLER_URL does not help there: "
                         "change it on the switch%s", odd, "; ".join(dict.fromkeys(live.ports[i].odd for i in odd)),
                         "" if self.read_only else ", or let the controller's config replace it with FIRST_PUSH=apply")
        if self.seeder:
            ports = {i: portcfg.seed_state(live.ports[i], self.offers, self.vlans_off) for i, _, harmless in found
                     if not harmless and i in live.ports}
            differs = any(w == "switch" and "priority" in t for w, t, _ in found)
            try:
                done, notes = self.seeder.seed(ports, {"stp_priority": live.priority} if differs else None)
            except (controller_api.APIError, LookupError) as exc:
                log.info("first push: seeding the controller failed (%s); tried again in %d s", exc, CHECK_EVERY)
                return lifecycle.HELD
            for n in notes if words else ():
                log.info("first push: %s", n)
            if done:
                log.info("first push: wrote the switch's settings into the controller: %s", "; ".join(done))
        return lifecycle.HELD

    def _write_record(self):
        """That a config was applied once: a state directory with this file is not held again (seed.FirstPush)."""
        if not os.path.exists(self.record):
            with open(os.open(self.record, os.O_WRONLY | os.O_CREAT, 0o600), "w") as fh:
                json.dump({"applied": int(time.time())}, fh)


def row(idx, name, up, speed, sfp, full_duplex=True, enable=True, macs=(), counters=None, **more):
    """One port table row. Counters the switch does not report are left out, not made up as 0."""
    fast = speed == 2500 and not sfp
    return {"port_idx": idx, "name": name, "enable": enable, "up": up, "speed": speed if up else 0,
            "media": "SFP+" if sfp else "2P5GE" if fast else "GE", "full_duplex": full_duplex, "autoneg": not sfp,
            "speed_caps": 1048928 if sfp else 1048687 if fast else 1048623, "port_caps": 0, "is_uplink": False,
            "flowctrl_rx": False, "flowctrl_tx": False, "jumbo": False, "mac_table": list(macs),
            "mac_table_count": len(macs), "stp_state_change_count": [{"change_count": 0, "mst": 0}],
            **({"sfp_found": up} if sfp else {}), **(counters or {}), **more}


def stp_fields(role, state, cost, edge, up):
    if not up or not role:
        return {"stp_role": "disabled", "stp_state": "disabled", "stp_pathcost": 0, "stp_edge_port": False}
    return {"stp_role": role, "stp_state": state, "stp_pathcost": cost, "stp_edge_port": edge}

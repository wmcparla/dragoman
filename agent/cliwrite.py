"""Writing over a switch's command line, for the backends whose switch runs a change at once and forgets it at a restart until it
is saved (docs/backends.md): EdgeSwitch, FastIron, SG350 and Dell.

A change is written down (the journal), typed in one login and read back over a new one. It is saved only when it is right;
otherwise it is taken back. A change that was cut off, by a lost connection or a restart of the agent, is finished or taken back
before anything else is compared, and a config that failed is not sent again.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time

import asyncssh

import clishell
import polled
import portcfg
from clishell import CliBackend, CliError

log = logging.getLogger("dragoman.cliwrite")

SAVE_TIME = 180             # seconds: the switch may not answer while it saves
READ_BACK = (0, 5, 15)      # seconds before each try to read a change back
OVER = dict.fromkeys(("before", "goal", "made", "vlans", "remade", "config"))       # what the journal forgets of a change that is over


# A planner's State is a NamedTuple with settled(), the part of it that has to read back, and vlans(), all it uses.

def dump(states):
    return {p: [sorted(v) if isinstance(v, frozenset) else v for v in s] for p, s in states.items()}


def load(data, state):
    return {p: state(*(frozenset(v) if isinstance(v, list) else v for v in s)) for p, s in data.items()}


def same(a, b):
    return {p: s.settled() for p, s in a.items()} == {p: s.settled() for p, s in b.items()}


def digest(want):
    """A short name for a config, to know it again after a restart."""
    ports = [[i, *(v if v == portcfg.ALL else sorted(v) if isinstance(v, frozenset) else v for v in (p if p.secure else p[:-1]))]
             for i, p in sorted(want.ports.items())]
    whole = [sorted(want.vlans), want.priority, sorted(want.snoop or ())]
    if not want.stp:            # only then: a config that failed under an earlier version keeps its name
        whole.append("no spanning tree")
    if want.extra:
        whole.append(sorted(want.extra))
    return hashlib.sha256(json.dumps([ports, whole]).encode()).hexdigest()[:16]


class CliWriteBackend(CliBackend):
    """What a backend adds: `prefix` of its settings (<prefix>_APPLY, _READ_ONLY, _PROTECT, _SAVE, _UPLINK), `writer` (the Cli that
    may send the changing commands), `plan` (a module with State, goal(), steps(), dump(), load(), same() and digest()),
    `save_command`, cannot(), and a read_config() that fills self._now ({port: State}) and self._up (UniFi ports with a link)."""
    prefix = save_command = ""
    writer = plan = None
    read_only = False
    features = frozenset({"device-ssh", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac, host, ports, uplink, repin, repin_var, login, *, read_only, apply, protect, save):
        self.read_only = read_only == "1"
        super().__init__(state_dir, mac, host, ports, uplink, repin, repin_var, login, apply == "1" and not self.read_only)
        self.protect = portcfg.port_numbers(protect)
        self.save = save == "1"
        self._now, self._up = {}, set()     # as read_config() found them
        self._cut_names = set()             # (port, name) the switch did not store as sent
        # A change under way, the config that failed last and an outstanding save, kept across restarts of the agent
        self._journal = os.path.join(state_dir, f"{self.label}-change.json")
        try:
            with open(self._journal) as fh:
                self._note = dict(json.load(fh))
        except FileNotFoundError:
            self._note = {}
        if self.read_only:
            self.features = frozenset({"device-ssh"})

    def hold_if_new(self, before):
        """Hold the next config, as after an adoption, when this version offers the controller more than the last one that ran:
        the controller then sends its own defaults for that, and they must not replace what the switch has. `before` is what a
        version offered that did not write it down."""
        offers = set(self.offers)
        new = offers - set(self._note.get("offers", before))
        if new and not self.first.held:
            log.info("%s: new for the controller: %s. Its config is held until it matches %s", self.label, ", ".join(sorted(new)), self.host)
            self.first.forgotten()
        if set(self._note.get("offers", ())) != offers:
            self._write_note(offers=sorted(offers))

    # --- what a backend implements ---------------------------------------------------------------------------------
    def cannot(self, want, live):
        """Why the switch must not be sent `want`, in words; empty when it can."""
        raise NotImplementedError

    def not_saved(self, said):
        """Whether the answer to `save_command` says that it did not work."""
        return bool(re.search(r"fail|error|unable|not saved", said, re.I))

    def _check_map(self):
        """Raise for a setting that names a port the switch does not have."""
        for name, ports in ((f"{self.prefix}_UPLINK", {self.uplink or 0}), (f"{self.prefix}_PROTECT", self.protect)):
            if max(ports, default=0) > len(self.ports):
                raise ValueError(f"{name}={max(ports)}: only {len(self.ports)} ports are mapped")

    # --- write --------------------------------------------------------------------------------------------------
    def _write_note(self, **change):
        """Remember what must survive a restart of the agent; None forgets a key."""
        self._note = {k: v for k, v in {**self._note, **change}.items() if v is not None}
        with open(os.open(self._journal + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(self._note, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(self._journal + ".tmp", self._journal)

    def _reconcile(self, drift=False):
        result = super()._reconcile(drift)
        return self._save() if result is True and self.apply_enabled and self._note.get("unsaved") else result

    def refused(self, want, live):
        out = self.cannot(want, live)
        out += portcfg.protected(want, live, self.protect, f"{self.prefix}_PROTECT")
        lag = [i for i, p in portcfg.parse(self._cfg or "", len(self.ports))[0].ports.items() if p.lag]
        if lag and "lacp" not in self.features:
            out.append(f"ports {lag} would be in a link aggregation, which the agent does not set")
        if self._failed_before(want, live):
            out.append("this config failed on the switch before. Change it in UniFi to try again")
        return out

    def _failed_before(self, want, live):
        return self.plan.digest(want) == self._note.get("failed")

    def _left_out(self, refused):
        """A word of the commands that must not follow this refused one on the same interface while a change is taken back, or None."""
        return None

    def _disturbed(self, before, goal):
        """Ports whose State is the same in both, but that the change took something from on the way."""
        return set()

    def _plan(self, want, live):
        """(the ports' states to reach, the VLANs to make)."""
        return self.plan.goal(self.ports, want, live, self._now), want.vlans - live.vlans

    def _back(self, before, now):
        """The State to put back. A name stays where no command clears one."""
        return before._replace(name=before.name or now.name)

    def _steps(self, now, to, make=(), drop=()):
        return self.plan.steps(now, to, make, drop)

    def rehearse(self, want, live):
        to, make = self._plan(want, live)
        for command in self._steps(self._now, to, make):
            log.info("translator: dry run: would send %s", command)

    async def _type(self, commands, timeout, lenient=False):
        said, skip = "", None
        async with self._login(self.writer) as cli:
            cli.timeout = timeout
            for c in commands:
                skip = None if c == "exit" else skip
                if skip and skip in c:
                    log.info("  not sent: %s", c)
                    continue
                log.info("  %s", c)
                try:
                    said = (await cli.run(c)).strip()
                except CliError as exc:
                    # What follows a refused `interface` would be typed in the wrong mode, where it may mean the whole switch.
                    if not lenient or c.startswith(("configure", "interface", "vlan ", "mac access-list", "ip access-list", "class", "policy-map", "radius server",
                                                          "no mac access-list", "no ip access-list", "ip dhcp pool",
                                                          "dot1x ", "no dot1x ", "authentication enable", "no authentication enable")):
                        raise
                    log.info("  %s", exc)
                    skip = self._left_out(c) or skip
                    continue
                if said:             # most commands say nothing; what it does say is not known to be an error
                    log.info("  the switch: %s", " / ".join(said.split("\n"))[:300])
        return said

    def _send(self, commands, timeout=clishell.TIMEOUT, lenient=False):
        """Type `commands` in one login; the answer to the last. Raises one of polled.ERRORS. `lenient` goes on after a refused one:
        for taking a change back, where one setting that stays must not keep the others from going."""
        try:
            return asyncio.run(self._type(commands, timeout, lenient))
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None

    def push(self, want, live):
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        before = self._now
        if self.read_config() != live or self._now != before:        # somebody is changing it by hand
            log.info("translator: %s changed since it was compared; nothing sent before it is compared again", self.host)
            self._said, self._repair_t = None, 0
            return None
        to, make = self._plan(want, live)
        commands = self._steps(before, to, make)
        log.info("translator: %d commands for %s", len(commands), self.host)
        self._write_note(before=self.plan.dump(before), goal=self.plan.dump(to), made=sorted(make), vlans=sorted(live.vlans or ()),
                         config=self.plan.digest(want))
        why = ""
        try:
            self._send(commands)
        except polled.ERRORS as exc:
            why = str(exc)
            log.info("translator: %s: %s", self.host, why)
        try:
            left = portcfg.diff(want, self._read_back())
        except polled.ERRORS as exc:
            log.info("WARNING: %s cannot be read after the change (%s). Nothing was saved: turning the switch off and on brings its "
                     "saved settings back", self.host, exc)
            return None
        names_ = [(i, want.ports[i].name) for i, words, _ in left if words.startswith("name ")]
        if left and len(names_) == len(left) and not why:
            self._cut_names.update(names_)
            log.info("translator: %s stored the names of ports %s differently; left so", self.host, [i for i, _ in names_])
            left = []
        if not left and not (why and not self.plan.same(self._now, to)):     # `left` does not show all that a cut-off change leaves
            self._confirmed(before)
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); taking the change back", self.host,
                 why or "; ".join(f"{w}: {t}" for w, t, _ in left))
        try:
            return False if self._undo() else None
        except polled.ERRORS as exc:
            log.info("WARNING: the old settings of %s are not confirmed (%s). Nothing was saved: turning the switch off and on "
                     "brings its saved settings back", self.host, exc)
            return None

    def _read_back(self):
        """read_config() over a new login, tried again while the network settles."""
        for n, wait in enumerate(READ_BACK, start=1):
            time.sleep(wait)
            try:
                return self.read_config()
            except polled.ERRORS:
                if n == len(READ_BACK):
                    raise

    def _readable(self, states):
        """`states` of the journal without what the switch no longer says since: waited for, that would never come."""
        return states

    def _unseen(self, now, goal, to):
        """`now` of the ports a change touched, with what it may have set there although the switch does not show it: that has to go too,
        unless it is in `to`, the State to put back. Then it counts as shown, or it would not be sent."""
        return now

    def _gone(self, live, was, sent, to, made):
        """The VLANs that the old settings of what the change touched need and the switch no longer has: they were not saved, and it was
        turned off and on. Without them it refuses those settings."""
        need = {v for p in to if p in was and was[p] != sent.get(p) for v in to[p].vlans()} - {None}
        need |= {int(p[5:]) for p in was if p.startswith("vlan ") and was[p] != sent.get(p)}
        # Only those it had: a trunk may name VLANs that never were. A journal of an earlier version does not say which.
        return (need & set(self._note.get("vlans", ()))) - live.vlans - made if live.vlans else set()

    def _undo(self):
        """Take the change in the journal back: the ports it touched, and the VLANs it made that no other port uses. True once
        the switch runs its old settings; None, and tried again later, when it does not."""
        live, now, made = self.read_config(), self._now, set(self._note["made"])
        was, sent = self.plan.load(self._note["before"]), self.plan.load(self._note["goal"])
        before, goal = self._readable(was), self._readable(sent)
        touched = {p for p in before if before[p] != goal[p]} | self._disturbed(before, goal)
        to = {p: self._back(before[p], s) if p in touched else s for p, s in now.items()}
        gone = self._gone(live, was, sent, to, made)
        if gone:
            log.info("translator: %s lost VLANs %s, most likely in a restart before they were saved; made again for its old settings",
                     self.host, sorted(gone))
            self._write_note(remade=sorted(gone | set(self._note.get("remade", ()))))
        # Their own settings went with them. They are put back too, also when this is cut off after the VLAN itself.
        own = {p: was[p] for p in (f"vlan {v}" for v in self._note.get("remade", ())) if p in was}
        to.update(own)
        touched |= own.keys()
        used = {v for s in to.values() for v in s.vlans()}
        drop = (made & (live.vlans or frozenset())) - used
        commands = self._steps({**now, **self._unseen({p: now[p] for p in touched if p in now}, goal, to)}, to, gone, drop)
        if commands:
            self._send(commands, lenient=True)
            live = self._read_back()
            before = self._readable(was)
            touched &= before.keys()
        if before != was or any(goal[p] != sent[p] for p in goal):      # what was sent and is not said cannot be taken back
            log.info("WARNING: %s no longer says all of its settings, so some may not be as they were before the change", self.host)
        if gone - (live.vlans or set()) or not self.plan.same({p: self._now[p] for p in touched & self._now.keys()},
                                                              {p: before[p] for p in touched}):
            log.info("WARNING: %s does not run all of its old settings yet; tried again later", self.host)
            return None
        # What else was not saved went in the same restart. Sending that is for the comparison with UniFi, which comes next.
        other = {p for p in before.keys() - touched if p not in self._now or self._now[p].settled() != before[p].settled()}
        other |= {f"vlan {v}" for v in set(self._note.get("vlans", ())) - live.vlans} if live.vlans else set()
        self._failed()
        if other:
            log.info("translator: the change is undone on %s, but %s changed meanwhile: a restart before they were saved, or by hand",
                     self.host, ", ".join(sorted(other)))
        else:
            log.info("translator: %s runs its settings from before the change again", self.host)
        return True

    def _confirmed(self, before, **extra):
        """Record what the backend changed together with the confirmation, even on recovery after a restart."""
        self._write_note(**OVER, failed=None, unsaved=True, **extra)

    def _failed(self):
        """The change in the journal is off the switch: over, and its config is not sent again."""
        self._write_note(**OVER, failed=self._note.get("config"))

    def unsettled(self):
        """Finish a change that was cut off, by a lost connection or a restart of the agent, before anything is compared."""
        if "goal" not in self._note:
            return False
        self.read_config()
        if self.plan.same(self._now, self._readable(self.plan.load(self._note["goal"]))):
            log.info("translator: %s runs the change that was cut off", self.host)
            self._confirmed(self.plan.load(self._note["before"]))
            return False
        if self.plan.same(self._now, self._readable(self.plan.load(self._note["before"]))) and not self._note["made"]:
            # Most likely it was turned off and on after a lockout. Sent again, the config would lock the agent out again.
            log.info("translator: %s is back with its old settings", self.host)
            self._failed()
            return False
        return self._undo() is None

    def _save(self):
        """To flash. None when the switch did not answer: tried again, and until then a restart brings the old settings back."""
        if not self.save:
            log.info("translator: not saved on %s (%s_SAVE=0): a restart of the switch undoes the change", self.host,
                     self.prefix)
        else:
            try:
                said = self._send([self.save_command], SAVE_TIME)
                if self.not_saved(said):
                    raise CliError((said.splitlines() or ["no answer"])[0][:100])
                log.info("translator: saved on %s", self.host)
            except CliError as exc:
                log.info("WARNING: %s runs the new settings but did not save them (%s): save them by hand", self.host, exc)
            except polled.ERRORS as exc:
                log.info("translator: saving on %s failed (%s); tried again", self.host, exc)
                return None
        self._write_note(unsaved=None)
        return True

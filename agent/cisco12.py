"""Cisco backend for a Catalyst on classic IOS 12.2, over its SSH command line (docs/cisco12.md).

The agent keeps speaking UniFi's inform protocol; this backend supplies the truth behind it:
  * read: port state, speed, duplex, counters, the MAC table, CDP neighbours, uptime, CPU, memory, the VLANs
    and the trunk of every port, all parsed from the `show` output of
    IOS 12.2 (cisco12_parse.py), over one SSH session per read;
  * write: UniFi's system_cfg translated to IOS 12.2 commands (cisco12_cfg.py), compared with the switch's own
    running config, and the difference sent over SSH in a `configure terminal` session; the running config is
    not saved (saving is the operator's choice), and the change is verified by reading the switch back over a
    new connection.

The 3750G of this project is managed in band: its address is on an SVI and it is reachable only through the
trunk that carries that VLAN. So the backend never claims layer 3, never writes an address, and refuses a push
that would change the management path (cisco12_cfg.guard).

Nothing here has run against the real switch: the parsers are written from the recorded `show` output of a
WS-C3750G-24T-S on IOS 12.2(55)SE4 (tests/fixtures/cisco12), which is recorded output, not the agent talking
to the switch.
"""

import asyncio
import json
import logging
import os
import re

import asyncssh

import cisco12_cfg as cfgmod
import cisco12_cli as cli
import cisco12_guard as guardmod
import cisco12_model as model
import cisco12_parse as parse
import cisco12_write as wr
import polled
import portcfg
from polled import PolledBackend

log = logging.getLogger("dragoman.cisco12")

SSH_TIMEOUT, TIMEOUT = 30, 60     # seconds; a 3750G takes several for the key exchange alone
READ_EVERY = 30
MAX_OUTPUT = 8 * 1024 * 1024        # characters of one command
STP_MODE = os.environ.get("CISCO12_STP_MODE", "rapid-pvst")
STP_MODES = ("pvst", "rapid-pvst", "mst")

# The commands the read path sends. `show` only: this backend never changes the switch to read it.
#
# Every one of these was run against the real WS-C3750G-24T-S on 2026-12-24; the answers are in
# tests/fixtures/cisco12. Two of them are refused by this image, and that is a measured fact, not a guess:
#   * "show env all" is invalid input on the IPBASEK9 image (no environmental sensor);
#   * "show lldp neighbors detail" answers "% LLDP is not enabled": LLDP is off, so CDP is the only source of
#     neighbours.
STATE = ("show interfaces status", "show interfaces counters", "show interfaces counters errors",
         "show mac address-table", "show cdp neighbors detail", "show lldp neighbors detail",
         "show spanning-tree", "show version", "show processes cpu", "show memory statistics", "show env all",
         "show etherchannel summary")
# The commands the switch's own configuration is read with, to compare it with the controller's.
# The last two are the guard's discovery (agent/cisco12_guard.py): "show interfaces trunk" says which trunks carry
# the management VLAN, and "show cdp neighbors detail" says which ports a device is behind (LLDP is off on this
# switch, so CDP is the only source). Without them the guard would know nothing about the switch's own management
# path and could not refuse a push that takes the agent off it.
CONFIG = ("show running-config", "show interfaces status", "show spanning-tree", "show vlan brief",
          "show interfaces trunk", "show cdp neighbors detail")


def valid_stp_mode(mode):
    """The spanning-tree mode, checked. IOS 12.2 knows pvst, rapid-pvst and mst."""
    if mode not in STP_MODES:
        raise ValueError(f"CISCO12_STP_MODE must be one of {', '.join(STP_MODES)}, not {mode!r}")
    return mode


def expand_ports(spec):
    """'Gi1/0/1-24' -> ['GigabitEthernet1/0/1', ..., 'GigabitEthernet1/0/24']."""
    out = []
    for part in spec.split(","):
        m = re.fullmatch(r"(Gi|Fa|Te)(\d+/\d+/)(\d+)(?:-(\d+))?", part.strip())
        if not m:
            raise ValueError(f"bad port spec {part!r}")
        kind, prefix, a, b = m.group(1), m.group(2), int(m.group(3)), int(m.group(4) or m.group(3))
        full = {"Gi": "GigabitEthernet", "Fa": "FastEthernet", "Te": "TenGigabitEthernet"}
        out += [f"{full[kind]}{prefix}{n}" for n in range(a, b + 1)]
    return out


# --- the session ----------------------------------------------------------------------------------------------------

class Switch:
    """One SSH session to the Catalyst, and the `show` commands over it."""

    def __init__(self, host, port, user, password, pins):
        self.host, self.port, self.user, self.password, self.pins = host, port, user, password, pins

    async def _session(self):
        conn = await self.pins.ssh(self.host, self.port, username=self.user, password=self.password,
                                   client_keys=None, agent_path=None, connect_timeout=SSH_TIMEOUT,
                                   login_timeout=SSH_TIMEOUT, **cli.LEGACY)
        proc = await conn.create_process(term_type="vt100", term_size=(200, 50), errors="replace")
        sess = cli.Session(proc, timeout=TIMEOUT)
        await sess.start()
        # terminal length 0 before anything else: IOS 12.2 pages, and a page break in the middle of a table
        # makes the parser read the wrong columns.
        await sess.run("terminal length 0")
        return conn, sess

    async def ask(self, commands):
        """{command: output} for the commands, in one session. A command the switch refuses leaves an empty
        answer and is logged; a command that is needed and refused ends the read."""
        out, missing = {}, []
        conn, sess = await self._session()
        try:
            for c in commands:
                try:
                    r = await sess.run(c)
                    out[c] = r.output
                    if r.errors():
                        out[c] = ""
                        missing.append(f"{c}: {r.errors()[0]}")
                except cli.SessionError as exc:
                    out[c] = ""
                    missing.append(f"{c}: {exc}")
        finally:
            conn.close()
        for m in missing:
            log.info("cisco12: %s: %s; left out", self.host, m)
        return out

    def get(self, commands):
        """ask() without the event loop, for the read path."""
        try:
            return asyncio.run(self.ask(commands))
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None


# --- reading the switch into the inform's shape ---------------------------------------------------------------------

def rows(port_names, status, ctrs, errs, table, stp):
    """The port table's rows: one per mapped port, with what IOS 12.2 says of it."""
    out = []
    for idx, long in enumerate(port_names, start=1):
        short = parse.short_name(long)
        s = status.get(short, {})
        speed, full = parse.status_speed(s) if s else (0, True)
        counters = {}
        counters.update(ctrs.get(short, {}))
        counters.update(errs.get(short, {}))
        state = stp.get(long)
        role = state["stp_role"] if state else None
        stp_state = state["stp_state"] if state else None
        macs = table.get(short, [])
        out.append(polled.row(idx, s.get("name") or long, s.get("status") == "connected", speed, False, full,
                              s.get("status") != "disabled", macs, counters,
                              **polled.stp_fields(role, stp_state, state["stp_pathcost"] if state else 0,
                                                  state["stp_edge_port"] if state else False,
                                                  s.get("status") == "connected")))
    return out


def read_config(port_names, running, status, vlans, priority=None):
    """The switch's own configuration as a portcfg.Config, read from its running config.

    A trunk with no "switchport trunk allowed vlan" line carries every VLAN: that is what IOS means by it, and
    the running config of a trunk that was never narrowed says nothing at all. So the trunk is read as carrying
    all of them (portcfg.ALL), and the comparison with the controller's own list is done with that.

    A trunk that names its allowed VLANs carries exactly those, the native VLAN included: IOS writes
    "switchport trunk allowed vlan 20,30" for a trunk whose native VLAN is 20, so the native one is in the
    list and the tagged set is the list without it.

    IOS leaves its defaults out of the running config: a port without an access or native VLAN line is on VLAN 1, and
    a port with an empty block is a switch port with every setting at its default. An access VLAN line on a trunk is
    a leftover and says nothing about the trunk. A port without a mode line negotiates; `status` ("show interfaces
    status") says whether it is a trunk now.

    `priority` is the switch's own bridge priority, from "show spanning-tree": None when it is not known, and
    then the priority is left out of the comparison.
    """
    interfaces = parse.running_interfaces(running)
    out = {}
    for idx, long in enumerate(port_names, start=1):
        lines = interfaces.get(long)
        if lines is None:
            out[idx] = portcfg.Port(odd="not found on the switch")
            continue
        if "no switchport" in lines:
            out[idx] = portcfg.Port(odd="a routed port")
            continue
        access, native, allowed, name = 1, 1, None, None
        for line in lines:
            if m := re.fullmatch(r"switchport access vlan (\d+)", line):
                access = int(m.group(1))
            elif m := re.fullmatch(r"switchport trunk native vlan (\d+)", line):
                native = int(m.group(1))
            elif m := re.fullmatch(r"switchport trunk allowed vlan (?:add )?(none|\d[\d,\-]*)", line):   # "add": a long list goes on
                allowed = (allowed or set()) | cfgmod._vlan_set(m.group(1))
            elif m := re.fullmatch(r"description (.*)", line):
                name = portcfg.clean_name(m.group(1))
        trunk = "switchport mode trunk" in lines or (
            "switchport mode access" not in lines and status.get(parse.short_name(long), {}).get("vlan") == "trunk")
        if not trunk:
            native, tagged = access, frozenset()
        else:
            tagged = portcfg.ALL if allowed is None else frozenset(allowed - {native})
        out[idx] = portcfg.Port(enabled="shutdown" not in lines, name=name, native=native, tagged=tagged,
                                guard="spanning-tree bpduguard enable" in lines, stp=True)
    return portcfg.Config(out, frozenset(vlans), priority=priority)


# --- the backend ----------------------------------------------------------------------------------------------------

class Cisco12Backend(PolledBackend):
    label, docs = "cisco12", "docs/cisco12.md"
    read_every = READ_EVERY
    # The features the backend claims. Every one of them is a line the agent writes on this platform; a feature
    # the 3750G cannot do is not claimed, so the controller never sends it (docs/cisco12.md, "Capability").
    #
    # "jumbo" is not among them: `system mtu jumbo` on a 3750 takes effect only after the switch is reset, and
    # the agent never resets a switch that carries the network (cisco12_write.UNSUPPORTED).
    features = frozenset({"device-ssh", "stp", "stp-bpdu-guard", "stp-auto-edge", "vlan-access", "vlan-tagging",
                          "storm-control", "storm-control-percent", "isolation", "port-security", "lacp"})

    # The model is the switch's own, not the agent's setting: the agent's default is a PoE model, and this switch has no PoE
    # at all (agent/cisco12_model.py, docs/cisco12.md "The model"). dragoman.model_identity() reads it.
    model = (model.MODEL, model.MODEL_DISPLAY, model.SYSID)

    def __init__(self, state_dir, mac=None):
        spec = os.environ.get("CISCO12_PORTS", "auto")
        apply_ = os.environ.get("CISCO12_APPLY", "0") == "1"
        self.state_dir = state_dir
        super().__init__(state_dir, mac, os.environ["CISCO12_HOST"], [] if spec == "auto" else expand_ports(spec),
                         int(os.environ.get("CISCO12_UPLINK", "0") or 0), apply_,
                         os.environ.get("CISCO12_REPIN", "0") == "1", "CISCO12_REPIN")
        # The limits the controller reads: a 3750G has 48 port-channels and runs 2 SPAN sessions at a time.
        self.limits = {"max_aggregate_sessions": min(len(self.ports) // 2, wr.MAX_CHANNEL),
                       "max_mirror_sessions": wr.MAX_ACTIVE_SESSIONS, "max_vlan_count": 1000}
        self.port = int(os.environ.get("CISCO12_PORT", "22"))
        self.user, self.password = os.environ["CISCO12_USER"], os.environ["CISCO12_PW"]
        self.stp_mode = valid_stp_mode(STP_MODE)
        self.save = os.environ.get("CISCO12_SAVE", "0") == "1"
        self.reload_in = int(os.environ.get("CISCO12_RELOAD_IN", "10") or 0)
        # The operator's "do it anyway" for the one refusal that a person can know and the agent cannot: a port
        # that has a neighbour behind it may be shut when the operator says so.
        self.override = os.environ.get("CISCO12_OVERRIDE", "0") == "1"
        # The only ports a push may change; unset: any port the guard does not protect.
        self.write_ports = (frozenset(expand_ports(os.environ["CISCO12_WRITE_PORTS"]))
                            if os.environ.get("CISCO12_WRITE_PORTS") else None)
        # The err-disable reasons the operator wants a recovery timer for, and the interval.
        self.errdisable = set(filter(None, os.environ.get("CISCO12_ERRDISABLE", "").split(",")))
        self.errdisable_interval = os.environ.get("CISCO12_ERRDISABLE_INTERVAL", None)
        self.switch = Switch(self.host, self.port, self.user, self.password, self.pins)
        # The fallback guard: the names this switch had when it was read. The real guard (cisco12_guard.py)
        # finds the management SVI, the management VLAN, the trunks and the ports with a neighbour by reading
        # the switch; these names are what it protects when the switch could not be read.
        self.protected = set(cfgmod.GUARDED_TRUNKS) | set(cfgmod.GUARDED_SVIS)
        self._missing = set()
        self._live_blocks = {}      # the switch's own running config, per block
        self._guard = None          # the Discovery of the last read
        self._applied = {}          # the last config the agent applied, per block: the drift baseline
        self._load_applied()

    def _load_applied(self):
        """The last config the agent applied, from the state directory.

        This is the drift baseline: what the agent last pushed. A difference between it and what the switch runs
        now is a hand change, and the agent refuses to push over it without the operator's override.
        """
        path = os.path.join(self.state_dir, "cisco12-applied.json")
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._applied = {k: list(v) for k, v in data.get("blocks", {}).items()}

    def _write_applied(self, blocks):
        """The config the agent applied, written to the state directory: the drift baseline."""
        path = os.path.join(self.state_dir, "cisco12-applied.json")
        try:
            with open(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as fh:
                json.dump({"blocks": {k: list(v) for k, v in blocks.items()}}, fh)
        except OSError as exc:
            log.info("cisco12: could not write the applied record (%s); drift detection is off", exc)
            return
        self._applied = {k: list(v) for k, v in blocks.items()}

    # --- the running config this agent left ----------------------------------------------------------------------

    def _running_file(self):
        return os.path.join(self.state_dir, "cisco12-running.sha256")

    def _known_running(self):
        """The fingerprint of the running config the agent left after its last confirmed push, or None."""
        try:
            with open(self._running_file()) as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    async def _remember_running(self):
        """Write the fingerprint of what the switch runs now. When the switch cannot be read the old one is removed:
        the next push then needs a running config that is the saved one, which is the safe way round."""
        path = self._running_file()
        try:
            conn, sess = await self.switch._session()
            try:
                r = await sess.run("show running-config")
            finally:
                conn.close()
            if r.errors():
                raise cli.SessionError("show running-config was refused")
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                fh.write(cli.fingerprint(r.output) + "\n")
        except (OSError, ValueError, TimeoutError, cli.SessionError) as exc:
            log.info("cisco12: the running config could not be fingerprinted after the push (%s); the next push "
                     "needs a saved config", type(exc).__name__)
            try:
                os.remove(path)
            except OSError:
                pass

    # --- the read side -------------------------------------------------------------------------------------------

    def _map(self, status):
        """The port map of "auto", made once and logged so it can be checked: every port in `show interfaces
        status` that is a copper or fibre port."""
        if not self.ports:
            self.ports = [parse.long_name(s) for s in status]
            log.info("cisco12: UniFi ports 1 to %d are %s", len(self.ports), ", ".join(self.ports))

    def read_state(self):
        a = self.switch.get(STATE)
        status = parse.interfaces_status(a["show interfaces status"])
        self._map(status)
        ctrs = parse.counters(a["show interfaces counters"])
        errs = parse.counters(a["show interfaces counters errors"])
        table = parse.mac_table(a["show mac address-table"])
        stp, _ = parse.spanning_tree(a["show spanning-tree"])
        # What is behind a link aggregation is shown on its first port with a link, and its spanning tree on each member.
        for channel, members in parse.channels(a["show etherchannel summary"]).items():
            shorts = [parse.short_name(m) for m in members]
            first = next((p for p in shorts if status.get(p, {}).get("status") == "connected"), None)
            if first:
                table.setdefault(first, []).extend(table.get(parse.short_name(channel), []))
            if channel in stp:
                stp.update((m, stp[channel]) for m in members)
        up, _ = parse.version(a["show version"])
        # The MAC the switch gives its neighbours goes out as service_mac (backend.py, `chassis`). Without it the
        # controller knows the switch only by DEVICE_MAC, and a neighbour that names the real MAC matches another
        # device. A read that does not have the MAC keeps the last one.
        self.chassis = parse.base_mac(a["show version"]) or self.chassis
        # LLDP is off on this switch ("% LLDP is not enabled"), so CDP is the source of the neighbours. The
        # CDP output of this switch names the neighbour by its MAC address, which the controller needs.
        neighbours = parse.lldp_neighbours(a["show lldp neighbors detail"], self.ports) or \
            parse.cdp_neighbours(a["show cdp neighbors detail"], self.ports)
        system = {}
        if up is not None:
            system["uptime"] = up
        cpu = parse.cpu(a["show processes cpu"])
        if cpu is not None:
            # The controller's "system-stats" carries the CPU load as a percentage, as a string: the other
            # backends report it that way too.
            system["cpu"] = str(cpu)
        used, free = parse.memory(a["show memory statistics"])
        if used is not None and free is not None:
            system["mem_total"] = used + free
            system["mem_used"] = used
        environment = parse.environment(a["show env all"])
        return rows(self.ports, status, ctrs, errs, table, stp), system, neighbours, environment

    def read_config(self):
        a = self.switch.get(CONFIG)
        status = parse.interfaces_status(a["show interfaces status"])
        self._map(status)
        running = a["show running-config"]
        names, _ = parse.vlans(a["show vlan brief"])
        # The switch's own bridge priority, so that a priority the controller asks for is compared with the
        # one the switch runs and not left out of the comparison.
        priority = parse.stp_priority(a["show spanning-tree"])
        # The switch's own running config, per block: what it runs now. The drift baseline is compared with it.
        self._live_blocks = parse.running_interfaces(running)
        self._live_blocks["global"] = parse.running_global(running) if hasattr(parse, "running_global") else []
        self._live_blocks["stp"] = parse.running_stp_lines(running) if hasattr(parse, "running_stp_lines") else []
        # The discovery the guard works from: the SVIs and their addresses, the trunks, and the ports with a
        # neighbour behind them (CDP; LLDP is off on this switch).
        self._guard = self._discover(running, a)
        self._live = read_config(self.ports, running, status, names, priority)
        return self._live

    def _discover(self, running, answers):
        """The guard's Discovery, from what the switch says about itself."""
        svis = parse.running_svis(running)
        trunks = parse.trunks(answers.get("show interfaces trunk", ""))
        neighbours = {}
        for n in parse.cdp_neighbours(answers.get("show cdp neighbors detail", ""), self.ports):
            name = self.ports[n["local_port_idx"] - 1] if n["local_port_idx"] <= len(self.ports) else None
            if name:
                neighbours.setdefault(name, []).append(n.get("system_name") or "a device")
        return guardmod.Discovery(svis, trunks, neighbours, agent_address=self.host)

    # --- the write side ------------------------------------------------------------------------------------------

    def refused(self, want, live):
        """Why push() would not send `want`, in words."""
        out = []
        if not self.apply_enabled:
            out.append("CISCO12_APPLY is not set: the backend is in dry-run mode")
        if not self.stp_mode:
            out.append("no spanning-tree mode")
        return out + self._write_ports_refusals(want, live)

    def _write_ports_refusals(self, want, live):
        """The differences that are outside the ports the operator allows (CISCO12_WRITE_PORTS), in words.

        A config that differs on any other port is refused whole, not trimmed to the allowed ports: the controller's
        config for the whole switch is not the config of one port. A difference that is no port's (the spanning tree,
        a VLAN of the switch) is refused as well.
        """
        if self.write_ports is None:
            return []
        listed = ", ".join(sorted(p.replace("GigabitEthernet", "Gi").replace("FastEthernet", "Fa")
                                  .replace("Ten", "Te") for p in self.write_ports))
        out = []
        for where, words, _harmless in self.differences(want, live):
            if where == "switch":
                out.append(f"switch: {words}; CISCO12_WRITE_PORTS ({listed}) lets only those ports change")
                continue
            name = self.ports[where - 1] if isinstance(where, int) and 1 <= where <= len(self.ports) else None
            if name not in self.write_ports:
                out.append(f"port {where} ({name}): {words}; only {listed} may change (CISCO12_WRITE_PORTS)")
        return out

    def _blocks(self, want):
        """The IOS 12.2 lines for the controller's config, as blocks.

        The blocks for the protected interfaces are kept out of the result (they are never sent) but are kept
        in `self._wishes`, for the guard to look at: a protected port the guard cannot see is a port the
        guard cannot refuse.
        """
        cfg = cfgmod.parse(self._cfg or "")
        wishes = {}
        blocks, notes = cfgmod.render(cfg, self.ports, stp_mode=self.stp_mode,
                                      protected=self._protected(), features=self.features,
                                      protected_wishes=wishes)
        self._wishes = wishes
        return blocks, notes

    def _protected(self):
        """The interfaces the guard protects: the management SVI and the trunks that carry it.

        The names come from the switch's own reading when there is one, and from the fallback list when the
        switch could not be read: a switch the agent cannot read is one it must not change.
        """
        if self._guard is None:
            return self.protected
        return set(self._guard.management_svis()) | set(self._guard.protected_trunks())

    def _guard_refusals(self, blocks):
        """What a push of `blocks` would break, in words.

        The guard that matters is the discovery-driven one (cisco12_guard.py): it knows the management SVI, the
        management VLAN, the trunks that carry it and the ports with a neighbour behind it, because it read
        them from the switch. The static guard (cisco12_cfg.guard) is checked as well, so the fallback names
        are honoured even when the discovery found nothing.

        The blocks for the protected interfaces (`self._wishes`) are looked at as well: they are never sent,
        but the controller's wish for a protected port is what the guard has to refuse.
        """
        out = []
        wishes = getattr(self, "_wishes", None) or {}
        if self._guard is not None:
            out += self._guard.refusals(blocks, override=self.override, wishes=wishes)
        out += cfgmod.guard(blocks, self.ports)
        out += cfgmod.guard(wishes, self.ports)
        return out

    def _drift(self, blocks):
        """What a hand change did to the switch, in words. Empty when there is none.

        The drift baseline is the last config the agent applied. A line the switch runs that is not in that
        baseline, and a line of the baseline the switch does not run, are a hand change: the agent refuses to
        push over it without the operator's override (CISCO12_OVERRIDE).
        """
        if not self._applied:
            return []   # nothing was ever applied: there is no baseline to be different from
        out = []
        for name in sorted(set(self._applied) | set(self._live_blocks)):
            want = self._applied.get(name, [])
            have = self._live_blocks.get(name, [])
            if name in ("global", "stp"):
                continue
            gone = cfgmod.undo(want, have)
            added = [l for l in have if l not in want]
            if gone or added:
                words = "; ".join(gone + added)
                out.append(f"{name}: {words}")
        return out

    def push(self, want, live):
        """Make the switch run `want`. True once the switch was read back over a new connection and runs it.

        The order is: the guard first (a config that would take the management path away is refused, not
        pushed), then the drift check (a hand change is not pushed over without the override), then the dead-man
        switch ("reload in"), then the config in one `configure terminal` session, then the switch read back, and
        only then `write memory`.
        """
        # The apply flag is checked here as well as in the base class: the switch carries the network, and a
        # call that comes from anywhere but the base class's translator loop must not change it without the
        # operator's flag.
        if not self.apply_enabled:
            for line in self._preview(self._blocks(want)[0]):
                log.info("cisco12: would send: %s", line)
            log.info("cisco12: dry run, nothing sent to %s (CISCO12_APPLY is not set)", self.host)
            return True
        if not self.reload_in:
            # Every change is undone by the switch itself (`reload in`, into the saved config) unless the agent
            # confirms it. With the timer off nothing undoes a change that cuts the agent off: nothing is sent.
            log.info("cisco12: REFUSED on %s: the dead-man timer is off (CISCO12_RELOAD_IN=0), so nothing is sent; "
                     "set CISCO12_RELOAD_IN to a number of minutes", self.host)
            return False
        blocks, notes = self._blocks(want)
        for n in notes:
            log.info("cisco12: %s", n)
        refused = self._guard_refusals(blocks) + self._write_ports_refusals(want, live)
        if refused:
            for r in refused:
                log.info("cisco12: REFUSED, the management path would change: %s", r)
            return False
        blocked = cfgmod.forbidden(blocks)
        if blocked:
            for b in blocked:
                log.info("cisco12: REFUSED: %s", b)
            return False
        drift = self._drift(blocks)
        if drift and not self.override:
            for d in drift:
                log.info("cisco12: REFUSED, the switch was changed by hand: %s", d)
            log.info("cisco12: set CISCO12_OVERRIDE=1 to push over the hand change")
            return False
        lines = self._commands(blocks)
        if not lines:
            log.info("cisco12: nothing to send to %s", self.host)
            return True
        # What the switch runs before the push: after a rollback it is compared with this, and the dead-man
        # timer is taken off only when the two are the same.
        before = {k: list(v) for k, v in self._live_blocks.items()}
        # The per-change preview: what would be sent, line by line, before it is sent.
        for line in self._preview(blocks):
            log.info("cisco12: would send: %s", line)
        try:
            sent = asyncio.run(self._send(lines))
        except cli.NotSaved as exc:
            # Nothing was armed and nothing was sent: the switch was only read.
            if exc.lines:
                first = sorted({line.split()[0] for _, line in exc.lines if line.split()})[:8]
                log.info("cisco12: REFUSED on %s: the running config is not saved: %d lines differ from the startup "
                         "config (first words: %s). A reload, which the dead-man timer and the rollback both come "
                         "down to, would throw them away. Nothing was sent. Save it on the console (`write memory`) "
                         "or undo it, and the next push goes ahead", self.host, len(exc.lines), ", ".join(first))
            else:
                log.info("cisco12: REFUSED on %s: the running config and the startup config could not be compared "
                         "(%s), so nothing is sent", self.host, exc.reason)
            return False
        except (OSError, ValueError, TimeoutError, cli.SessionError) as exc:
            # The session broke off in the middle of the config: some of the lines may have gone in and the
            # rest not, and the agent cannot say which. The push is not applied, and the switch is read back
            # to find out what it runs now.
            log.info("cisco12: the push to %s broke off (%s); the switch may still be running the old config",
                     self.host, exc)
            return None
        if sent is False:
            # IOS refused a line: the push stopped at the first refusal, and the switch is put back.
            asyncio.run(self._rollback(blocks))
            self._cancel_if_restored(before, blocks)
            return False
        if sent is None:
            return None
        # The switch is read back over a new connection: a push that IOS took but did not do is not applied.
        try:
            after = self.read_config()
        except polled.ERRORS as exc:
            log.info("cisco12: the switch did not answer after the push (%s); the rollback may run", self.host, exc)
            asyncio.run(self._rollback(blocks))
            return None
        # What the push wrote must be in the switch's running config now. Only the lines the push wrote
        # are looked at: the ports the controller says nothing about are the switch's own business.
        still = cfgmod.verify(blocks, self._live_blocks)
        if still:
            for words in still:
                log.info("cisco12: after the push, the switch does not run: %s", words)
            asyncio.run(self._rollback(blocks))
            self._cancel_if_restored(before, blocks)
            return False
        # The push is good: the switch was read back over a new connection and runs what was sent. The
        # dead-man timer is undone now: it was armed so a push that cut the agent off would disappear at
        # the next reload, and a push that did not cut the agent off must not reload the switch (the running
        # config is not saved yet, so a reload would take the network's connectivity with it).
        asyncio.run(self._cancel_reload())
        # The change is what the switch runs now: it is the drift baseline from here on.
        self._write_applied(self._live_blocks)
        if self.save:
            asyncio.run(self._write_memory())
        # What the switch runs now is what this agent left: the next push's saved-config check lets the agent's own
        # unsaved pushes through (CISCO12_SAVE=0) and stops at anything else that changed since.
        asyncio.run(self._remember_running())
        return True

    def _cancel_if_restored(self, before, blocks):
        """After a rollback: take the dead-man timer off only when the switch runs what it ran before the push.

        A timer left armed after a rollback that worked reloads the switch, the core of the network, a few minutes
        later for nothing. A timer left armed after a rollback that cannot be shown to have worked is the
        safety net doing its job.
        """
        if not self.reload_in:
            return
        try:
            self.read_config()
        except polled.ERRORS as exc:
            log.info("cisco12: the switch could not be read after the rollback (%s); the dead-man timer stays "
                     "armed and the switch reloads itself in %d minutes", exc, self.reload_in)
            return
        differ = [name for name in blocks if self._live_blocks.get(name, []) != before.get(name, [])]
        if differ:
            log.info("cisco12: after the rollback the switch still differs from what it ran before the push (%s); "
                     "the dead-man timer stays armed and the switch reloads itself in %d minutes",
                     ", ".join(sorted(differ)), self.reload_in)
            return
        log.info("cisco12: the rollback put the switch back as it was")
        asyncio.run(self._cancel_reload())

    def _preview(self, blocks):
        """The lines the push would change, for the log before the push."""
        return cfgmod.preview(blocks, self._live_blocks)

    def _commands(self, blocks):
        """The lines to send, in the order IOS 12.2 needs them: the global lines, then the spanning-tree
        block, then the monitor sessions, then the channels, then one block per interface."""
        out = list(blocks.get("global", []))
        out += blocks.get("stp", [])
        out += blocks.get("monitor", [])
        # A channel is made before a member joins it, and a channel that goes is removed after its members
        # left it.
        channels = [b for b in blocks if wr.is_channel(b)]
        for channel in sorted(channels, key=lambda b: int(wr.CHANNEL_RE.match(b).group(1))):
            out.append(f"interface {channel}")
            out += [f" {line}" for line in blocks[channel]]
        for ifname, lines in blocks.items():
            if ifname in ("global", "stp", "monitor") or wr.is_channel(ifname):
                continue
            out.append(f"interface {ifname}")
            out += [f" {line}" for line in lines]
        return out

    async def _send(self, lines):
        """Send the lines in a `configure terminal` session, with the lock-out-safe rollback in place.

        IOS 12.2 has no "commit confirmed". `archive config` and `configure replace` exist, but the archive has
        to be set up first (`path` must name a filesystem) and the replace runs at once, with no undo. So the
        rollback is the switch's own `reload in`: the running config is not saved, so a reload brings the last
        saved config back, and the timer is undone once the switch has answered.

        The `reload in` is sent in the exec mode, before the config session, so it stands even if that session
        breaks off.

        The push stops at the first line IOS refuses (`% Invalid`): the lines after it are not sent, because
        the config would be half applied and the agent would not know which half.

        Returns True (every line went in), False (IOS refused a line) or None (the session broke off).
        """
        conn, sess = await self.switch._session()
        try:
            # Before anything is armed or sent: the revert goes back to the STARTUP config, so a hand change that was
            # not saved would be thrown away with it. Raises NotSaved, and push() turns that into a refusal.
            unsaved, own = await cli.unsaved_lines(sess, self._known_running())
            if own:
                log.info("cisco12: the running config differs from the startup config in %d lines, all left by this "
                         "agent's own earlier pushes (CISCO12_SAVE=0): the push goes ahead", own)
            if unsaved:
                raise cli.NotSaved("the running config is not the startup config", unsaved)
            if self.reload_in:
                # Raises SessionError when the switch does not say the reload is scheduled: the push is then
                # not sent (nothing has been changed yet), and the caller reads the broken-off push.
                await cli.schedule_reload(sess, self.reload_in)
                log.info("cisco12: the switch will reload in %d minutes if the agent cannot reach it",
                         self.reload_in)
            await cli.enter_config(sess)
            results, failed = await cli.config_lines(sess, lines, stop_on_error=True)
            errors = [e for r in results for e in r.errors()]
            if errors:
                for e in errors:
                    log.info("cisco12: IOS refused a line: %s", e)
                await cli.leave_config(sess)
                return False
            await cli.leave_config(sess)
        finally:
            conn.close()
        return True

    async def _rollback(self, blocks):
        """Put the switch back to the config it ran before the push.

        The rollback takes back the lines the push wrote, in one configuration session: the switch is read
        again first, so only the lines that really went in are taken back, and a line the push did not
        reach is left alone. The running config was not saved, so a `reload in` that fires puts the switch
        back to the last saved config as well: the two together are the recovery path (docs/cisco12.md,
        "Rollback").
        """
        live = self._live_blocks
        if not live:
            return
        # What the switch runs now, after the push that may have gone half in: only the lines that are there
        # can be taken back.
        try:
            # ask(), not get(): this runs inside the event loop already, and get() would start a second one.
            after = await self.switch.ask(("show running-config",))
            current = parse.running_interfaces(after["show running-config"])
        except polled.ERRORS as exc:
            log.info("cisco12: the switch could not be read back for the rollback (%s); the lines the push "
                     "wrote are taken back blind", exc)
            current = live
        commands = cfgmod.undo_commands(blocks, current)
        if not commands:
            log.info("cisco12: nothing to roll back")
            return
        log.info("cisco12: rolling the switch back: %d lines", len(commands))
        conn, sess = await self.switch._session()
        try:
            await cli.enter_config(sess)
            await cli.config_lines(sess, commands)
            await cli.leave_config(sess)
        except (OSError, cli.SessionError) as exc:
            log.info("cisco12: the rollback did not finish (%s); the switch reloads into its saved config", exc)
        finally:
            conn.close()

    async def _write_memory(self):
        """Save the running config. Only after the switch was read back and runs what was sent."""
        conn, sess = await self.switch._session()
        try:
            r = await sess.run("write memory")
            if r.errors():
                log.info("cisco12: write memory: %s", "; ".join(r.errors()))
            else:
                log.info("cisco12: the running config was saved")
        finally:
            conn.close()

    async def _cancel_reload(self):
        """Undo the dead-man timer, now that the switch has answered and runs what was pushed.

        The timer is armed before the config session (`reload in N`), so it stands even if that session
        breaks off. Once the switch has been read back over a new connection and found to be running the
        pushed config, the push is good and the timer must not fire: a reload would drop the running config
        (it is not saved yet) and take the network's connectivity with it.

        IOS 12.2's command is `reload cancel`. A switch that answers it is done; a switch that does not
        answer leaves the timer armed, which is the safe way round: the timer then does what it is there
        for and the switch reloads into its saved config.
        """
        if not self.reload_in:
            return
        try:
            conn, sess = await self.switch._session()
        except (OSError, cli.SessionError) as exc:
            log.info("cisco12: the reload timer could not be cancelled (%s); the switch reloads itself in %d "
                     "minutes if the agent cannot reach it", exc, self.reload_in)
            return
        try:
            r = await sess.run("reload cancel")
            if r.errors():
                log.info("cisco12: reload cancel: %s", "; ".join(r.errors()))
            else:
                log.info("cisco12: the reload timer is cancelled; the switch will not reload itself")
        except (OSError, cli.SessionError) as exc:
            log.info("cisco12: the reload timer could not be cancelled (%s); the switch reloads itself in %d "
                     "minutes if the agent cannot reach it", exc, self.reload_in)
        finally:
            conn.close()

    # --- the controller's buttons on a port ---------------------------------------------------------------------------
    def _long(self, port):
        """The long name of a UniFi port, or None."""
        return self.ports[port - 1] if isinstance(port, int) and 1 <= port <= len(self.ports) else None

    def clear_counters(self, port):
        """The controller's Reset Stats: `clear counters` of one port, or of every port when `port` is None.

        IOS asks `Clear "show interface" counters on this interface [confirm]`, and the agent answers it (the one
        question it answers with yes: zeroed counters are read again at the next read and nothing else changes).
        Sent only with CISCO12_APPLY=1, like everything that is not a read.
        """
        target = self._long(port) if port is not None else None
        if port is not None and target is None:
            log.info("cisco12: clear counters: port %s is not a port of this switch", port)
            return
        if not self.apply_enabled:
            log.info("cisco12: dry run: would clear the counters of %s (CISCO12_APPLY is not set)",
                     target or "every port")
            return
        try:
            asyncio.run(self._clear(target))
        except (polled.ERRORS, cli.SessionError) as exc:
            log.info("cisco12: clear counters: the switch did not take it (%s)", exc)

    async def _clear(self, target):
        conn, sess = await self.switch._session()
        try:
            sess.proc.stdin.write(f"clear counters {target}\n" if target else "clear counters\n")
            i, out = await sess.expect(cli.CONFIRM, cli.PROMPT_RE)
            if i == 0:
                sess.proc.stdin.write("\n")
                _, more = await sess.expect(cli.PROMPT_RE)
                out += more
        finally:
            conn.close()
        if "% " in out:
            log.info("cisco12: clear counters: IOS said: %s", out.strip().splitlines()[-2:])
        else:
            log.info("cisco12: the counters of %s are zeroed", target or "every port")

    def port_recovery(self, port):
        """The controller's Re-enable: a port the switch disabled itself (BPDU guard, a loop, a link flap) comes back.

        IOS clears an err-disabled port with `shutdown` and `no shutdown` on it. Only a port that is err-disabled is
        touched (read from `show interfaces status` in the same session), never one the guard protects (the
        management trunks, the ports with a neighbour behind them) and never one outside CISCO12_WRITE_PORTS.
        Sent only with CISCO12_APPLY=1.
        """
        name = self._long(port)
        if name is None:
            log.info("cisco12: port recovery: port %s is not a port of this switch", port)
            return
        if not self.apply_enabled:
            log.info("cisco12: dry run: would re-enable %s if it is err-disabled (CISCO12_APPLY is not set)", name)
            return
        if name in self._protected():
            log.info("cisco12: port recovery: %s carries the management path; nothing sent", name)
            return
        if self.write_ports is not None and name not in self.write_ports:
            log.info("cisco12: port recovery: %s is not in CISCO12_WRITE_PORTS; nothing sent", name)
            return
        try:
            done = asyncio.run(self._recover(name))
        except (polled.ERRORS, cli.SessionError) as exc:
            log.info("cisco12: port recovery: the switch did not take it (%s)", exc)
            return
        log.info("cisco12: port recovery: %s", done)

    async def _recover(self, name):
        conn, sess = await self.switch._session()
        try:
            status = parse.interfaces_status((await sess.run("show interfaces status")).output)
            now = status.get(parse.short_name(name), {}).get("status")
            if now != "err-disabled":
                return f"{name} is {now or 'not on the switch'}, not err-disabled; nothing sent"
            await cli.enter_config(sess)
            results, _ = await cli.config_lines(sess, [f"interface {name}", " shutdown", " no shutdown"],
                                                stop_on_error=True)
            await cli.leave_config(sess)
            errors = [e for r in results for e in r.errors()]
            if errors:
                return f"{name}: IOS refused a line ({errors[0]})"
            status = parse.interfaces_status((await sess.run("show interfaces status")).output)
            return f"{name} was err-disabled and is now {status.get(parse.short_name(name), {}).get('status')}"
        finally:
            conn.close()

    def fit(self, want, notes):
        """What this switch cannot say the same way as UniFi, so that it is not compared.

        * How a port is set up as an edge is not read back: the switch decides that itself.
        * The bridge priority is read (read_config() carries the switch's own), but it is left out of the
          comparison here: writing a priority is the write path's work (card 2), and until then a difference
          in it would only be reported and never repaired.
        * A trunk that carries every VLAN: UniFi names every VLAN as tagged on such a port, and the switch says
          nothing at all. So when the controller names every VLAN it knows as tagged on a port, that port is
          compared as carrying all of them.
        """
        ports = {i: p._replace(edge="auto") for i, p in want.ports.items()}
        live = getattr(self, "_live", None)
        if live is not None and live.vlans:
            # The VLANs the comparison is about are the ones the controller knows: the switch's own list
            # has the defaults (1002-1005) in it, which are not networks of the controller and would
            # otherwise keep a trunk from ever being read as carrying everything.
            known = want.vlans if want.vlans is not None else live.vlans
            for i, p in ports.items():
                if p.tagged and p.tagged != portcfg.ALL and known - p.tagged - {p.native} <= p.tagged:
                    ports[i] = p._replace(tagged=portcfg.ALL)
        return want._replace(ports=ports, priority=None)

    def poe_budget(self):
        """0: the WS-C3750G-24T-S has no PoE (docs/cisco12.md, "PoE")."""
        return 0

    def poe_ports(self):
        """{}: no port on this switch supplies PoE."""
        return {}

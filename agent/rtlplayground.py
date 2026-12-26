"""RTLPlayground backend (DEVICE_BACKEND=rtlplayground).

Drives RTL8372/RTL8373 switches running RTLPlayground firmware (including PR #1116 PoE support for RTL8238B/C)
via RTLPlayground's native JSON endpoints and POST /cmd CLI interface.

Defaults to dry run (RTLP_APPLY=0): logs what it would send without changing the switch.
"""

import logging
import os

import backend
import polled
import portcfg
import rtlplayground_client as client_mod

log = logging.getLogger("dragoman.rtlplayground")

READ_EVERY = 30


def _parse_protect(raw):
    out = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
            out.update(range(lo, hi + 1))
        else:
            out.add(int(part))
    return frozenset(out)


class RtlPlaygroundBackend(polled.PolledBackend):
    label = "rtlplayground"
    docs = "docs/rtlplayground.md"
    read_every = READ_EVERY
    features = frozenset({"vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        host = os.environ["RTLP_HOST"]
        port = int(os.environ.get("RTLP_PORT", "80"))
        password = os.environ.get("RTLP_PW", "")
        uplink = int(os.environ.get("RTLP_UPLINK") or 0) or None
        self.protect = _parse_protect(os.environ.get("RTLP_PROTECT", ""))
        self.read_only = os.environ.get("RTLP_READ_ONLY", "0") == "1"
        apply = os.environ.get("RTLP_APPLY", "0") == "1" and not self.read_only
        self.poe_enabled = os.environ.get("RTLP_POE", "1") == "1" and not self.read_only
        self.client = client_mod.Client(host, port=port, password=password)
        self._poe_status = {}
        self._poe_budget = 0
        self._poe_up = False
        self._poe_kv = {}
        self._sfp_ports = frozenset()
        self._mgmt_vlan = 1
        self._port_ids = []
        self.features = frozenset() if self.read_only else frozenset({"vlan-access", "vlan-tagging"})
        super().__init__(
            state_dir, mac, host, self._port_ids, uplink, apply,
            repin=False, repin_var="RTLP_APPLY",
        )

    def _read_poe(self):
        if not self.poe_enabled:
            return None
        try:
            poe_json = self.client.poe()
        except client_mod.HttpError as exc:
            log.info("rtlplayground: /poe.json unavailable (%s); keeping last PoE state", exc)
            return None
        status, budget, up = client_mod.parse_poe_status(poe_json)
        self._poe_status = status
        self._poe_budget = budget
        self._poe_up = up
        return poe_json

    def _poe_diffs(self):
        """Return list of (port, want_mode, live_mode) where controller PoE differs from switch."""
        if not self.poe_enabled or not self._poe_status or not self._poe_kv:
            return []
        running = {p: s.get("poe_mode") for p, s in self._poe_status.items()}
        wanted = backend.poe_modes(self._poe_kv, self._poe_status)
        return [(p, want_mode, running.get(p)) for p, want_mode in sorted(wanted.items())
                if running.get(p) != want_mode]

    def read_state(self):
        info = self.client.information()
        ports = self.client.ports()
        traffic = self.client.traffic()
        l2 = self.client.l2_all()
        self._read_poe()
        self._sfp_ports = frozenset(int(p["port"]) for p in (ports or []) if p.get("isSFP"))
        rows = client_mod.parse_port_table(ports, traffic, l2)
        self._port_ids = [r["port_idx"] for r in rows]
        self.ports = self._port_ids
        return rows, client_mod.parse_system_info(info), [], client_mod.parse_environment(info)

    def read_config(self):
        ports = self.client.ports()
        vlanlist = self.client.vlanlist()
        self._read_poe()
        self._sfp_ports = frozenset(int(p["port"]) for p in (ports or []) if p.get("isSFP"))
        mgmt = (vlanlist or {}).get("mgmt")
        self._mgmt_vlan = int(mgmt) if mgmt else 1
        vlans_by_id = {}
        for v in (vlanlist or {}).get("vlan") or []:
            vid = int(v["id"])
            vlans_by_id[vid] = self.client.vlan(vid)
        cfg = client_mod.parse_config(ports, vlanlist, vlans_by_id)
        self._port_ids = sorted(cfg.ports)
        self.ports = self._port_ids
        return cfg

    def fit(self, want, notes):
        """Drop settings RTLPlayground does not manage so comparisons stay honest (no false 'applied')."""
        def odd(words, test):
            ports = sorted(i for i, p in want.ports.items() if test(p))
            if ports:
                notes.append(f"ports {ports}: {words}")

        odd("edge port is not translated", lambda p: p.edge != "auto")
        odd("BPDU guard is not translated", lambda p: p.guard)
        odd("STP per-port disable is not translated", lambda p: not p.stp)
        odd("link aggregation is not translated", lambda p: p.lag is not None)
        odd("loop protection is not translated", lambda p: p.loop)
        odd("port isolation is not translated", lambda p: p.isolated)
        odd("SFP+ disable is not supported by RTLPlayground CLI; left enabled",
            lambda p: (not p.enabled) and any(
                i in self._sfp_ports and want.ports[i] is p for i in want.ports
            ))

        adjusted = {}
        for idx, p in want.ports.items():
            enabled = True if idx in self._sfp_ports else p.enabled
            name = client_mod.sanitize_port_name(p.name)
            adjusted[idx] = p._replace(
                enabled=enabled,
                name=name,
                edge="auto",
                guard=False,
                stp=True,
                lag=None,
                loop=False,
                isolated=False,
            )
        # RTLPlayground only stores VLANs that have at least one member port.
        used_vids = client_mod._used_vlans(want._replace(ports=adjusted))
        empty_vids = sorted((want.vlans or frozenset()) - used_vids)
        if empty_vids:
            notes.append(f"VLANs {empty_vids}: no port is a member; skipped")
        return want._replace(
            ports=adjusted,
            vlans=frozenset(used_vids) if want.vlans is not None else None,
            priority=None,
            igmp=None,
            snoop=None,
        )

    def _plan(self, want, live):
        cmds, refusals = client_mod.plan_commands(
            want, live,
            uplink=self.uplink,
            protect=self.protect,
            mgmt_vlan=self._mgmt_vlan,
            sfp_ports=self._sfp_ports,
        )
        for port, want_mode, live_mode in self._poe_diffs():
            if port in self.protect:
                refusals.append(f"port {port} is in RTLP_PROTECT and PoE would change ({live_mode} -> {want_mode})")
        if refusals:
            return [], refusals
        return cmds, []

    def _reconcile(self, drift=False):
        if not self.ports:   # main() calls apply() on saved config before the first tick()
            try:
                self.read_config()
            except polled.ERRORS as exc:
                log.info("rtlplayground: cannot read %s (%s)", self.host, exc)
                return None
        result = super()._reconcile(drift)
        if result is True and self.apply_enabled and self.poe_enabled and self._poe_diffs():
            if not self.apply_poe(self._poe_kv):
                return False
        return result

    def refused(self, want, live):
        _, refusals = self._plan(want, live)
        return refusals

    def rehearse(self, want, live):
        cmds, refusals = self._plan(want, live)
        for r in refusals:
            log.info("rtlplayground: dry run refused: %s", r)
        for c in cmds:
            log.info("rtlplayground: dry run would run: %s", c)
        for port, want_mode, live_mode in self._poe_diffs():
            log.info("rtlplayground: dry run would set PoE port %d: %s -> %s", port, live_mode, want_mode)

    def push(self, want, live):
        cmds, refusals = self._plan(want, live)
        if refusals:
            for r in refusals:
                log.info("rtlplayground: push refused: %s", r)
            return False
        if not cmds and not self._poe_diffs():
            return True
        for c in cmds:
            log.info("rtlplayground: running: %s", c)
            self.client.run_cmd(c)
        # Verify the WHOLE config after reading back, not just remaining commands.
        after = self.read_config()
        diffs = portcfg.diff(want, after)
        if diffs:
            log.info("rtlplayground: verify mismatch after push: %s", diffs)
            return False
        if self.poe_enabled and self._poe_diffs():
            if not self.apply_poe(self._poe_kv):
                return False
        return True

    def apply(self, system_cfg):
        self._poe_kv = client_mod.parse_system_cfg_kv(system_cfg)
        return super().apply(system_cfg)

    # --- PoE hooks (backend.py) ---------------------------------------------------------------------------------
    def poe_ports(self):
        if self.read_only or not self.poe_enabled or not self._poe_status:
            return {}
        return {p: (backend.POE_8023AF | backend.POE_8023AT) for p in self._poe_status}

    def poe_budget(self):
        return self._poe_budget if (not self.read_only and self.poe_enabled) else 0

    def poe_status(self):
        return dict(self._poe_status) if (not self.read_only and self.poe_enabled) else {}

    def set_poe_mode(self, port, mode):
        if not self.poe_enabled or not self.apply_enabled or port not in self._poe_status:
            return False
        if port in self.protect:
            log.info("rtlplayground: refusing PoE change on protected port %d", port)
            return False
        if mode not in ("auto", "off"):
            log.info("rtlplayground: unsupported PoE mode %r on port %d", mode, port)
            return False
        self.client.run_cmd(f"poe port {port} {'on' if mode == 'auto' else 'off'}")
        self._read_poe()
        return True

    def power_cycle(self, port):
        if not self.poe_enabled or not self.apply_enabled or port not in self._poe_status:
            return False
        if port in self.protect:
            log.info("rtlplayground: refusing PoE power-cycle on protected port %d", port)
            return False
        self.client.run_cmd(f"poe port {port} reset")
        self._read_poe()
        return True

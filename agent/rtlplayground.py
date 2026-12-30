"""RTLPlayground backend (DEVICE_BACKEND=rtlplayground).

Drives RTL8372/RTL8373 switches running RTLPlayground firmware (including PR #1116 PoE support for RTL8238B/C)
via RTLPlayground's native JSON endpoints and POST /cmd CLI interface.

Defaults to dry run (RTLP_APPLY=0): logs what it would send without changing the switch.
"""

import logging
import os
import re
import time

import backend
import polled
import portcfg
import rtlplayground_client as client_mod

log = logging.getLogger("dragoman.rtlplayground")

READ_EVERY = 30
CONFIRM = 20   # seconds a sent config has to read back
UNDO_TRIES = 3


def parse_lldp(text):
    """RTLP_LLDP's `port=chassis_mac[/remote_port]` entries (the format settings.py checks)."""
    out = []
    for item in (text or "").split(","):
        item = item.strip()
        if not item:
            continue
        port, _, rest = item.partition("=")
        chassis, slash, remote = rest.partition("/")
        out.append((int(port.strip()), chassis.strip().upper(), int(remote.strip()) if slash and remote.strip() else None))
    return out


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
        self.protect = portcfg.port_numbers(os.environ.get("RTLP_PROTECT", ""))
        self.lldp_neighbors = parse_lldp(os.environ.get("RTLP_LLDP", ""))
        self.read_only = os.environ.get("RTLP_READ_ONLY", "0") == "1"
        apply = os.environ.get("RTLP_APPLY", "0") == "1" and not self.read_only
        self.poe_enabled = os.environ.get("RTLP_POE", "1") == "1" and not self.read_only
        self.client = client_mod.Client(host, port=port, password=password)
        self._poe_status = {}
        self._poe_budget = 0
        self._live = None            # read_config()'s last answer
        self._members = {}           # and the real members of its VLANs
        self._sent = {}              # {VLAN: members} that push() or its undo wrote, while it reads them back
        self._sfp_ports = self._up = frozenset()
        self._mgmt_vlan = 1
        self._port_ids = []
        self.features = frozenset() if self.read_only else frozenset({"vlan-access", "vlan-tagging"})
        super().__init__(
            state_dir, mac, host, self._port_ids, uplink, apply,
            repin=False, repin_var="RTLP_APPLY",
        )

    def adopt_guard(self, login, url=None):
        return self.first.refusal(login, url, "RTLP_APPLY") if self.apply_enabled else None

    def _found(self, ids):
        """The switch says which ports it has."""
        for name, ports in (("RTLP_UPLINK", {self.uplink} - {None}), ("RTLP_PROTECT", self.protect)):
            if ports - set(ids):
                raise ValueError(f"{name} names port {max(ports - set(ids))}: the switch has {len(ids)} ports")
        self.ports = self._port_ids = ids

    def _read_poe(self):
        if not self.poe_enabled:
            return None
        try:
            poe_json = self.client.poe()
        except client_mod.HttpError as exc:
            log.info("rtlplayground: /poe.json unavailable (%s); keeping last PoE state", exc)
            return None
        status, budget = client_mod.parse_poe_status(poe_json)
        self._poe_status = status
        self._poe_budget = budget
        return poe_json

    def _read_lldp(self):
        try:
            return self.client.lldp()
        except client_mod.HttpError as exc:
            log.info("rtlplayground: /lldp.json unavailable (%s); carrying on without its neighbours", exc)
            return None

    def _asked_poe(self, notes):
        """{port: power on or off} as the controller's config has it. A port it says nothing about is left out."""
        kv = client_mod.parse_system_cfg_kv(self._cfg)
        out = {}
        for i, mode in backend.poe_modes(kv, [i for i in self._poe_status if f"switch.port.{i}.poe" in kv]).items():
            if mode in ("auto", "off"):
                out[i] = mode == "auto"
            else:
                notes.append(f"port {i}: PoE {mode} is not supported; left as it is")
        return out

    def read_state(self):
        info = self.client.information()
        ports = self.client.ports()
        traffic = self.client.traffic()
        l2 = self.client.l2_all()
        self._read_poe()
        self._sfp_ports = frozenset(int(p["port"]) for p in (ports or []) if p.get("isSFP"))
        rows = client_mod.parse_port_table(ports, traffic, l2)
        self._found([r["port_idx"] for r in rows])
        system = client_mod.parse_system_info(info)
        if re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", system.get("mac", "")):
            self.chassis = system["mac"]       # the firmware sends its management MAC as the LLDP chassis ID
        return rows, system, self._lldp_rows(rows, self._read_lldp()), client_mod.parse_environment(info)

    def _lldp_rows(self, rows, lldp):
        """The switch's neighbours: its /lldp.json list when present, else RTLP_LLDP for older firmware."""
        if isinstance(lldp, dict) and isinstance(lldp.get("neighbors"), list):
            return self._lldp_json_rows(rows, lldp["neighbors"])
        return self._lldp_setting_rows(rows)

    def _lldp_json_rows(self, rows, neighbours):
        by_idx = {r["port_idx"]: r for r in rows}
        out = []
        for n in neighbours:
            if not isinstance(n, dict):
                continue
            try:
                port = int(n.get("port"))
            except (TypeError, ValueError):
                continue
            row = by_idx.get(port)
            if not row or not row.get("up"):
                continue
            # #589/#593 name the fields chassis, portId, portDesc; accept the earlier names too.
            chassis = str(n.get("chassis") or n.get("chassis_id") or "").strip()
            if not chassis:
                continue
            mac_chassis = bool(re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", chassis))
            if mac_chassis:
                chassis = chassis.upper()
            out.append({"chassis_id": chassis, "is_wired": True, "local_port_idx": port,
                        "local_port_name": f"Port {port}",
                        "port_id": str(n.get("portId") or n.get("port_id") or ""),
                        "port_descr": str(n.get("portDesc") or n.get("port_description") or "")})
            if mac_chassis:
                # A posed device (its DEVICE_MAC differs from its wire MAC) is not in the switch's FDB; the
                # controller finds a device on a port by its MAC in that port's mac_table, so add the LLDP chassis.
                table = row.setdefault("mac_table", [])
                if not any(str(e.get("mac", "")).lower() == chassis.lower() for e in table):
                    table.append({"mac": chassis.lower(), "vlan": self._mgmt_vlan})
                    row["mac_table_count"] = len(table)
        return out

    def _lldp_setting_rows(self, rows):
        """RTLP_LLDP's neighbours for firmware whose /lldp.json has no neighbours list."""
        if not self.lldp_neighbors:
            return []
        by_idx = {r["port_idx"]: r for r in rows}
        out = []
        for port, chassis, remote in self.lldp_neighbors:
            row = by_idx.get(port)
            if not row or not row.get("up"):
                continue
            out.append({"chassis_id": chassis, "is_wired": True, "local_port_idx": port,
                        "local_port_name": f"Port {port}", "port_id": f"Port {remote}" if remote else "",
                        "port_descr": ""})
            table = row.setdefault("mac_table", [])
            if not any(str(e.get("mac", "")).lower() == chassis.lower() for e in table):
                table.append({"mac": chassis.lower(), "vlan": self._mgmt_vlan})
                row["mac_table_count"] = len(table)
        return out

    def read_config(self):
        try:
            return self._read_config()
        except (AttributeError, LookupError, TypeError, OverflowError, RecursionError) as exc:   # push() must get to its undo
            raise ValueError(f"an answer this backend does not know ({type(exc).__name__}: {exc})") from None

    def _read_config(self):
        ports = self.client.ports()
        self._up = client_mod.ports_up(self.client.traffic())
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
        self._members = client_mod.vlan_members(vlans_by_id)
        if self.poe_enabled:
            cfg = cfg._replace(ports={i: p._replace(poe=self._poe_status[i]["poe_mode"] == "auto" if i in self._poe_status else None)
                                      for i, p in cfg.ports.items()})
        self._live = cfg
        self._found(sorted(cfg.ports))
        return cfg

    def differences(self, want, live):
        """And the VLANs just written whose members are others than sent, which `live` may not show. Only those: a port that was in two
        untagged VLANs before the agent came is no reason to change the switch."""
        out = super().differences(want, live)
        for vid, sent in sorted(self._sent.items()):
            has = self._members.get(vid)
            if has != sent:
                has, sent = ("no such VLAN" if m is None else " ".join(m) or "none" for m in (has, sent))
                out.append((f"VLAN {vid}", f"members {has} -> {sent}", False))
        return out

    def fit(self, want, notes):
        """Drop settings RTLPlayground does not manage so comparisons stay honest (no false 'applied')."""
        def odd(words, test):
            ports = sorted(i for i, p in want.ports.items() if test(p))
            if ports:
                notes.append(f"ports {ports}: {words}")

        odd("edge port is not translated", lambda p: p.edge != "auto")
        odd("BPDU guard is not translated", lambda p: p.guard)
        odd("STP per-port disable is not translated", lambda p: not p.stp)
        odd("SFP+ disable is not supported by RTLPlayground CLI; left enabled",
            lambda p: (not p.enabled) and any(
                i in self._sfp_ports and want.ports[i] is p for i in want.ports
            ))

        asked, adjusted = self._asked_poe(notes), {}
        for idx, p in want.ports.items():
            enabled = True if idx in self._sfp_ports else p.enabled
            name = client_mod.sanitize_port_name(p.name)
            have = self._live.ports.get(idx) if self._live else None
            if have and not p.enabled and p.native is None:
                # UniFi sends a disabled port without VLANs, but on this switch a port always has a PVID.
                p = p._replace(native=have.native, tagged=have.tagged)
            adjusted[idx] = p._replace(
                enabled=enabled,
                name=name,
                edge="auto",
                guard=False,
                stp=True,
                poe=asked.get(idx, have.poe if have else None),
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
        return client_mod.plan_commands(
            want, live,
            uplink=self.uplink,
            up=self._up,
            protect=self.protect,
            mgmt_vlan=self._mgmt_vlan,
            sfp_ports=self._sfp_ports,
            members=self._members,
        )

    def _reconcile(self, drift=False):
        if not self.ports:   # main() calls apply() on saved config before the first tick()
            try:
                self.read_config()
            except polled.ERRORS as exc:
                log.info("rtlplayground: cannot read %s (%s)", self.host, exc)
                return None
        return super()._reconcile(drift)

    def refused(self, want, live):
        _, refusals = self._plan(want, live)
        return refusals

    def rehearse(self, want, live):
        cmds, refusals = self._plan(want, live)
        for r in refusals:
            log.info("rtlplayground: dry run refused: %s", r)
        for c in cmds:
            log.info("rtlplayground: dry run would run: %s", c)

    def push(self, want, live):
        cmds, refusals = self._plan(want, live)
        if refusals:
            for r in refusals:
                log.info("rtlplayground: push refused: %s", r)
            return False
        if not cmds:
            return True
        self._sent = client_mod.written_vlans(cmds)
        before = {vid: self._members.get(vid) for vid in self._sent}
        try:
            return self._push(want, live, cmds, before)
        finally:
            self._sent = {}

    def _push(self, want, live, cmds, before):
        try:
            self._run(cmds)
            left = self.differs(want, CONFIRM)
        except polled.ERRORS as exc:
            left = f"a command failed: {exc}"
        if not left:
            return True
        log.info("rtlplayground: NOT CONFIRMED on %s (%s); putting the old settings back", self.host, left)
        self._sent = before
        return self._undo(live, before)

    def _run(self, cmds):
        for c in cmds:
            log.info("rtlplayground: running: %s", c)
            self.client.run_cmd(c)

    def _undo(self, before, vlans):
        """False once the switch runs its settings from before the push again, None when that is not known. `vlans`: the members
        that the VLANs it wrote had."""
        stays = []
        for _ in range(UNDO_TRIES):   # planned from what the switch runs now, so it can start over
            try:
                # Without the uplink and RTLP_PROTECT: they keep ports as they were, and this puts them back.
                cmds, refusals = client_mod.plan_commands(before, self.read_config(), mgmt_vlan=self._mgmt_vlan,
                                                          sfp_ports=self._sfp_ports, undo=vlans)
                stays = refusals or stays   # the next try may not see it any more, once a VLAN is deleted
                self._run(cmds)
                left = "; ".join(stays) or self.differs(before, CONFIRM)
                break
            except polled.ERRORS as exc:
                left = str(exc)
                time.sleep(2)
        if left:
            log.info("WARNING: the old settings of %s are not confirmed (%s). The agent saved nothing: turning the switch "
                     "off and on brings the saved ones back", self.host, left)
            return None
        log.info("rtlplayground: %s runs its settings from before the change again", self.host)
        return False

    # --- PoE hooks (backend.py) ---------------------------------------------------------------------------------
    def poe_ports(self):
        if self.read_only or not self.poe_enabled or not self._poe_status:
            return {}
        return {p: (backend.POE_8023AF | backend.POE_8023AT) for p in self._poe_status}

    def poe_budget(self):
        return self._poe_budget if (not self.read_only and self.poe_enabled) else 0

    def poe_status(self):
        return dict(self._poe_status) if (not self.read_only and self.poe_enabled) else {}

    def power_cycle(self, port):
        if not self.poe_enabled or not self.apply_enabled or port not in self._poe_status:
            return False
        if port == self.uplink or port in self.protect:
            log.info("rtlplayground: refusing PoE power-cycle on port %d: it is %s", port,
                     "the uplink" if port == self.uplink else "in RTLP_PROTECT")
            return False
        if self.first.held:
            log.info("rtlplayground: refusing PoE power-cycle on port %d: the first config is held", port)
            return False
        self.client.run_cmd(f"poe port {port} reset")
        self._read_poe()
        return True

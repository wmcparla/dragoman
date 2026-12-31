"""MikroTik full SwOS backend: a CRS3xx, CSS3xx or CSS106 behind the UniFi controller, read-only unless SWOS_APPLY=1
(docs/swos_full.md).

  read     link.b, rstp.b, stats.b, !dhost.b, sys.b, sfp.b and poe.b: ports, spanning tree, counters, MAC table,
           SFP modules, PoE
  compare  fwd.b, vlan.b, link.b, rstp.b and lacp.b against the controller's config; differences are logged
  write    nothing without SWOS_APPLY=1: ReadOnlyApi refuses every request that is not a GET, before it opens a
           connection. With it, the pages swos_full_plan.py names, and nothing else
  safety   SwOS has no transaction and nothing that undoes a change by itself. So the uplink and the ports in SWOS_PROTECT
           are never changed but for VLANs the agent itself adds, and what was written is read back: when it differs, the agent writes the old settings back

Full SwOS has the wire format and login of SwOS Lite (swos.py) with other names for its settings, another code for the
"strict" VLAN mode, and the VLAN of each MAC address.
"""

import json
import logging
import math
import os
import re
import time

import backend
import polled
import portcfg
import swos
import swos_full_plan as plan
from backend import POE_8023AF, POE_8023AT
from polled import PolledBackend
from swos import ONLY_TAGGED, ONLY_UNTAGGED, bit, text
from swos_full_plan import POE_AUTO, POE_OFF, STRICT

log = logging.getLogger("dragoman.swos_full")

READ_EVERY = 15          # seconds: the switch's own page asks more often than this
MODES = ("disabled", "optional", "enabled", "strict")   # VLAN mode; on SwOS Lite strict is 2
CONFIRM = 30             # seconds a written config has to read back
POE_PAUSE = 5            # seconds without power in a power cycle
POE_POWERED = 3          # poes: 1 disabled, 2 waiting for load, 3 powered on, 4 overload, 5 short circuit
# What counts as an error or a dropped packet, by the names of the switch's own Errors page. Pauses, collisions that were
# retried and deferred packets are none.
RX_ERRORS = ("rte", "rfcs", "rae", "rr", "fr")   # MAC errors, FCS errors, jabber, runts, fragments
TX_ERRORS = ("tur", "tec", "tlc")                # underruns, excessive collisions, late collisions
RX_DROPPED = ("rov",)                            # overruns
NO_READING = -128        # sfp.b tmp: no module, or one without diagnostics
STATS = ("stats.b", "!stats.b")   # the page has one name or the other, by model and version


class ReadOnlyApi(swos.Api):
    """swos.Api that can only GET."""

    def _once(self, method, path, body, auth=None):
        if method != "GET":
            raise AssertionError(f"{method} {path}: the full SwOS backend is read-only")
        return super()._once(method, path, body, auth)

    def __call__(self, page):
        return super().__call__("GET", page)


class WriteApi(ReadOnlyApi):
    """GET, and post() to the pages whose format is known."""

    def _once(self, method, path, body, auth=None):
        if method == "POST" and path[1:] in plan.PAGES:
            return swos.Api._once(self, method, path, body, auth)
        return super()._once(method, path, body, auth)

    def post(self, page, value):
        """The challenge comes from a GET, so the only POST the switch ever sees is the one with the login and the settings."""
        path = f"/{page}"
        if page not in plan.PAGES:
            raise AssertionError(f"POST {path}: the full SwOS backend is read-only there")
        body = swos.encode(value)
        status, challenge, _ = self._once("GET", path, None)
        if status != 401:
            raise OSError(f"GET {path}: HTTP {status} without a login")
        status, _, _ = self._once("POST", path, body, self._authorization("POST", path, challenge))
        if status == 401:
            raise PermissionError(f"{self.host} refused the login (SWOS_USER, SWOS_PW)")
        if status != 200:
            raise OSError(f"POST {path}: HTTP {status}")


def lists(page, names, count):
    """Raises ValueError unless every one of `names` on the page is a list of `count` entries."""
    for name in names:
        if not isinstance(page.get(name), list) or len(page[name]) != count:
            raise ValueError(f"not the full SwOS settings this backend knows ({name})")


def numbers(page, names):
    for name in names:
        if not isinstance(page.get(name), int):
            raise ValueError(f"not the full SwOS settings this backend knows ({name})")


def cages(link):
    """(number of ports, port indexes that are SFP cages), as the switch says itself."""
    if not isinstance(link, dict):
        raise ValueError("not the full SwOS settings this backend knows (link.b)")
    numbers(link, ("prt", "sfp", "sfpo", "en", "lnk", "dpx"))
    lists(link, ("nm", "spd"), link["prt"])
    return link["prt"], range(link["sfpo"], link["sfpo"] + link["sfp"])


# --- the switch's configuration ------------------------------------------------------------------------------------

def config(fwd, vlan, link, rstp, lacp, power=None):
    """The switch's configuration as a portcfg.Config. A frame leaves a port untagged when its VLAN is the port's
    default VLAN, and tagged in every other VLAN the port is a member of."""
    count, sfp = cages(link)
    if not all(isinstance(p, dict) for p in (fwd, rstp, lacp)) or not isinstance(vlan, list):
        raise ValueError("not the full SwOS settings this backend knows")
    lists(fwd, ("vlan", "vlni", "dvid"), count)
    lists(lacp, ("grp",), count)
    if not all(isinstance(n, int) for name in ("vlan", "vlni", "dvid") for n in fwd[name]):
        raise ValueError("not the full SwOS settings this backend knows (fwd.b)")
    numbers(fwd, ("fvid",))
    numbers(rstp, ("ena",))
    for v in vlan:
        numbers(v, ("vid", "mbr"))
    out = {}
    for i in range(count):
        mode, receive, default = fwd["vlan"][i], fwd["vlni"][i], fwd["dvid"][i]
        member = {v["vid"] for v in vlan if bit(v["mbr"], i)}
        # As on SwOS Lite: strict drops a VLAN the port is not a member of. Not proven for the default VLAN here
        # (docs/swos_full.md, "What differs from SwOS Lite").
        native = default if receive != ONLY_TAGGED and (default in member or mode != STRICT) else None
        tagged, odd = frozenset(member - {default}), []
        if mode != STRICT:
            odd.append(f"VLAN mode is {MODES[mode] if mode < len(MODES) else mode}, not strict")
        if bit(fwd["fvid"], i):
            odd.append("Force VLAN ID is on")
        if receive == ONLY_UNTAGGED and tagged:
            odd.append("tagged frames are dropped on the way in")
        if native is None and default in member:
            odd.append(f"VLAN {default} leaves untagged but is not taken in untagged")
        if lacp["grp"][i]:
            odd.append("in a link aggregation, which the agent does not manage")
        for v in vlan if "fct" in link else ():      # a CSS106 has the tag of each VLAN set per port
            if v["prt"][i] == (plan.ADD if v["vid"] == default else plan.STRIP):
                odd.append(f"VLAN {v['vid']} leaves {'tagged' if v['vid'] == default else 'without its tag'}")
        name = text(link["nm"][i])
        out[i + 1] = portcfg.Port(
            enabled=bit(link["en"], i), native=native, tagged=tagged, stp=bit(rstp["ena"], i),
            name=None if name == plan.default_name(i, link) else portcfg.clean_name(name), odd="; ".join(odd),
            poe={POE_AUTO: True, POE_OFF: False}.get(power["poe"][i]) if power and i < len(power["poe"]) else None)
    return portcfg.Config(out)


# --- the port table ------------------------------------------------------------------------------------------------

def optics(page, count):
    """[the inform's sfp_* fields] of each cage, from sfp.b. SwOS does not name the module's standard, and what it says of
    a copper cable (a wavelength, "multi-mode fiber") is wrong, so sfp_compliance is left out."""
    names = {"sfp_vendor": "vnd", "sfp_part": "pnr", "sfp_rev": "rev", "sfp_serial": "ser"}
    lists(page, (*names.values(), "tmp", "vcc", "tbs", "tpw", "rpw"), count)
    out = []
    for i in range(count):
        row = {ours: text(page[theirs][i]).strip() for ours, theirs in names.items()}
        if not any(row.values()):
            out.append({"sfp_found": False})
            continue
        row["sfp_found"] = True
        celsius = page["tmp"][i] - (1 << 32 if page["tmp"][i] >> 31 else 0)
        if celsius != NO_READING:
            # Power is in 0.1 uW; -40 dBm, the least that can be said with it, is also no light at all.
            row.update(sfp_temperature=celsius, sfp_voltage=page["vcc"][i] / 1000, sfp_current=page["tbs"][i],
                       **{f"sfp_{way}power": round(10 * math.log10(max(page[f"{way[0]}pw"][i], 1) / 10000), 2)
                          for way in ("tx", "rx")})
        out.append(row)
    return out


def table(link, rstp, stats, hosts, modules=()):
    count, sfp = cages(link)
    numbers(rstp, ("ena", "lrn", "fwd", "edge"))
    lists(rstp, ("role", "cst"), count)
    lists(stats, ("rb", "rbh", "tb", "tbh", "rup", "rmp", "rbp", "tup", "tmp", "tbp", "rfcs", "tec"), count)
    macs, rows = {}, []
    for h in hosts:
        macs.setdefault(h["prt"], []).append(
            {"mac": ":".join(re.findall("..", h["adr"])), "vlan": h["vid"], "static": False, "age": 0})

    def total(names, i):
        """The sum of the counters this version has."""
        return sum(stats[n][i] for n in names if n in stats)

    def wide(name, i):
        """A counter with its high word, which older versions have for the bytes only."""
        high = stats.get(name + "h")
        return stats[name][i] + ((high[i] << 32) if high else 0)

    for i in range(count):
        up, code = bit(link["lnk"], i), link["spd"][i]
        counters = {"rx_bytes": wide("rb", i), "tx_bytes": wide("tb", i),
                    "rx_packets": sum(wide(n, i) for n in ("rup", "rmp", "rbp")),
                    "tx_packets": sum(wide(n, i) for n in ("tup", "tmp", "tbp")),
                    "rx_multicast": wide("rmp", i), "rx_broadcast": wide("rbp", i),
                    "tx_multicast": wide("tmp", i), "tx_broadcast": wide("tbp", i),
                    "rx_errors": total(RX_ERRORS, i), "tx_errors": total(TX_ERRORS, i)}
        if "rov" in stats:
            counters["rx_dropped"] = total(RX_DROPPED, i)
        role = swos.ROLES[rstp["role"][i]] if bit(rstp["ena"], i) and rstp["role"][i] < len(swos.ROLES) else None
        state = swos.STATES[bit(rstp["lrn"], i) + 2 * bit(rstp["fwd"], i)]
        rows.append(polled.row(
            i + 1, text(link["nm"][i]), up, swos.SPEEDS[code] if code < len(swos.SPEEDS) else 0, i in sfp,
            bit(link["dpx"], i), bit(link["en"], i), macs.get(i, []), counters,
            flowctrl_rx=up and bit(link.get("rfct", 0), i), flowctrl_tx=up and bit(link.get("tfct", 0), i),
            **(modules[i - sfp.start] if modules and i in sfp else {}),
            **polled.stp_fields(role, state, rstp["cst"][i], bit(rstp["edge"], i), up)))
    return rows


def poe(page):
    """{UniFi port: Backend.poe_status() readings}. A port forced on has no equivalent in UniFi and is left out."""
    count = len(page["poe"])
    lists(page, ("poe", "poes", "curr", "volt", "pwr"), count)
    out = {}
    for i, mode in enumerate(page["poe"]):
        if mode not in (POE_OFF, POE_AUTO):
            continue
        on = page["poes"][i] == POE_POWERED
        out[i + 1] = {"poe_mode": "auto" if mode == POE_AUTO else "off", "poe_enable": on, "poe_good": on,
                      "poe_class": "Unknown", "poe_power": f"{page['pwr'][i] / 10 if on else 0:.2f}",
                      "poe_voltage": f"{page['volt'][i] / 10 if on else 0:.2f}",
                      "poe_current": f"{page['curr'][i] if on else 0:.2f}"}
    return out


class SwosFullBackend(PolledBackend):
    label, docs = "swos_full", "docs/swos_full.md"
    read_only, read_every = True, READ_EVERY
    features = frozenset({"device-ssh", "stp", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        apply = os.environ.get("SWOS_APPLY", "0") == "1"
        self.read_only = not apply
        super().__init__(state_dir, mac, os.environ["SWOS_HOST"], [], int(os.environ.get("SWOS_UPLINK", "0") or 0),
                         apply, False, "")
        self.protect = portcfg.port_numbers(os.environ.get("SWOS_PROTECT", ""))
        self.api = (WriteApi if apply else ReadOnlyApi)(self.host, int(os.environ.get("SWOS_PORT", "80")), os.environ["SWOS_USER"],
                               os.environ["SWOS_PW"])
        self.budget = int(os.environ.get("SWOS_POE_BUDGET", "0") or 0)
        if not apply:   # the controller refuses a port's VLANs for a switch that does not claim them
            show = os.environ.get("SWOS_SHOW_VLANS") == "1"
            self.features = self.features - {"stp"} if show else frozenset({"device-ssh"})
        self._raw = self._live = None
        self._half = {}        # {port: (native, tagged, odd) before} where a change and then its undo did not take
        self._own_file = os.path.join(state_dir, "swos_full-vlans.json")
        self._own, self._gone, self._sweep_t = self._read_own(), frozenset(), 0
        self._stats, self._poe, self._poe_said, self._sfp_said = None, {}, None, False

    # --- read ---------------------------------------------------------------------------------------------------
    def _read_stats(self):
        if self._stats:
            return self.api(self._stats)
        for page in STATS:
            try:
                found = self.api(page)
            except (PermissionError, TimeoutError):
                raise
            except polled.ERRORS as exc:   # a redirect or an empty answer: this version has the other name
                problem = exc
                continue
            self._stats = page
            return found
        raise OSError(f"no counters ({problem})")

    def _read_optics(self, count):
        """The modules, or () from a switch without cages or with a page this backend does not know: the ports are shown
        all the same."""
        if not count:
            return ()
        try:
            page = self.api("sfp.b")
            return optics({k: v if isinstance(v, list) else [v] for k, v in page.items()}, count)     # a CSS106 has one cage
        except (PermissionError, TimeoutError):
            raise
        except (*polled.ERRORS, AttributeError, TypeError) as exc:
            if not self._sfp_said:
                log.info("SFP modules not shown: %s", exc)
            self._sfp_said = True
            return ()

    def read_state(self):
        link, rstp, hosts, sys = (self.api(p) for p in ("link.b", "rstp.b", "!dhost.b", "sys.b"))
        if plan.layout(link) is plan.CSS106:
            link, default = plan.full_link(link), self.api("fwd.b")["dvid"]
            hosts = [{**h, "vid": h["vid"] or default[h["prt"]]} for h in hosts]     # 0: one table for all VLANs
        stats, power = self._read_stats(), self.api("poe.b") if self.budget else None
        try:
            rows = table(link, rstp, stats, hosts, self._read_optics(len(cages(link)[1])))
            self._poe = poe(power) if power else {}
            self._hardware = text(sys.get("brd") or ""), "SwOS " + (text(sys.get("ver") or "") or "?")
            system, env = {"uptime": sys["upt"] // 100}, {}
            if 0 < sys.get("temp", 0) < 128:
                env = {"has_temperature": True, "general_temperature": sys["temp"]}
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise ValueError(f"an answer this backend does not know ({type(exc).__name__}: {exc})") from None
        self._found(len(rows))
        return rows, system, [], env

    def _found(self, count):
        """The switch says how many ports it has."""
        if self.uplink and self.uplink > count:
            raise ValueError(f"SWOS_UPLINK={self.uplink}: the switch has {count} ports")
        if any(p > count for p in self.protect):
            raise ValueError(f"SWOS_PROTECT names port {max(self.protect)}: the switch has {count} ports")
        self.ports = [f"port{i}" for i in range(1, count + 1)]

    def read_config(self):
        try:
            pages = [self.api(p) for p in ("fwd.b", "vlan.b", "link.b", "rstp.b")]
            if plan.layout(pages[2]) is plan.CSS106:
                pages[1:3] = plan.full_vlan(pages[1]), plan.full_link(pages[2])
                pages.append({"mode": [0] * pages[2]["prt"], "grp": [0] * pages[2]["prt"]})    # it has no link aggregation
            else:
                pages.append(self.api("lacp.b"))
            if self.apply_enabled:
                pages += [text(self.api("sys.b")["brd"]), self.api("poe.b") if self.budget else None]
            found = config(*pages[:5], *pages[6:])
        except (AttributeError, LookupError, TypeError, OverflowError, RecursionError) as exc:   # push() must get to its undo
            raise ValueError(f"an answer this backend does not know ({type(exc).__name__}: {exc})") from None
        self._found(len(found.ports))
        self._raw, self._live = plan.Raw(*pages)._replace(closed=self.protect | {self.uplink} - {None}), found
        if self.apply_enabled:   # fit() says it instead: the agent leaves such a port alone until its VLANs change
            self._half = {i: was for i, was in self._half.items() if found.ports[i].odd and self._vlans(found.ports[i]) != was}
            found = found._replace(ports={i: p if i in self._half else p._replace(odd="") for i, p in found.ports.items()})
        return found

    @staticmethod
    def _vlans(port):
        return port.native, port.tagged, port.odd

    def fit(self, want, notes):
        """SwOS finds edge ports by itself and has no BPDU guard: neither is a difference. The bridge priority is on the
        page with the switch's own address, which the agent does not write."""
        if self.apply_enabled:
            notes += [f"port {i}: {p.odd}; left so until its VLANs change" for i, p in self._live.ports.items()
                      if p.odd and i not in self._half]
            if not want.stp:
                notes.append("spanning tree is off in UniFi; left as it is on the switch")
            if want.priority not in (None, 32768):
                notes.append(f"bridge priority {want.priority} is not translated; set it on the switch")
            self._keep_own(self._own & {v["vid"] for v in self._raw.vlan})   # a row somebody took out is not the agent's any more
        # A config without any VLAN says nothing about which ones the controller has.
        self._gone = self._own - want.vlans if re.search(r"(?m)^switch\.vlan\.\d+\.id=", self._cfg) else frozenset()
        bare, asked, ports = [], self._asked_poe(notes), {}
        for i, p in want.ports.items():
            have = self._live.ports[i]
            p = p._replace(edge="auto", guard=False, poe=asked.get(i, have.poe))
            if p.name and len(p.name) > plan.NAME_MAX:
                notes.append(f"port {i}: name cut to {plan.NAME_MAX} characters")
                p = p._replace(name=p.name[:plan.NAME_MAX].rstrip())
            if p.name == plan.default_name(i - 1, self._raw.link):
                p = p._replace(name=None)
            default, receive = (self._raw.fwd[k][i - 1] for k in ("dvid", "vlni"))
            if p.native == 1 == default and have.native is None and receive != ONLY_TAGGED:
                bare.append(i)
                p = p._replace(native=None)
            if not p.enabled:        # the controller's "disabled" also takes the port out of every VLAN
                p = p._replace(native=have.native, tagged=have.tagged - self._gone)
            ports[i] = p
        if bare:
            notes.append(f"ports {bare}: VLAN 1 is their default VLAN on the switch too, without being members of it; left so")
        return want._replace(ports=ports, priority=None)

    def _asked_poe(self, notes):
        """{port: on} for the PoE ports the controller names: poe_modes() takes silence for "auto"."""
        if self._raw.poe is None:
            return {}
        kv = dict(line.split("=", 1) for line in self._cfg.split("\n") if "=" in line)
        out = {}
        for i, mode in backend.poe_modes(kv, [i for i, p in self._live.ports.items()
                                              if p.poe is not None and f"switch.port.{i}.poe" in kv]).items():
            if mode in ("auto", "off"):
                out[i] = mode == "auto"
            else:
                notes.append(f"port {i}: PoE mode {mode} is not translated")
        return out

    # --- PoE ----------------------------------------------------------------------------------------------------
    def poe_ports(self):
        return dict.fromkeys(self._poe, POE_8023AF | POE_8023AT)

    def poe_budget(self):
        return self.budget if self._poe else 0

    def poe_status(self):
        return self._poe

    def power_cycle(self, port):
        if not self.apply_enabled:
            why = "this backend is read-only"
        elif self.first.held:
            why = "the first config is held"
        elif port == self.uplink or port in self.protect:
            why = "it is the uplink, or in SWOS_PROTECT"
        elif self._poe.get(port, {}).get("poe_mode") != "auto":
            why = "its PoE is not on auto"
        else:
            return self._power_cycle(port)
        log.info("power-cycle port %d: not done, %s", port, why)

    def _power_cycle(self, port):
        try:
            self.read_config()
            why = plan.unknown(self._raw)
            page = plan.before("poe.b", self._raw) if not why else None
            if why or page["poe"][port - 1] != POE_AUTO:
                log.info("power-cycle port %d: not done, %s", port, "; ".join(why) or "its PoE is not on auto")
                return
        except polled.ERRORS as exc:
            log.info("power-cycle port %d: not done, %s", port, exc)
            return
        off = {**page, "poe": [POE_OFF if i == port - 1 else mode for i, mode in enumerate(page["poe"])]}
        try:
            self.api.post("poe.b", off)
            time.sleep(POE_PAUSE)
        except polled.ERRORS as exc:
            log.info("power-cycle port %d: %s", port, exc)
        for wait in (0, 2, 10):
            time.sleep(wait)
            try:
                self.api.post("poe.b", page)
                log.info("power-cycle port %d: power off for %d s", port, POE_PAUSE)
                return
            except polled.ERRORS as exc:
                log.info("power-cycle port %d: %s", port, exc)
        log.info("WARNING: port %d may be without PoE; check the switch's web page", port)

    # --- write --------------------------------------------------------------------------------------------------
    def adopt_guard(self, login, url=None):
        return self.first.refusal(login, url, "SWOS_APPLY") if self.apply_enabled else None

    def refused(self, want, live):
        return plan.refusals(want, live, self._raw, self.uplink, self.protect, self._own, self._gone)

    # The VLANs whose row in the switch's table the agent added: only those are ever taken out again.
    def _read_own(self):
        try:
            with open(self._own_file) as fh:
                return frozenset(int(v) for v in json.load(fh)["vlans"])
        except FileNotFoundError:
            return frozenset()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.info("WARNING: %s cannot be read (%s): the VLANs the agent added stay on the switch", self._own_file, exc)
            return frozenset()

    def _keep_own(self, vlans):
        if vlans == self._own:
            return
        self._own = frozenset(vlans)
        try:
            with open(self._own_file + ".tmp", "w") as fh:
                json.dump({"vlans": sorted(self._own)}, fh)
            os.replace(self._own_file + ".tmp", self._own_file)
        except OSError as exc:
            log.info("WARNING: %s cannot be written (%s): after a restart the agent does not know the VLANs it added",
                     self._own_file, exc)

    def _sweep(self):
        """Take out the VLANs the agent added, once the controller no longer has them and no port uses them."""
        raw = self._raw
        vids = plan.unused(raw, self._gone)
        if not vids or plan.unknown(raw) or time.time() - self._sweep_t < polled.REPAIR_EVERY:
            return
        rows, names = plan.without(vids, raw), ", ".join(map(str, sorted(vids)))
        try:
            log.info("translator: VLAN %s is gone from the controller; taking it out of the table of %s", names, self.host)
            log.info("  vlan.b %s", swos.encode(rows))
            self.api.post("vlan.b", rows)
            self.read_config()
            if not plan.unknown(self._raw) and plan.before("vlan.b", self._raw) == rows:
                self._keep_own(self._own - vids)
                log.info("translator: VLAN %s taken out of %s, read back", names, self.host)
                return
            left = "the table reads back differently"
        except polled.ERRORS as exc:
            left = str(exc)
        self._sweep_t = time.time()
        log.info("translator: NOT CONFIRMED on %s (%s); writing the old VLAN table back", self.host, left)
        try:
            self.api.post("vlan.b", plan.before("vlan.b", raw))
        except polled.ERRORS as exc:
            log.info("WARNING: %s did not take its VLAN table back (%s): check its web page", self.host, exc)

    def _unlike(self, want, pages):
        """differs(), and then the pages that do not read back as in `pages`, {page: value}. read_config() leaves out how a port takes
        its VLANs (mode, receive, Force VLAN ID), and a switch may answer a write it did not take with 200."""
        end = time.monotonic() + CONFIRM
        while not (left := self.differs(want, max(end - time.monotonic(), 0.01))):
            left = "; ".join(plan.unknown(self._raw)) or \
                ", ".join(f"{page} reads back differently" for page, value in pages.items() if plan.before(page, self._raw) != value)
            if not left or time.monotonic() >= end:
                break
            time.sleep(2)
        return left

    def push(self, want, live):
        if self.read_only:
            raise AssertionError("the full SwOS backend is read-only")
        raw, sent = self._raw, []
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        ops = plan.operations(want, live, raw)
        moved = {i: self._vlans(self._live.ports[i]) for i in plan.moved(want, live) if i not in raw.closed}
        half, self._half = self._half, {}      # what is read back below is compared page by page
        self._keep_own(self._own | plan.added(want, live, raw))
        log.info("translator: %d writes for %s", len(ops), self.host)
        try:
            for page, value in ops:
                log.info("  %s %s", page, swos.encode(value))
                sent.append(page)
                self.api.post(page, value)
            left = self._unlike(want, {page: value for page, value in ops if page == "fwd.b" or
                                       page == "vlan.b" and raw.layout is plan.CSS106})
        except polled.ERRORS as exc:
            left = f"a write failed: {exc}"
        if not left:
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); writing the old settings back", self.host, left)
        back = plan.restore(sent, want, live, raw)
        for page, value in back:
            try:
                self.api.post(page, value)
            except polled.ERRORS as exc:
                log.info("translator: %s did not take %s back (%s)", self.host, page, exc)
        left = self._unlike(live, dict(back))
        if left:
            log.info("WARNING: the old settings of %s are not confirmed (%s): check its web page", self.host, left)
            self._half = {**moved, **half}
            return None
        self._half = half
        log.info("translator: %s runs its settings from before the change again", self.host)
        return False

    def apply(self, system_cfg):
        result = super().apply(system_cfg)
        if self.apply_enabled:
            return result
        kv = dict(line.split("=", 1) for line in system_cfg.split("\n") if "=" in line)
        # Only ports the controller names: backend.poe_modes() takes silence for "auto".
        asked = backend.poe_modes(kv, [p for p in self._poe if f"switch.port.{p}.poe" in kv])
        differs = [f"port {p} {self._poe[p]['poe_mode']}, wanted {mode}" for p, mode in sorted(asked.items())
                   if mode != self._poe[p]["poe_mode"]]
        if differs and differs != self._poe_said:
            log.info("PoE: not sent, this backend is read-only: %s", "; ".join(differs))
        self._poe_said = differs
        return result

    def _reconcile(self, drift=False):
        result = super()._reconcile(drift)
        if not self.apply_enabled:
            return True   # read-only, nothing is ever sent, whatever the comparison said
        if result is True and not self.first.held:
            self._sweep()
        return result

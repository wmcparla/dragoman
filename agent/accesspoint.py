"""An access point in the inform (docs/accesspoint.md): the tables a UniFi access point sends
in place of a switch's, made from what a backend read. Nothing in here knows which access point it is.

A UniFi access point lists its clients inside its SSIDs (vap_table[].sta_table), and the controller takes an SSID only with
the id of one of its own WLANs, which its config names (aaa.N.id, aaa.N.ssid). So the clients show once the controller has a
WLAN of the same name. Field names are from unifi-emu (MIT) and openUF (GPL-3.0); see NOTICE.
"""

import logging
import re
from typing import NamedTuple, Optional

import capabilities

log = logging.getLogger("dragoman.ap")


class Radio(NamedTuple):
    """One radio. None is a reading the access point does not give: it is left out of the inform, not made up."""
    name: str
    band: str                       # "ng" (2.4 GHz) or "na" (5 GHz)
    up: bool
    channel: int
    width: int                      # MHz
    power: Optional[int]            # dBm, now
    min_power: Optional[int]
    max_power: Optional[int]
    nss: int
    gain: Optional[int]             # dBi
    noise: Optional[int]            # dBm on its channel
    busy: Optional[int]             # % of the time the channel is in use, by anyone
    busy_tx: Optional[int]          # ... by this radio
    busy_rx: Optional[int]
    generation: str                 # the newest it speaks: "g", "a", "n", "ac", "ax"
    tx_packets: Optional[int]
    tx_retries: Optional[int]
    tx_dropped: Optional[int]
    rx_packets: Optional[int]


class Vap(NamedTuple):
    """One SSID on one radio."""
    radio: str
    ssid: str
    bssid: str


class Station(NamedTuple):
    """One client. tx is towards the client, as UniFi counts."""
    mac: str
    radio: str
    ssid: str
    ip: str
    hostname: str
    vlan: Optional[int]
    signal: Optional[int]           # dBm
    snr: Optional[int]              # dB
    uptime: Optional[int]           # seconds
    rx_bytes: Optional[int]
    tx_bytes: Optional[int]
    rx_packets: Optional[int]
    tx_packets: Optional[int]
    tx_retries: Optional[int]
    tx_rate: Optional[int]          # kbit/s
    mcs: Optional[int]
    nss: int
    generation: str


class Air(NamedTuple):
    radios: list
    vaps: list
    stations: list


# --- link rates -----------------------------------------------------------------------------------------------------

BITS = (.5, 1, 1.5, 2, 3, 4, 4.5, 5, 6, 20 / 3, 7.5, 25 / 3)     # per subcarrier and symbol, by MCS
CARRIERS = {20: 52, 40: 108, 80: 234, 160: 468}
CARRIERS_AX = {20: 234, 40: 468, 80: 980, 160: 1960}
LIMITS = {"n": (40, 7), "ac": (160, 9), "ax": (160, 11)}          # widest channel, highest MCS


def kbps(generation, width, mcs, nss):
    """The link rate of an MCS index on a channel of `width` MHz, with the long guard interval; None when that generation
    has no such rate."""
    if generation not in LIMITS or mcs is None or mcs > LIMITS[generation][1]:
        return None
    width = min(width, LIMITS[generation][0])
    carriers, symbol = (CARRIERS_AX, 13.6) if generation == "ax" else (CARRIERS, 4)
    return int(carriers[width] * BITS[mcs] * nss * 1000 / symbol)


# --- counters -------------------------------------------------------------------------------------------------------

class Counters:
    """32-bit counters made to go on where they wrap: at 1 Gbit/s one does in 34 seconds."""

    def __init__(self):
        self.last = {}    # name -> (raw value, total, the access point's uptime)

    def total(self, name, raw, uptime):
        if raw is None:
            return None
        before, total, up = self.last.get(name, (None, 0, 0))
        if before is None or uptime < up:       # the first reading, or a restart
            total = raw
        else:
            total += (raw - before) % (1 << 32)
        self.last[name] = (raw, total, uptime)
        return total


# --- WiFi Experience ------------------------------------------------------------------------------------------------

RATE_STEPS = ((6000, 10), (12000, 25), (18000, 50), (24000, 70), (36000, 75), (54000, 80), (100000, 85), (200000, 90),
              (400000, 95))


class Experience:
    """UniFi's client score, 0 to 100, which the access point works out and the controller only stores: the lowest of what
    the signal, the link rate and the latest retries are worth. The formula is the UniFi firmware's, as
    openUF found it (NOTICE); its terms for TCP loss and latency need a look into the traffic and are left out."""

    def __init__(self):
        self.last = {}    # MAC -> (packets, retries, % of retries before that)

    def _share(self, s, before):
        """The share of retries since the packets last moved: an access point may refresh the two at different times."""
        packets, retries = s.tx_packets or 0, s.tx_retries or 0
        old_packets, old_retries, share = before.get(s.mac, (packets, retries, 0))
        sent, again = packets - old_packets, retries - old_retries
        if sent < 0 or again < 0:                 # it came back: its counters started again
            share = 0
        elif sent == 0:
            packets, retries = old_packets, old_retries
        else:
            share = 100 * again // (sent + again)
        self.last[s.mac] = packets, retries, share
        return share

    def scores(self, stations):
        out, before, self.last = {}, self.last, {}
        for s in stations:
            share = self._share(s, before)
            if s.snr is None:
                continue
            signal = min(s.snr + 75, 100) if s.snr >= 15 else 5 * s.snr + 15 if s.snr >= 5 else 0
            speed = next((score for top, score in RATE_STEPS if s.tx_rate and s.tx_rate <= top), 100)
            retries = 100 - (100 * share - 2500) // 75 if share > 25 else 100
            out[s.mac] = min(signal, speed, retries)
        return out


def mean(scores, stations):
    """The score of a group of clients; -1 without one, as a UniFi access point says it."""
    found = [scores[s.mac] for s in stations if s.mac in scores]
    return sum(found) // len(found) if found else -1


# --- the inform's tables --------------------------------------------------------------------------------------------

def known(**fields):
    return {k: v for k, v in fields.items() if v is not None}


def usage(r):
    if r.busy is None:
        return {}
    if None in (r.busy_tx, r.busy_rx):
        return {"cu_total": r.busy}
    return {"cu_total": r.busy, "cu_self_tx": r.busy_tx, "cu_self_rx": r.busy_rx,
            "cu_interf": max(0, r.busy - r.busy_tx - r.busy_rx)}


def tries(packets, retries, dropped=None):
    """What the controller works its share of retries out from."""
    if packets is None or retries is None:
        return {}
    return {"wifi_tx_attempts": packets + retries, "wifi_tx_dropped": dropped or 0}


MIMO = {1: 0x8, 2: 0x10, 3: 0x20, 4: 0x4000000}     # radio_caps: the UI's MIMO column


def radio_table(air, scores=None):
    def experience(r):
        return {} if scores is None else {"satisfaction": mean(scores, [s for s in air.stations if s.radio == r.name])}
    return [{"name": r.name, "radio": r.band, "channel": r.channel, "ht": str(r.width), "nss": r.nss,
             "radio_caps": MIMO.get(r.nss, 0), "radio_caps2": 0, "builtin_antenna": True,
             "is_11ac": r.generation in ("ac", "ax"), "is_11ax": r.generation == "ax", "is_11be": False,
             "has_dfs": r.band == "na", "has_ht160": False,
             **known(tx_power=r.power, min_txpower=r.min_power, max_txpower=r.max_power, antenna_gain=r.gain,
                     builtin_ant_gain=r.gain),
             # The controller's history takes a radio's channel use and experience from here only.
             **({"athstats": {**usage(r), **experience(r)}} if usage(r) or scores is not None else {})} for r in air.radios]


def radio_stats(air):
    out = []
    for r in air.radios:
        tried = tries(r.tx_packets, r.tx_retries, r.tx_dropped)
        out.append({"name": r.name, "radio": r.band, "channel": r.channel, "state": "RUN" if r.up else "INIT",
                    "num_sta": sum(s.radio == r.name for s in air.stations), **usage(r),
                    **known(tx_power=r.power, noise=r.noise, tx_packets=r.tx_packets, tx_retries=r.tx_retries,
                            tx_dropped=r.tx_dropped, rx_packets=r.rx_packets), **tried,
                    **({"tx_retries_pct": 100 * r.tx_retries // sum(tried.values())} if any(tried.values()) else {})})
    return out


def station(s, r, ap_mac, scores):
    return {"mac": s.mac, "ap_mac": ap_mac, "active": True, "authorized": True, "radio": r.band, "channel": r.channel,
            "radio_proto": s.generation, "nss": s.nss,
            **{f"is_11{g}": s.generation == g for g in ("n", "ac", "ax", "be")}, **tries(s.tx_packets, s.tx_retries),
            # UniFi's rssi is the distance to the noise, not the signal.
            **known(ip=s.ip or None, hostname=s.hostname or None, vlan=s.vlan, signal=s.signal, rssi=s.snr, noise=r.noise,
                    uptime=s.uptime, rx_bytes=s.rx_bytes, tx_bytes=s.tx_bytes, rx_packets=s.rx_packets,
                    tx_packets=s.tx_packets, tx_retries=s.tx_retries, tx_rate=s.tx_rate, tx_mcs=s.mcs,
                    satisfaction=scores.get(s.mac), satisfaction_now=scores.get(s.mac))}


def vap_table(air, ids, ap_mac, scores=None):
    """The SSIDs the controller has a WLAN for, with their clients. It drops any other, with an error in its log."""
    scores = scores or {}
    out, radios = [], {r.name: r for r in air.radios}
    for v in air.vaps:
        r = radios.get(v.radio)
        if v.ssid not in ids or not r:
            continue
        clients = [s for s in air.stations if (s.radio, s.ssid) == (v.radio, v.ssid)]
        signals = [s.signal for s in clients if s.signal is not None]
        sums = {k: sum(getattr(s, k) or 0 for s in clients)
                for k in ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets", "tx_retries")}
        out.append({"id": ids[v.ssid], "essid": v.ssid, "bssid": v.bssid, "name": f"{v.radio}ap{len(out)}",
                    "radio": r.band, "radio_name": r.name, "channel": r.channel, "usage": "user", "up": r.up,
                    "state": "RUN" if r.up else "INIT", "num_sta": len(clients), **usage(r), **known(tx_power=r.power),
                    **sums, **tries(sums["tx_packets"], sums["tx_retries"]), "satisfaction": mean(scores, clients),
                    **({"avg_client_signal": sum(signals) // len(signals)} if signals else {}),
                    "sta_table": [station(s, r, ap_mac, scores) for s in clients]})
    return out


def wlan_ids(system_cfg):
    """{SSID: the controller's id of that WLAN} from its config."""
    found = {}
    for line in system_cfg.split("\n"):   # not splitlines(): a WLAN name can hold other characters it takes for a line's end
        key, sep, value = line.partition("=")
        part = key.strip().split(".")
        if sep and len(part) == 3 and part[0] == "aaa" and part[2] in ("id", "ssid"):
            found.setdefault(part[1], {})[part[2]] = value.strip()
    return {w["ssid"]: w["id"] for w in found.values() if w.get("ssid") and w.get("id")}


def missing(air, ids):
    return sorted({v.ssid for v in air.vaps} - set(ids))


# --- the backend's side ---------------------------------------------------------------------------------------------

# What an access point's inform takes over from the agent's, by name: a field the agent gives switches later stays theirs.
FIELDS = frozenset("""
    mac serial model model_display version hostname ip netmask gateway_ip inform_url default state discovery_response
    cfgversion cfgversion_effective cfgversion_saved commit_errors bootrom_version kernel_version architecture board_rev
    manufacturer_id required_version reboot_duration upgrade_duration sysid anon_id hash_id boot bootid guest_token guest_kicks
    ble_caps ever_crash tm_ready selfrun_beacon ssh_session_table last_error_conns connect_request_ip connect_request_port
    uptime uptime_str time time_ms timestamp inform_min_interval uplink isolated internet has_eth1 locating port_table
    lldp_table sys_stats system-stats fw_caps fw2_caps hw_caps""".split())
COUNTERS = ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets", "rx_errors", "tx_errors", "rx_dropped", "tx_dropped")
PORT_FIELDS = frozenset(("port_idx", "name", "enable", "up", "speed", "media", "full_duplex", "autoneg", "speed_caps", "is_uplink",
                         "rx_bytes-r", "tx_bytes-r", "bytes-r", "port_poe", "poe_caps", *COUNTERS))
# What the agent keeps of the controller's config: the WLANs' names and ids, and the site's device login.
KEPT = re.compile(r"aaa\.\d+\.(?:id|ssid)|users\..+|sshd\.auth\.passwd")


class AccessPoint:
    """Makes a polled backend an access point. Its read_state() also calls heard(), and sets the access point's own `name`, `ip`,
    `netmask` and `gateway`. It is shown, never changed: the controller's config is only read for its WLANs' ids."""
    air = Air([], [], [])
    name = ip = netmask = gateway = ""
    ids, _named = None, None       # ids: None until a controller's config came
    scores = {}

    def heard(self, air):
        """A new reading of the radios and their clients."""
        if "_experience" not in vars(self):
            self._experience = Experience()
        self.air, self.scores = air, self._experience.scores(air.stations)
        self._name_missing()

    def apply(self, system_cfg):
        self.ids = wlan_ids(system_cfg)
        self._name_missing()
        return True

    def _name_missing(self):
        if self.ids is None:
            return
        gone = missing(self.air, self.ids)
        if gone and gone != self._named:
            log.info("the controller has no WLAN named %s: its clients are not shown until it has (%s)",
                     ", ".join(repr(s) for s in gone), self.docs)
        self._named = gone

    def adopted(self):
        self.ids, self._named = None, None     # and no first push to hold back

    forgotten = adopted

    def capabilities(self):
        return {"fw_caps": capabilities.bits(self.features)["fw_caps"], "fw2_caps": 0, "hw_caps": 0}

    def reboot(self, reply):
        log.info("restart requested: this backend only shows the access point")
        return False

    def keep(self, system_cfg):
        """Without the Wi-Fi passwords. By name, as FIELDS: a secret the controller adds later is not kept either."""
        return "".join(line + "\n" for line in system_cfg.split("\n") if KEPT.fullmatch(line.partition("=")[0].strip()))

    def inform(self, body):
        body = {k: v for k, v in body.items() if k in FIELDS}
        body["port_table"] = [{k: v for k, v in p.items() if k in PORT_FIELDS} for p in body["port_table"]]
        if self.ip:
            body.update(hostname=self.name, ip=self.ip, netmask=self.netmask, gateway_ip=self.gateway,
                        connect_request_ip=self.ip)
        wire = next((p for p in body["port_table"] if p.get("is_uplink")), {})
        body.update(
            if_table=[{"name": "eth0", "mac": body["mac"], "ip": body["ip"], "netmask": body.get("netmask", ""),
                       "num_port": len(body["port_table"]),
                       **{k: wire[k] for k in ("up", "speed", "full_duplex", *COUNTERS) if k in wire}}],
            radio_table=radio_table(self.air, self.scores), radio_table_stats=radio_stats(self.air),
            vap_table=vap_table(self.air, self.ids or {}, body["mac"], self.scores),
            satisfaction=mean(self.scores, self.air.stations))
        return body

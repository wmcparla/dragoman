"""EnGenius Private Cloud (EPC) read-only access point backend (docs/engenius.md).

Reads AP state, SSIDs, channel utilization and connected clients from an EPC controller's REST API (/api/v1) and
reports one AP to UniFi through accesspoint.AccessPoint. Read-only: it never pushes configuration back to EPC.

EPC 1.8.8 authenticates via GET /api/v1/user/auth with email, password and time-zone HTTP headers, returning a
Bearer id_token. Org/HV/network IDs are discovered automatically from /user/orgs and /orgs/{orgId}/hvs.
"""

import json
import logging
import os
import ssl
import urllib.error
import urllib.request

import accesspoint
from accesspoint import Air, Radio, Station, Vap
import polled
import portcfg

log = logging.getLogger("dragoman.engenius")

READ_EVERY = 30
ACTIVE_WINDOW_S = 300
BAND_MAP = {
    "2_4G": ("wifi0", "ng"),
    "2.4GHz": ("wifi0", "ng"),
    "5G": ("wifi1", "na"),
    "5GHz": ("wifi1", "na"),
}
CLIENT_BAND_MAP = {
    "2.4GHz": "wifi0",
    "2_4G": "wifi0",
    "5GHz": "wifi1",
    "5G": "wifi1",
}


def _norm_mac(mac):
    return (mac or "").strip().lower()


def _parse_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_float_int(value, default=None):
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _derive_bssid(ap_mac, radio_idx, vap_idx):
    """Derive a deterministic local BSSID when EPC omits per-VAP BSSIDs."""
    parts = _norm_mac(ap_mac).split(":")
    if len(parts) != 6:
        return ap_mac
    try:
        octets = [int(p, 16) for p in parts]
    except ValueError:
        return ap_mac
    octets[0] = (octets[0] | 0x02) & 0xFE
    octets[5] = (octets[5] + radio_idx * 16 + vap_idx) & 0xFF
    return ":".join(f"{o:02x}" for o in octets)


def guess_nss(model):
    """Spatial stream count for common EnGenius FIT APs when EPC does not report it."""
    m = (model or "").upper()
    if any(tag in m for tag in ("EWS377", "ECW230", "ECW336")):
        return 4
    return 2


def parse_port_rows(ap):
    """Map information.port_status into UniFi port_table rows."""
    info = ap.get("information") or {}
    statuses = info.get("port_status") or []
    rows = []
    for entry in statuses:
        idx = _parse_int(entry.get("port"), len(rows) + 1)
        raw = str(entry.get("link_status") or "")
        parts = [p.strip().lower() for p in raw.split(",")]
        up = bool(parts and parts[0] == "up")
        speed = _parse_int(parts[1], 1000 if up else 0) if len(parts) > 1 else (1000 if up else 0)
        full_duplex = (parts[2] == "full") if len(parts) > 2 else True
        rows.append(polled.row(idx, f"eth{idx - 1}", up, speed, sfp=False, full_duplex=full_duplex))
    if not rows:
        rows.append(polled.row(1, "eth0", info.get("status") == "online", 1000, sfp=False, full_duplex=True))
    rows[0]["is_uplink"] = True
    return rows


def latest_chan_util(cu_payload):
    """Return the most recent non-empty chan_util dict from EPC channel-utilization response."""
    if not isinstance(cu_payload, dict):
        return {}
    details = cu_payload.get("details") or []
    for entry in reversed(details):
        util = entry.get("chan_util")
        if isinstance(util, dict) and util:
            return util
    return {}


def parse_radios(ap, chan_util=None):
    """Build accesspoint.Radio entries for 2.4 GHz and 5 GHz radios."""
    info = ap.get("information") or {}
    live_channels = info.get("channel") or {}
    gains = (ap.get("wifi_planner") or {}).get("antenna_gain") or {}
    chan_util = chan_util or {}
    nss = guess_nss(ap.get("model"))
    out = []
    for r in ap.get("radios") or []:
        rtype = r.get("type")
        if rtype not in BAND_MAP:
            continue
        name, band = BAND_MAP[rtype]
        channel = _parse_int(live_channels.get(rtype))
        if channel is None or channel == 0:
            channel = _parse_int(r.get("channel"), 0)
        width = _parse_int(r.get("ht_mode"), 20 if band == "ng" else 80)
        power = _parse_int(r.get("tx_power"))
        gain = _parse_float_int(gains.get(rtype))
        generation = "ac" if band == "na" else "n"
        if r.get("is_80211ax_disable") is not True:
            generation = "ax"
        busy = _parse_int(chan_util.get(str(channel))) if channel else None
        out.append(Radio(
            name=name,
            band=band,
            up=bool(r.get("is_enable", True)) and info.get("status") == "online",
            channel=channel,
            width=width,
            power=power,
            min_power=None,
            max_power=None,
            nss=nss,
            gain=gain,
            noise=None,
            busy=busy,
            busy_tx=None,
            busy_rx=None,
            generation=generation,
            tx_packets=None,
            tx_retries=None,
            tx_dropped=None,
            rx_packets=None,
        ))
    return out


def parse_vaps(ap, network, radios=None):
    """Build accesspoint.Vap entries for SSIDs enabled on this AP's radios."""
    ap_mac = _norm_mac(ap.get("mac"))
    active_radios = {r.name: r for r in (radios if radios is not None else parse_radios(ap))}
    ssids = (network or {}).get("ssids") or []
    out = []
    for idx, s in enumerate(ssids):
        if not s.get("is_enable", True):
            continue
        ssid_name = s.get("ssid_name")
        if not ssid_name:
            continue
        for st in s.get("ssid_types") or []:
            if not st.get("is_enable", True):
                continue
            mapped = BAND_MAP.get(st.get("type"))
            if not mapped:
                continue
            rname = mapped[0]
            if rname not in active_radios:
                continue
            ridx = 0 if rname == "wifi0" else 1
            out.append(Vap(radio=rname, ssid=ssid_name, bssid=_derive_bssid(ap_mac, ridx, idx)))
    return out


def parse_stations(clients_payload, ap_last_seen=None, active_window_s=ACTIVE_WINDOW_S, default_nss=2):
    """Map EPC /devices/aps/{id}/clients JSON to active accesspoint.Station entries."""
    clients = (clients_payload or {}).get("clients") if isinstance(clients_payload, dict) else clients_payload
    if not isinstance(clients, list):
        return []
    out = []
    for cl in clients:
        mac = _norm_mac(cl.get("mac"))
        if not mac:
            continue
        last_seen = _parse_int(cl.get("last_seen"))
        if ap_last_seen is not None and last_seen is not None and active_window_s is not None:
            if (ap_last_seen - last_seen) > active_window_s * 1000:
                continue
        radio = CLIENT_BAND_MAP.get(cl.get("band"))
        ssid = cl.get("ssid_name") or ""
        if not radio or not ssid:
            continue
        rate_mbps = _parse_int(cl.get("rate"))
        tx_rate = rate_mbps * 1000 if rate_mbps is not None else None
        # From the AP's perspective, client download is TX and client upload is RX.
        tx_bytes = _parse_int(cl.get("download"))
        rx_bytes = _parse_int(cl.get("upload"))
        generation = "ax" if (rate_mbps or 0) > 867 else ("ac" if radio == "wifi1" else "n")
        out.append(Station(
            mac=mac,
            radio=radio,
            ssid=ssid,
            ip=(cl.get("ip") or "").strip(),
            hostname=(cl.get("device_name") or "").strip(),
            vlan=None,
            signal=_parse_int(cl.get("rssi")),
            snr=_parse_int(cl.get("snr")),
            uptime=None,
            rx_bytes=rx_bytes,
            tx_bytes=tx_bytes,
            rx_packets=None,
            tx_packets=None,
            tx_retries=None,
            tx_rate=tx_rate,
            mcs=None,
            nss=default_nss,
            generation=generation,
        ))
    return out


class EpcClient:
    """Minimal REST client for EnGenius Private Cloud (EPC) /api/v1."""

    def __init__(self, url, email, password, time_zone="America/Los_Angeles", verify_tls=True, timeout=15):
        self.base = url.rstrip("/")
        self.email = email
        self.password = password
        self.time_zone = time_zone
        self.timeout = timeout
        self.token = None
        if verify_tls:
            self.ctx = ssl.create_default_context()
        else:
            self.ctx = ssl._create_unverified_context()

    def login(self):
        url = f"{self.base}/api/v1/user/auth"
        req = urllib.request.Request(url, headers={
            "email": self.email,
            "password": self.password,
            "time-zone": self.time_zone,
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode())
        msg = data.get("message") if isinstance(data, dict) else None
        token = msg.get("id_token") if isinstance(msg, dict) else None
        if not token:
            raise ValueError("EPC login succeeded but no id_token returned")
        self.token = token

    def get(self, path, _retry=True):
        if not self.token:
            self.login()
        url = f"{self.base}/api/v1{path}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and _retry:
                self.login()
                return self.get(path, _retry=False)
            raise

    def discover_hvs(self):
        """Return list of (org_id, hv_id, hv_name) for hierarchy views that contain at least one network."""
        orgs = self.get("/user/orgs")
        if isinstance(orgs, dict):
            orgs = orgs.get("message") or orgs.get("data") or []
        found = []
        for org in orgs:
            org_id = org.get("id") or org.get("_id")
            if not org_id:
                continue
            hvs = self.get(f"/orgs/{org_id}/hvs")
            if isinstance(hvs, dict):
                hvs = hvs.get("message") or hvs.get("data") or []
            for hv in hvs:
                if hv.get("networks"):
                    found.append((org_id, hv.get("id") or hv.get("_id"), hv.get("name") or ""))
        return found

    def list_aps(self, org_id, hv_id):
        """Fetch (aps, networks) for one hierarchy view."""
        data = self.get(f"/orgs/{org_id}/hvs/{hv_id}/devices/aps")
        return data.get("aps") or [], data.get("networks") or []

    def ap_clients(self, org_id, hv_id, net_id, dev_id):
        return self.get(f"/orgs/{org_id}/hvs/{hv_id}/networks/{net_id}/devices/aps/{dev_id}/clients")

    def ap_channel_util(self, org_id, hv_id, net_id, dev_id):
        return self.get(f"/orgs/{org_id}/hvs/{hv_id}/networks/{net_id}/devices/aps/{dev_id}/channel-utilization")

    def inventory(self, active_window_s=ACTIVE_WINDOW_S):
        """Return a summary list of all APs with their SSIDs and active connected clients."""
        results = []
        for org_id, hv_id, hv_name in self.discover_hvs():
            aps, networks = self.list_aps(org_id, hv_id)
            nets_by_id = {n["id"]: n for n in networks if "id" in n}
            for ap in aps:
                net_id = ap.get("network_id")
                net = nets_by_id.get(net_id, {})
                clients = self.ap_clients(org_id, hv_id, net_id, ap["id"])
                info = ap.get("information") or {}
                radios = parse_radios(ap)
                vaps = parse_vaps(ap, net, radios)
                stations = parse_stations(clients, info.get("last_seen"), active_window_s, guess_nss(ap.get("model")))
                results.append({
                    "id": ap["id"],
                    "name": ap.get("name") or ap["id"],
                    "model": ap.get("model") or "",
                    "mac": _norm_mac(ap.get("mac")),
                    "ip": (info.get("lan") or {}).get("ip") or "",
                    "status": info.get("status") or "",
                    "reported_client_count": info.get("client_count"),
                    "hv": hv_name,
                    "network": net.get("name") or ap.get("network_name") or "",
                    "ssids": sorted({v.ssid for v in vaps}),
                    "radios": radios,
                    "clients": stations,
                })
        return results


def _select_ap(aps, target_mac=None, target_id=None, target_name=None):
    if target_mac:
        want = _norm_mac(target_mac)
        for ap in aps:
            if _norm_mac(ap.get("mac")) == want:
                return ap
    if target_id:
        for ap in aps:
            if ap.get("id") == target_id:
                return ap
    if target_name:
        want = target_name.strip().lower()
        for ap in aps:
            if (ap.get("name") or "").strip().lower() == want:
                return ap
    if not (target_mac or target_id or target_name) and len(aps) == 1:
        return aps[0]
    return None


def uplink_lldp(uplink_mac, uplink_port=None):
    """Build an optional single lldp_table entry for UniFi topology placement."""
    if not uplink_mac:
        return []
    port_text = f"Port {uplink_port}" if uplink_port else ""
    return [{
        "chassis_id": _norm_mac(uplink_mac).upper(),
        "is_wired": True,
        "local_port_idx": 1,
        "local_port_name": "eth0",
        "port_id": port_text,
        "port_descr": port_text,
    }]


class EnGeniusBackend(accesspoint.AccessPoint, polled.PolledBackend):
    label = "engenius"
    docs = "docs/engenius.md"
    read_only = True
    read_every = READ_EVERY
    features = frozenset()

    def __init__(self, state_dir, mac=""):
        url = os.environ["EPC_URL"]
        email = os.environ["EPC_EMAIL"]
        password = os.environ["EPC_PASSWORD"]
        tz = os.environ.get("EPC_TIMEZONE", "America/Los_Angeles")
        verify_tls = os.environ.get("EPC_TLS_VERIFY", "1") == "1"
        self.active_window_s = int(os.environ.get("EPC_ACTIVE_WINDOW", str(ACTIVE_WINDOW_S)))
        self.target_mac = os.environ.get("EPC_AP_MAC", "")
        self.target_id = os.environ.get("EPC_AP_ID", "")
        self.target_name = os.environ.get("EPC_AP_NAME", "")
        self.uplink_mac = os.environ.get("EPC_UPLINK_MAC", "")
        self.uplink_port = _parse_int(os.environ.get("EPC_UPLINK_PORT"))
        self.client = EpcClient(url, email, password, time_zone=tz, verify_tls=verify_tls)
        self._org_id = self._hv_id = self._net_id = self._dev_id = None
        super().__init__(state_dir, mac, url, [1], uplink=1, apply=False, repin=False, repin_var="")

    def _locate(self):
        if self._org_id and self._hv_id and self._dev_id:
            return
        for org_id, hv_id, _ in self.client.discover_hvs():
            aps, _ = self.client.list_aps(org_id, hv_id)
            ap = _select_ap(aps, self.target_mac, self.target_id, self.target_name)
            if ap:
                self._org_id = org_id
                self._hv_id = hv_id
                self._net_id = ap.get("network_id")
                self._dev_id = ap["id"]
                return
        names = [f"EPC_AP_MAC={self.target_mac}" if self.target_mac else "",
                 f"EPC_AP_ID={self.target_id}" if self.target_id else "",
                 f"EPC_AP_NAME={self.target_name}" if self.target_name else ""]
        wanted = ", ".join(n for n in names if n) or "(none set; multiple APs found)"
        raise ValueError(f"EPC AP not found for {wanted}")

    def read_state(self):
        self._locate()
        aps, networks = self.client.list_aps(self._org_id, self._hv_id)
        ap = _select_ap(aps, target_id=self._dev_id)
        if not ap:
            self._dev_id = None
            raise ValueError("EPC AP disappeared from controller inventory")
        net = next((n for n in networks if n.get("id") == ap.get("network_id")), {})
        clients = self.client.ap_clients(self._org_id, self._hv_id, self._net_id, self._dev_id)
        cu_entry = {}
        try:
            cu_entry = latest_chan_util(self.client.ap_channel_util(self._org_id, self._hv_id, self._net_id, self._dev_id))
        except (OSError, ValueError, TimeoutError) as exc:
            log.info("engenius: channel utilization unavailable (%s)", exc)

        info = ap.get("information") or {}
        lan = info.get("lan") or {}
        self.name = ap.get("name") or self._dev_id
        self.ip = lan.get("ip") or ""
        self.netmask = lan.get("mask") or ""
        self.gateway = lan.get("gateway") or ""

        radios = parse_radios(ap, cu_entry)
        vaps = parse_vaps(ap, net, radios)
        stations = parse_stations(clients, info.get("last_seen"), self.active_window_s, guess_nss(ap.get("model")))
        self.heard(Air(radios, vaps, stations))

        sys_info = {}
        if info.get("uptime") is not None:
            sys_info["uptime"] = int(info["uptime"])
        if info.get("cpu_loading") is not None:
            sys_info["cpu"] = int(info["cpu_loading"])
        return parse_port_rows(ap), sys_info, uplink_lldp(self.uplink_mac, self.uplink_port), {}

    def read_config(self):
        return portcfg.Config(ports={}, priority=None)

    def push(self, want, live):
        return False

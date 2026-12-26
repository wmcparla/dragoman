"""Read-only backend for one access point of a Cisco Mobility Express (docs/mobilityexpress.md).

A Mobility Express is a wireless controller that runs on one of its own access points. UniFi knows no such thing, only
access points, so one agent shows one of them, and reads it over the SSH command line of the Mobility Express. It sends
`show` commands and nothing else: Cli.allowed is the whole list.
"""

import asyncio
import functools
import logging
import os
import re
import time

import asyncssh

import accesspoint
import clishell
import polled
from accesspoint import Air, Radio, Station, Vap
from clishell import CliBackend, CliError

log = logging.getLogger("dragoman.mobilityexpress")

READ_EVERY = 30        # seconds: the access points send their Mobility Express new figures no more often
SSID_EVERY = 600       # seconds between readings of the SSIDs' names
LOGIN_PAUSE = 900      # seconds without a login after a refused one: repeats lock the account
MAC = r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}"
BANDS = (("802.11b", "802.11-abgn"), ("802.11a",))   # by slot; a radio that does both bands has a name of its own
GONE = "AP name is invalid"


class LoginRefused(CliError):
    """The Mobility Express does not take the login."""


class Cli(clishell.Cli):
    allowed = re.compile(
        r"config paging disable"                       # for this session only
        r"|show client summary|show client detail " + MAC +
        r"|show wlan [0-9]{1,3}"
        r"|show ap (?:config general|stats ethernet|stats system|(?:config|auto-rf|stats|wlan) 802\.11(?:a|b|-abgn))"
        r" [A-Za-z0-9_.-]{1,32}")
    prompt = re.compile(r"^\((.+)\) (>)\s*\Z", re.M)
    pager = re.compile(r"--More-- or \(q\)uit")
    refused = re.compile(r"^(?:Incorrect (?:usage|input)|Cisco AP name is invalid|AP does not have the|Invalid client MAC)", re.M)
    no_pager = "config paging disable"

    def __init__(self, proc, enable_password="", login=("", ""), **more):
        super().__init__(proc, enable_password, **more)
        self.login = login

    async def start(self):
        """The login is asked for in the session: SSH itself lets anyone in."""
        try:
            for asked, answer in zip((r"User:\s*\Z", r"Password:\s*\Z"), self.login):
                await self._until(re.compile(asked).search)
                self.proc.stdin.write(answer + "\n")
        except ConnectionError:
            if "maximum number of connections" in self.buf:
                raise ConnectionError("the Mobility Express has no free session: it takes five") from None
            raise
        hit, _ = await self._until(lambda t: self._prompt(t) or re.search(r"User:\s*\Z", t))
        if hit.re is not self.prompt:
            raise LoginRefused("login refused (MOBILITYEXPRESS_USER, MOBILITYEXPRESS_PW)")
        self.host = hit[1].strip()
        await self.run(self.no_pager)


# --- parsing --------------------------------------------------------------------------------------------------------

def fields(text):
    """{label: value} of the `Label....... value` lines; the first of a repeated label."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"\s*([^.\s].*?)[ :]*\.{2,} *(.*?)\s*$", line)
        if m:
            out.setdefault(m[1], m[2])
    return out


def number(value):
    """The whole number a value starts with ("-49 dBm", "13 %"), or None."""
    m = re.match(r"-?\d+", value or "")
    return int(m[0]) if m else None


def seconds(value):
    m = re.match(r"(\d+) days?, +(\d+) h +(\d+) m +(\d+) s", value or "")
    return ((int(m[1]) * 24 + int(m[2])) * 60 + int(m[3])) * 60 + int(m[4]) if m else None


def generation(name):
    """"ac" of "802.11ac(5 GHz)" and of "RADIO_TYPE_80211ac-5"."""
    m = re.search(r"802\.?11(ax|ac|n|g|b|a)", name)
    return m[1] if m else "g"


def clients(text, ap):
    """{MAC: (slot, 802.11 generation)} of the clients on one access point, from the list of all."""
    rule = next((line for line in text.splitlines() if re.match(r"-{17} -", line)), "")
    edges = [m.span() for m in re.finditer("-+", rule)]
    out = {}
    for line in text.splitlines():
        if len(edges) > 6 and re.match(MAC, line):
            mac, name, slot, status, _, _, protocol = (line[a:b].strip() for a, b in edges[:7])
            if name == ap[:edges[1][1] - edges[1][0]] and status == "Associated" and slot.isdigit():
                out[mac] = (int(slot), generation(protocol))
    return out


def radio(slot, config, rf, stats):
    """One radio from its `show ap config`, `show ap auto-rf` and `show ap stats`."""
    c = fields(config[max(config.find("Attributes for Slot"), 0):])      # the access point's own settings come first
    f, s = fields(rf), fields(stats)
    channel = number(c.get("Current Channel"))
    if channel is None:
        raise CliError(f"slot {slot}: no channel in the radio's settings")
    levels = [v for v in (number(c.get(f"Tx Power Level {n}")) for n in range(1, 9)) if v is not None]
    noise = re.search(rf"^ +Channel +{channel}\.+ +(-\d+) dBm *$", rf.partition("Noise Information")[2]
                      .partition("Interference Information")[0], re.M)
    gain = number(c.get("Internal Antenna Gain (in .5 dBi units)"))
    return Radio(
        f"wifi{slot}", "ng" if channel <= 14 else "na", c.get("Operation State") == "UP", channel,
        number(c.get("Channel Width")) or 20,
        number(c.get(f"Tx Power Level {number(c.get('Current Tx Power Level'))}")),
        min(levels, default=None), max(levels, default=None),
        sum(c.get(f"MCS {n}") == "SUPPORTED" for n in (0, 8, 16, 24)) or 1,
        None if gain is None else gain // 2, int(noise[1]) if noise else None,
        number(f.get("Channel Utilization")), number(f.get("Transmit Utilization")), number(f.get("Receive Utilization")),
        generation(c.get("Radio Type", "")),
        number(s.get("TxDataFrameCount")), number(s.get("RetryCount")), number(s.get("TxFramesDropped")),
        number(s.get("RxDataFrameCount")))


def rate(value, gen):
    """(MCS index, streams, kbit/s) of a client's "Current Rate": "m9 ss2", or Mbit/s for the rates before 802.11n."""
    m = re.match(r"m(\d+)(?: ss(\d))?", value)
    if m:
        mcs, nss = int(m[1]), int(m[2] or 1)
        return (mcs % 8, mcs // 8 + 1, None) if gen == "n" else (mcs, nss, None)
    m = re.match(r"\d+\.\d+$", value)
    return None, 1, int(float(value) * 1000) if m else None


def client(mac, slot, gen, text, ssids, width):
    c = fields(text)
    mcs, nss, plain = rate(c.get("Current Rate", ""), gen)
    ip = c.get("IP Address", "")
    return Station(
        mac, f"wifi{slot}", ssids.get(number(c.get("Wireless LAN Id")), ""), ip if re.fullmatch(r"[\d.]+", ip) else "",
        c.get("Hostname", ""), number(c.get("Access VLAN")), number(c.get("Radio Signal Strength Indicator")),
        number(c.get("Signal to Noise Ratio")), number(c.get("Connected For")),
        number(c.get("Number of Bytes Received")), number(c.get("Number of Bytes Sent")),
        number(c.get("Number of Packets Received")), number(c.get("Number of Packets Sent")),
        number(c.get("Number of Data Retries")), plain or accesspoint.kbps(gen, width, mcs, nss), mcs, nss, gen)


def bssids(text):
    """{WLAN number: BSSID} of one radio."""
    return {int(n): mac for n, mac in re.findall(rf"^(\d+) .*?({MAC})", text, re.M)}


def ssid(text):
    return fields(text).get("Network Name (SSID)", "")


def ethernet(text):
    """The wired ports, in the access point's order: what `polled.row` takes, and the counters."""
    out = []
    for block in text.split("Interface name")[1:]:
        c = fields("Interface name" + block)

        def total(way):
            return (number(c.get(f"{way} Unicast Packets")) or 0) + (number(c.get(f"{way} Non-Unicast Packets")) or 0)
        up = c.get("Status") == "UP"
        out.append({"name": c["Interface name"], "up": up, "speed": number(c.get("Speed")) or 0 if up else 0,
                    "full": c.get("Duplex") == "FULL",
                    "rx_bytes": number(c.get("Rx Bytes")), "tx_bytes": number(c.get("Tx Bytes")),
                    "rx_packets": total("Rx"), "tx_packets": total("Tx"), "rx_errors": number(c.get("Input Errors")),
                    "tx_errors": number(c.get("Output Errors")), "rx_dropped": number(c.get("Input Drops")),
                    "tx_dropped": number(c.get("Output Total Drops"))})
    return out


# --- the backend ----------------------------------------------------------------------------------------------------

class MobilityExpressBackend(accesspoint.AccessPoint, CliBackend):
    label, docs = "mobilityexpress", "docs/mobilityexpress.md"
    read_every = READ_EVERY

    def __init__(self, state_dir, mac=None):
        env = os.environ
        login = env["MOBILITYEXPRESS_USER"], env["MOBILITYEXPRESS_PW"]
        # No MAC for the base: it is there to write a switch's ports into the controller, which this never does.
        super().__init__(state_dir, None, env["MOBILITYEXPRESS_HOST"], [], 1, env.get("MOBILITYEXPRESS_REPIN", "0"),
                         "MOBILITYEXPRESS_REPIN", (int(env.get("MOBILITYEXPRESS_PORT", "22")), *login, ""))
        self.cli = functools.partial(Cli, login=login)
        self.name = env["MOBILITYEXPRESS_AP"]
        self.count = accesspoint.Counters()
        self._bands, self._ssids, self._ssid_t = {}, {}, 0
        self._away, self._pause, self._why = None, 0, ""

    def cut_off(self):
        return self._away

    def read_config(self):
        raise NotImplementedError("an access point has no switch ports to compare")   # apply() never asks

    def read_state(self):
        if time.time() < self._pause:
            raise CliError(f"{self._why}; the next try is in {int(self._pause - time.time())} s")
        try:
            got = asyncio.run(self._collect())
        except LoginRefused as exc:
            self._pause, self._why = time.time() + LOGIN_PAUSE, str(exc)
            raise
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None
        except CliError as exc:
            if GONE not in str(exc):
                raise
            self._away = f"{self.name} is not joined to its Mobility Express ({self.host})"
            return self._rows, self._sys, [], {}
        self._away = None
        return got

    async def _radio(self, cli, slot):
        """(radio, band as the commands name it) of a slot, or None when the access point has no such radio."""
        for band in [self._bands[slot]] if slot in self._bands else BANDS[slot]:
            try:
                texts = [await cli.run(f"show ap {what} {band} {self.name}") for what in ("config", "auto-rf", "stats")]
            except CliError as exc:
                if "does not have the" not in str(exc):
                    raise
                continue
            self._bands[slot] = band
            return radio(slot, *texts), band
        return None

    async def _collect(self):
        async with self._login(self.cli) as cli:
            general = fields(await cli.run(f"show ap config general {self.name}"))
            uptime = seconds(general.get("AP Up Time")) or 0
            load = fields(await cli.run(f"show ap stats system {self.name}"))
            wired = ethernet(await cli.run(f"show ap stats ethernet {self.name}"))
            if time.time() - self._ssid_t >= SSID_EVERY:
                self._ssids, self._ssid_t = {}, time.time()
            radios, vaps = {}, []
            for slot in range(len(BANDS)):
                found = await self._radio(cli, slot)
                if not found:
                    continue
                radios[slot], band = found
                for wlan, bssid in bssids(await cli.run(f"show ap wlan {band} {self.name}")).items():
                    if wlan not in self._ssids:
                        self._ssids[wlan] = ssid(await cli.run(f"show wlan {wlan}"))
                    vaps.append(Vap(f"wifi{slot}", self._ssids[wlan], bssid))
            stations = []
            for mac, (slot, gen) in clients(await cli.run("show client summary"), self.name).items():
                if slot not in radios:
                    continue
                try:
                    stations.append(client(mac, slot, gen, await cli.run(f"show client detail {mac}"), self._ssids,
                                           radios[slot].width))
                except CliError:
                    pass                  # it left since the list was made
        self.ip, self.netmask, self.gateway = (general.get(k, "") for k in ("IP Address", "IP NetMask", "Gateway IP Addr"))
        self.heard(Air([r._replace(**{k: self.count.total((r.name, k), getattr(r, k), uptime)
                                      for k in ("tx_packets", "tx_retries", "tx_dropped", "rx_packets")})
                        for r in radios.values()], vaps, stations))
        rows = []
        for idx, p in enumerate(wired, start=1):
            counters = {k: self.count.total((idx, k), v, uptime) for k, v in p.items() if k[:3] in ("rx_", "tx_") and v is not None}
            rows.append(polled.row(idx, p["name"], p["up"], p["speed"], False, p["full"], counters=counters))
        memory, used = number(general.get("Memory Size")), number(load.get("AP Memory current usage"))
        system = {"uptime": uptime}
        if load.get("AP CPU current usage"):
            system["cpu"] = str(number(load["AP CPU current usage"]))
        if memory and used is not None:
            system.update(mem_total=memory * 1024, mem_used=memory * 1024 * used // 100)
        return rows, system, [], {}

"""Backend for one access point of a Cisco Mobility Express (docs/mobilityexpress.md).

A Mobility Express is a wireless controller that runs on one of its own access points. UniFi knows no such thing, only
access points, so one agent shows one of them, and reads it over the SSH command line of the Mobility Express. It sends
`show` commands and nothing else: Cli.allowed is the whole list. With MOBILITYEXPRESS_APPLY=1 it also sets the channel, width and
power of that access point's radios and blinks its LED: writer() has the whole list of those.
"""

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import time

import asyncssh

import accesspoint
import clishell
import lifecycle
import mobilityexpress_radio as radios_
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
REMARK = re.compile(r"Note:|already in requested config|already configured")
SETTLE, LOOKS = 3, 6   # a changed radio is read back this many seconds apart, this often
UP_WITHIN = 300        # seconds for a changed radio to come up; one on a radar channel listens for a minute first
CHANGE_MAX = 30        # seconds for all the commands sent while a radio is off, and again for each try to turn it on
FAILED_FOR = 3600      # seconds before settings that did not work are tried again: every try cuts the radio
BLINK = 3600           # seconds, the most there is: the LED stops by itself when the agent is gone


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


def why(exc):
    """An exception in words; one that a limit in time raised has none."""
    return str(exc) or (clishell.ENDLESS if isinstance(exc, TimeoutError) else type(exc).__name__)


def writer(ap):
    """The Cli that may also change one access point, and only that one: every command has its name in it."""
    ap = re.escape(ap)
    band = r"802\.11(?:a|b|-abgn)"

    class Writer(Cli):
        allowed = re.compile(
            Cli.allowed.pattern +
            rf"|config {band} (?:disable|enable) {ap}"
            rf"|config {band} channel ap {ap} (?:global|[0-9]{{1,3}})"
            rf"|config {band} txPower ap {ap} (?:global|[1-8])"
            rf"|config 802\.11a chan_width {ap} (?:20|40|80|160)"
            rf"|config ap led-state flash (?:{BLINK}|disable) {ap}")

        async def run(self, command):
            """An answer to a setting is not a refusal: it can be a remark, or that the radio is set so already. It is logged, and
            what the radio runs is read afterwards."""
            out = await super().run(command)
            if command.startswith("config ") and out.strip() and not REMARK.search(out):
                log.info("%s: %s", command, " ".join(out.split())[:150])
            return out
    return Writer


# --- parsing --------------------------------------------------------------------------------------------------------

def fields(text):
    """{label: value} of the `Label....... value` lines; the first of a repeated label."""
    out = {}
    for line in text.splitlines():
        # Plain string methods: a regular expression here took time with the square of a line without dots.
        line = line.lstrip()
        dots = line.find("..", 1)
        if dots > 0 and line[0] != ".":
            out.setdefault(line[0] + line[1:dots].rstrip(" :"), line[dots:].lstrip(".").lstrip(" ").rstrip())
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
        apply = env.get("MOBILITYEXPRESS_APPLY", "0") == "1"
        self.read_only = not apply
        super().__init__(state_dir, None, env["MOBILITYEXPRESS_HOST"], [], 1, env.get("MOBILITYEXPRESS_REPIN", "0"),
                         "MOBILITYEXPRESS_REPIN", (int(env.get("MOBILITYEXPRESS_PORT", "22")), *login, ""), apply)
        self.cli = functools.partial(Cli, login=login)
        self.name = env["MOBILITYEXPRESS_AP"]
        # Not the 60 s of a reading: a radio is off meanwhile.
        self.writer = functools.partial(writer(self.name), login=login, timeout=10)
        self._off = os.path.join(state_dir, "mobilityexpress-radio-off.json")     # there while a radio is turned off for a change
        self._wants, self._live, self._texts = {}, {}, None
        self._failed, self._change_t = None, 0
        self._watch = {}                         # {slot: (until when it may take to come up, its old settings, the Want it got)}
        self.count = accesspoint.Counters()
        self._bands, self._ssids, self._ssid_t = {}, {}, 0
        self._away, self._pause, self._why = None, 0, ""

    def cut_off(self):
        return self._away

    @contextlib.asynccontextmanager
    async def _login(self, cli):
        """Every session, whatever it is for: after a refused login there is none for a while."""
        if time.time() < self._pause:
            raise CliError(f"{self._why}; the next try is in {int(self._pause - time.time())} s")
        try:
            async with super()._login(cli) as session:
                yield session
        except LoginRefused as exc:
            self._pause, self._why = time.time() + LOGIN_PAUSE, str(exc)
            raise

    def read_config(self):
        raise NotImplementedError("an access point has no switch ports to compare")   # apply() never asks

    # --- changing the radios ----------------------------------------------------------------------------------------
    @property
    def offers(self):
        return self.features | {"radio"}         # so that a config saved without the radios' lines is asked for again

    def keep(self, system_cfg):
        return super().keep(system_cfg) + "".join(line + "\n" for line in system_cfg.split("\n")
                                                  if radios_.KEPT.fullmatch(line.partition("=")[0]))

    def adopt_guard(self, login, url=None):
        return self.first.refusal(login, url, "MOBILITYEXPRESS_APPLY") if self.apply_enabled else None

    def adopted(self):
        super().adopted()
        self._wants, self._texts, self._failed = {}, None, None
        if self.apply_enabled:
            self.first.adopted()

    def forgotten(self):
        super().forgotten()
        self._wants, self._texts, self._failed = {}, None, None
        if self.apply_enabled:
            self.first.forgotten()

    def tick(self):
        super().tick()
        if self._stale_since or self._away:
            return
        if not self.apply_enabled:
            self._set_radios()
            return
        try:
            self._see_up()
            # What someone changed on the Mobility Express, or its restart undid: nothing is saved there.
            if self._wants and not self.first.held and time.time() - self._change_t >= polled.REPAIR_EVERY and not self._waiting():
                todo, no = self._todo(self._live)
                if todo and not no:              # with one refused nothing would be sent
                    self._set_radios()
        except Exception as exc:                 # the main loop does not catch exceptions from tick()
            log.info("%s: the radios were not checked: %s", self.name, exc)

    def apply(self, system_cfg):
        super().apply(system_cfg)
        self._wants, odd = radios_.wants(system_cfg)
        self._watch = {slot: w for slot, w in self._watch.items() if self._wants.get(slot) == w[2]}
        for line in odd:
            log.info("%s: not understood, left as it is: %s", self.name, line)
        return self._set_radios()

    def _waiting(self):
        """Whether this config failed and it is too soon to try it again."""
        return bool(self._failed) and self._failed[0] == self._wants and time.time() < self._failed[1]

    def _todo(self, live, only=None):
        """({slot: {what: words}}, [why a radio is not changed]) of the radios, or of those in `only`, that differ from the controller's
        config."""
        todo, no = {}, []
        for slot, want in sorted(self._wants.items()):
            if slot not in live or only is not None and slot not in only:
                continue
            diff = radios_.differs(slot, want, live[slot]) if want.on and live[slot].on else {}
            why = radios_.refused(slot, want, live[slot]) if diff or not want.on or not live[slot].on else None
            if why:
                no.append(f"wifi{slot}: {why}")
            elif diff:
                todo[slot] = diff
        return todo, no

    def _say(self, how, todo, no):
        lines = [f"wifi{slot}: {words}" for slot, diff in todo.items() for words in diff.values()] + no
        news, self._texts = (how, lines) != self._texts, (how, lines)
        for line in lines if news else ():
            log.info("%s: %s: %s", self.name, how, line)
        return news

    def _set_radios(self):
        """What apply() answers: see Backend.apply()."""
        if not self._live and not self.apply_enabled:
            return True                          # nothing read yet, and nothing would be sent
        if not self._wants:
            return True
        try:
            if self.apply_enabled:
                self._live = asyncio.run(self._read_radios())
            todo, no = self._todo(self._live)
            if not self.apply_enabled:
                if self._say("the controller asks for", todo, no):
                    for slot in todo:
                        for c in self._commands(slot):
                            log.info("%s: MOBILITYEXPRESS_APPLY=0, not sent: %s", self.name, c)
                return True
            if self.first.held:
                if todo or no:
                    if self._say("HOLDING, the controller differs from the access point", todo, no):
                        log.info("%s: set the radios in the controller as they are to start, or FIRST_PUSH=apply (%s)", self.name, self.docs)
                    return lifecycle.HELD
                log.info("%s: the controller's radio settings match; applying from now on", self.name)
                self.first.release()
            if no:
                self._say("not changed", todo, no)
                return False                     # all or nothing: the controller shows that its config is not running
            if not todo:
                self._write_record()
                return True
            if self._waiting():
                return False
            self._say("changing", todo, no)
            return self._change(todo)
        except (asyncssh.Error, *polled.ERRORS) as exc:
            log.info("%s: the radios were not changed (%s)", self.name, why(exc))
        return None

    def _commands(self, slot):
        cmds = radios_.commands(self._bands[slot], self.name, slot, self._wants[slot], self._live[slot])
        return [f"config {self._bands[slot]} disable {self.name}", *cmds, f"config {self._bands[slot]} enable {self.name}"]

    async def _read_radios(self, cli=None):
        if cli is None:
            async with asyncio.timeout(clishell.ANSWER_MAX), self._login(self.cli) as cli:
                return await self._read_radios(cli)
        for slot in range(len(BANDS)):
            if slot not in self._bands:
                await self._radio(cli, slot)
        return {slot: radios_.live(await cli.run(f"show ap config {band} {self.name}")) for slot, band in sorted(self._bands.items())}

    def _change(self, todo):
        self._change_t, old = time.time(), {slot: self._live[slot] for slot in todo}
        tried = {}                               # {slot: its old settings} of the radios that were turned off for this
        try:
            for _ in range(2):                   # a new channel can have other power levels, so the power may need a second go
                for slot in todo:
                    band, tried[slot] = self._bands[slot], old[slot]
                    asyncio.run(self._switch(band, radios_.commands(band, self.name, slot, self._wants[slot], self._live[slot])))
                todo = self._settled(old)
                if not todo:
                    self._write_record()
                    self._failed, self._texts = None, None
                    self._watch.update({slot: (time.time() + UP_WITHIN, was, self._wants[slot]) for slot, was in old.items()})
                    log.info("%s: the radios run the controller's settings, read back over a new connection", self.name)
                    return True
            log.info("%s: read back and not as asked: %s", self.name, "; ".join(w for d in todo.values() for w in d.values()))
        except (asyncssh.Error, *polled.ERRORS) as exc:
            log.info("%s: a change failed: %s", self.name, why(exc))
        self._put_back(tried)
        return False

    def _settled(self, changed):
        """What still differs on the changed radios once they had time to show it. The other one is not this change's matter."""
        for _ in range(LOOKS):
            time.sleep(SETTLE)
            self._live = asyncio.run(self._read_radios())
            todo, no = self._todo(self._live, changed)
            if not todo and not no:
                break
        if no:
            raise CliError("; ".join(no))
        return todo

    def _put_back(self, old):
        """Give the radios in `old`, and no other, their old settings."""
        self._failed = (dict(self._wants), time.time() + FAILED_FOR)
        for slot, was in old.items():
            self._watch.pop(slot, None)
            try:
                now = asyncio.run(self._read_radios()).get(slot)
                if now == was:
                    continue
                if now and not now.on and self._bands[slot] not in self._noted():      # a noted one was turned off by this agent
                    log.info("%s: wifi%d was turned off on the Mobility Express, and is left as it is", self.name, slot)
                    continue
                asyncio.run(self._switch(self._bands[slot], radios_.back(self._bands[slot], self.name, slot, was)))
                time.sleep(SETTLE)
                now = asyncio.run(self._read_radios()).get(slot)
                if now is None or (now.fixed, now.level_fixed) != (was.fixed, was.level_fixed) or was.fixed and now.channel != was.channel:
                    raise CliError(f"it runs {now}")
                log.info("%s: wifi%d has its old settings again; the controller's are tried again in %d min, or when they change",
                         self.name, slot, FAILED_FOR // 60)
            except (asyncssh.Error, *polled.ERRORS) as exc:
                log.info("WARNING: %s: wifi%d could not be given its old settings (%s)", self.name, slot, why(exc))

    def _noted(self):
        """The bands of the radios an unfinished change may have left off."""
        try:
            with open(self._off) as fh:
                return json.load(fh)
        except FileNotFoundError:
            return []

    def _note(self, bands):
        if not bands:
            os.remove(self._off)
            return
        with open(os.open(self._off + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(bands, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(self._off + ".tmp", self._off)

    async def _switch(self, band, commands):
        """Turn a radio off, send the commands, turn it on again, whatever happens in between."""
        self._note(sorted({*self._noted(), band}))
        try:
            async with self._login(self.writer) as cli:
                try:
                    async with asyncio.timeout(CHANGE_MAX):
                        await cli.run(f"config {band} disable {self.name}")
                        for c in commands:
                            await cli.run(c)
                finally:
                    async with asyncio.timeout(CHANGE_MAX):
                        await cli.run(f"config {band} enable {self.name}")
        finally:
            for wait in (0, 2, 5):               # over a new connection, as the first may be what failed
                await asyncio.sleep(wait)
                try:
                    await self._turn_on()
                    break
                except (asyncssh.Error, *polled.ERRORS) as exc:
                    log.info("WARNING: %s: a radio may be off (%s); turning it on is tried again", self.name, why(exc))

    async def _turn_on(self):
        """The radios in the note. Each leaves it only once it is read to be on."""
        for band in self._noted():
            async with asyncio.timeout(CHANGE_MAX), self._login(self.writer) as cli:
                show = f"show ap config {band} {self.name}"
                if not radios_.live(await cli.run(show)).on:
                    await cli.run(f"config {band} enable {self.name}")
                    if not radios_.live(await cli.run(show)).on:
                        raise CliError("the radio stays off")
            self._note([b for b in self._noted() if b != band])

    def _see_up(self):
        """A changed radio that does not come up gets its old settings back. One that was up once, or that somebody turned off, is not
        waited for any more."""
        up = {r.name for r in self.air.radios if r.up}
        self._watch = {slot: w for slot, w in self._watch.items() if f"wifi{slot}" not in up and (slot not in self._live or self._live[slot].on)}
        late = {slot: was for slot, (until, was, _) in self._watch.items() if time.time() > until}
        if late:
            log.info("%s: %s did not come up within %d s of the change", self.name, ", ".join(f"wifi{slot}" for slot in late), UP_WITHIN)
            self._put_back(late)

    def locate(self, on):
        command = f"config ap led-state flash {BLINK if on else 'disable'} {self.name}"
        if not self.apply_enabled:
            log.info("%s: MOBILITYEXPRESS_APPLY=0, not sent: %s", self.name, command)
            return

        async def send():
            async with asyncio.timeout(clishell.ANSWER_MAX), self._login(self.writer) as cli:
                await cli.run(command)
        try:
            asyncio.run(send())
            log.info("%s: the LED %s", self.name, "blinks" if on else "is as before")
        except (asyncssh.Error, *polled.ERRORS) as exc:
            log.info("%s: the LED was not changed (%s)", self.name, why(exc))

    # --- reading ----------------------------------------------------------------------------------------------------
    def read_state(self):
        try:
            if os.path.exists(self._off):
                asyncio.run(self._turn_on())
            got = asyncio.run(self._collect())
        except asyncssh.Error as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from None
        except TimeoutError as exc:
            raise ConnectionError(str(exc) or clishell.ENDLESS) from None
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
            try:
                self._live[slot] = radios_.live(texts[0])
            except ValueError as exc:
                self._live.pop(slot, None)       # shown all the same, and not changed
                log.debug("%s: wifi%d: %s", self.name, slot, exc)
            return radio(slot, *texts), band
        return None

    async def _collect(self):
        async with asyncio.timeout(clishell.ANSWER_MAX), self._login(self.cli) as cli:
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

"""The controller's own per-port settings for the 300 series, read from its system_cfg (docs/sg300.md).

The shared port shape (`portcfg.Port`) carries only what every switch can say: the port's name, its
admin state, its VLANs, its spanning-tree settings and its aggregation. The 300 series can do more, and
the controller says so in its own config, in keys the shared shape has no field for:

  switch.port.N.autoneg           disabled (with .speed and .duplex): the port's forced link settings
  switch.port.N.speed              the forced speed in Mbit/s
  switch.port.N.duplex             full or half
  switch.port.N.stormctrl.status   enabled: the port's storm control
  switch.port.N.stormctrl.type     rate (packets per second) or level (a percentage of line rate)
  switch.port.N.stormctrl.bcast    the broadcast limit
  switch.port.N.stormctrl.mcast    the multicast limit
  switch.port.N.stormctrl.ucast    the unknown-unicast limit: the 300 series has no unknown-unicast
                                   storm control, so it is logged and not sent
  switch.port.N.isolation          enabled: the port is isolated from the other isolated ports
  switch.port.N.poe                the port's PoE mode (auto or shutdown)

These are the settings the write path needs and the shared shape cannot carry. `parse()` turns the
controller's config text into them: {UniFi port number: {field: value}}. A setting the controller says
nothing about is left out, so the port keeps what the switch runs.

Nothing here talks to a switch: the backend (agent/sg300.py) does that.
"""

import re

# The speeds the 300 series' ports can be forced to, in Mbit/s. The switch's own ports are gigabit
# (the SG300-10PP has no 10G port), so 10G is not in the list.
SPEEDS = (10, 100, 1000)

# The storm control kinds, as the controller names them and as the 300 series names them.
# The controller's "ucast" is UNKNOWN unicast (what UniFi's control says); the 300 series has
# `storm-control unicast`, which limits ALL unicast on the port (broadcast and multicast included),
# so translating it would throttle the port itself. It is not translated.
STORM_KINDS = (("bcast", "broadcast"), ("mcast", "multicast"))

# The largest rate the controller may ask for: 1 Gbit/s of 64-byte frames. The same limit as
# cisco_portpolicy.PPS_MAX.
PPS_MAX = 1488095

# The PoE modes the controller writes and what the 300 series does with them. "auto" lets the port
# supply power (`power inline auto`), "shutdown" takes it away (`power inline never`). The other two
# the controller knows (passive 24 V and passthrough) are not something a 300 series can do: its PoE
# is 802.3af/at only.
POE_MODES = {"auto": True, "shutdown": False}

# The bits a frame of 64 bytes takes on the wire, with the preamble and the gap between frames: the controller's
# rate is in frames per second and the switch's in kbit/s. 1 Gbit/s is PPS_MAX of them.
BITS_PER_FRAME = 672
# A port's line rate in kbit/s: the ports of the 300 series are gigabit.
LINE_KBPS = 1_000_000
# The lowest and the highest rate `storm-control ... level kbps` takes (ASSUMED: the guide gives no range).
STORM_KBPS = (1, LINE_KBPS)


def storm_kbps(kind, value):
    """The controller's storm-control limit as kbit/s, or None when it is not a limit. `kind` is "level" (a percentage
    of line rate) or "rate" (frames per second)."""
    if kind == "level":
        v = _num(value, 1, 100)
        return None if v is None else max(STORM_KBPS[0], int(round(v * LINE_KBPS / 100)))
    v = _num(value, 1, PPS_MAX)
    return None if v is None else min(STORM_KBPS[1], max(STORM_KBPS[0], -(-int(v) * BITS_PER_FRAME // 1000)))


def storm_words(rules):
    """A port's storm-control rules, in the shared shape of portcfg.Port.storm: one word per kind, at the rate the
    kbit/s make in frames per second. The same function turns the controller's rules and the switch's into words,
    so a rate that went through the switch compares equal to the one that was asked for."""
    return frozenset(f"{kind} rate {int(kbps * 1000 // BITS_PER_FRAME)}" for kind, kbps in rules)


def _num(value, low, high):
    """The value as a number, or None when it is not one in the range."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if low <= v <= high else None


def _ports(text):
    """{port number: {key: value}} of the controller's per-port keys."""
    out = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        m = re.fullmatch(r"switch\.port\.(\d+)\.([\w.\-]+)", key)
        if m:
            out.setdefault(int(m.group(1)), {})[m.group(2)] = value.strip()
    return out


def parse(text, notes=None):
    """The controller's per-port settings for the 300 series: {port number: {field: value}}.

    `notes` is a list the settings that cannot be translated are appended to, each with the reason.

    A field the controller says nothing about is left out of the port's dict, so the write path does
    not touch it: the port keeps what the switch runs. A field the controller names but the 300 series
    cannot do is left out too, and the reason is in the notes.
    """
    notes = notes if notes is not None else []
    out = {}
    for number, port in sorted(_ports(text).items()):
        entry = {}
        # The forced link settings. The controller writes "autoneg=disabled" with a speed and a duplex
        # when the port is to be forced; with auto-negotiation on, the port's own setting is left alone.
        if port.get("autoneg") == "disabled":
            speed = _num(port.get("speed"), 0, 10000)
            if speed is None:
                notes.append(f"port {number}: forced speed {port.get('speed')!r} is not a speed; left as it is")
            elif int(speed) not in SPEEDS:
                notes.append(f"port {number}: forced speed {int(speed)} is not one this switch's ports take "
                             f"({', '.join(str(s) for s in SPEEDS)}); left as it is")
            else:
                entry["speed"] = int(speed)
                entry["autoneg"] = False
                duplex = (port.get("duplex") or "").lower()
                if duplex in ("full", "half"):
                    entry["duplex"] = duplex == "full"
                else:
                    notes.append(f"port {number}: forced duplex {port.get('duplex')!r} is not full or half; "
                                 f"the speed is set and the duplex is left as it is")
        elif "autoneg" in port:
            entry["autoneg"] = True       # the controller wants the port to negotiate again
        # The storm control. The 300 series has one rate for the whole port, in kbit/s, and a broadcast limit that can
        # take the multicast traffic in. The controller's level is a percentage of line rate (these ports are
        # gigabit) and its rate is packets per second: both become kbit/s, and the stricter of the broadcast and the
        # multicast limit is the port's rate.
        if "stormctrl.status" in port and port["stormctrl.status"] != "enabled":
            entry["storm"] = ()
        elif port.get("stormctrl.status") == "enabled":
            kind = port.get("stormctrl.type", "rate")
            rates = {}
            for key, word in STORM_KINDS:
                if f"stormctrl.{key}" not in port:
                    continue
                kbps = storm_kbps(kind, port[f"stormctrl.{key}"])
                if kbps is None:
                    notes.append(f"port {number}: storm control {word} {port[f'stormctrl.{key}']!r} is not a "
                                 f"{'percentage' if kind == 'level' else 'rate'}; skipped")
                    continue
                rates[word] = kbps
            if rates:
                rate = min(rates.values())
                if len(set(rates.values())) > 1:
                    notes.append(f"port {number}: this switch has one storm-control rate for the port; the "
                                 f"stricter one, {rate} kbit/s, is used for {' and '.join(sorted(rates))}")
                if "broadcast" not in rates:
                    notes.append(f"port {number}: the multicast limit goes with the broadcast limit on this switch")
                entry["storm"] = tuple(sorted((word, rate) for word in {"broadcast", *rates}))
        if "stormctrl.ucast" in port:
            notes.append(f"port {number}: unknown-unicast storm control is not translated: this switch's "
                         f"unicast storm control limits all unicast, which would throttle the port itself")
        # The port isolation: the 300 series' `switchport protected-port`.
        if port.get("isolation") == "enabled":
            entry["protected"] = True
        elif port.get("isolation") == "disabled":
            entry["protected"] = False
        # The PoE mode. The controller's "shutdown" means the port may not supply power.
        mode = (port.get("poe") or "").lower()
        if mode in POE_MODES:
            entry["poe"] = POE_MODES[mode]
        elif mode:
            notes.append(f"port {number}: PoE mode {port['poe']!r} is not something this switch's ports do "
                         f"(they are 802.3af/at); left as it is")
        if entry:
            out[number] = entry
    return out

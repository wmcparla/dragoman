"""Physical port limits on FastIron 08.0.95 (QoS and Traffic Management Guide, sections 6.1 and 6.2).

A bare broadcast, multicast or unknown-unicast limit counts packets per second. The `kbps` form counts bits,
not packets or percent of the link. The egress limit is the whole port's shaper, not a queue's.
"""

import re

import portcfg
from cisco_num import ascii_int

FEATURES = frozenset({"storm-control", "egress-rate-limit"})
# Features and Standards Support Matrix, Rate Limiting and Shaping. The 7750 defaults to cut-through, which
# rules out shaping; the traffic guide gives no shaping ranges for the 7550.
_PPS = {"ICX7150", "ICX7650", "ICX7750", "ICX7850"}
_SHAPING = {"ICX7150", "ICX7250", "ICX7450", "ICX7650", "ICX7850"}
_MAX_PPS = 8388607
_BUM = r"(broadcast|multicast|unknown-unicast) limit"
_SHAPER = "rate-limit output shaping"
ALLOWED = rf"(?:no )?(?:{_BUM} [1-9][0-9]{{0,6}}|{_SHAPER} [1-9][0-9]{{0,7}})"


def supported(text):
    """From `show version`. Only slot 1 identifies a stack member, not its pluggable modules."""
    versions = re.findall(r"^ *SW: Version (\S+)", text, re.M)
    if not versions or not all(re.fullmatch(r"08\.0\.95(?:[A-Za-z]\w*)?", v) for v in versions):
        return frozenset()
    models = set(re.findall(r"^ *(?:HW: Stackable|UNIT [0-9]+: SL 1:) +([^\s-]+)", text, re.M))
    if len(models) != 1:
        return frozenset()
    model = models.pop()
    return frozenset(name for name, families in (("storm-control", _PPS), ("egress-rate-limit", _SHAPING)) if model in families)


def read(lines):
    """(storm, egress kbit/s) on one interface. None for a policy we cannot restore, not the same as off."""
    rates, egress = {}, 0
    for line in lines:
        if rates is not None and (m := re.match(rf"{_BUM}(?: |$)", line)):
            kind = m[1].removeprefix("unknown-")
            value = ascii_int(line[m.end():], 1, _MAX_PPS)
            if value is None or kind in rates:
                rates = None
            else:
                rates[kind] = value
        elif re.match(r"rate-limit output\b", line):
            egress = ascii_int(line.removeprefix(_SHAPER + " "), 8, 10000000) if egress == 0 else None
    storm = frozenset(f"{kind} rate {rate}" for kind, rate in rates.items()) if rates is not None else None
    return storm, egress


def storm(asked, idx, keep, notes):
    """Only whole packet rates. A bad class must not remove an existing limit."""
    prefix = f"switch.port.{idx}.stormctrl."
    status = asked.get(prefix + "status")
    if status is None:
        return keep
    if status == "disabled":
        return frozenset()
    if status != "enabled" or asked.get(prefix + "type") != "rate":
        notes.append(f"port {idx}: storm control is in packets per second only; kept the switch's setting")
        return None
    out = set()
    for key, kind in portcfg.STORM.items():
        if (raw := asked.get(prefix + key)) is not None:
            rate = ascii_int(raw, 1, _MAX_PPS)
            if rate is None:
                notes.append(f"port {idx}: storm control {kind} is not 1-{_MAX_PPS} packets per second; kept the switch's setting")
                return None
            out.add(f"{kind} rate {rate}")
    if not out:
        notes.append(f"port {idx}: storm control has no packet rates; kept the switch's setting")
        return None
    return frozenset(out)


def shaping(asked, idx, fast, keep, notes):
    raw = asked.get(f"switch.port.{idx}.egress_rate_limit_kbps")
    if raw is None:
        return keep
    step, maximum = (128, 10000000) if fast else (8, 999936)
    rate = ascii_int(raw, 0, maximum)
    if rate is None:
        notes.append(f"port {idx}: egress limit is not 0-{maximum} kbit/s; kept the switch's setting")
        return None
    if excess := rate % step:
        notes.append(f"port {idx}: egress limit {rate} kbit/s rounded up to {rate + step - excess} in steps of {step}")
        rate += step - excess
    return rate


def _command(storm):
    kind, rate = storm.split(" rate ")
    return f"{'unknown-' if kind == 'unicast' else ''}{kind} limit {rate}"


def steps(a, b):
    """Both `no` forms take the old number, including when undoing a change."""
    out = []
    if a.storm != b.storm and None not in (a.storm, b.storm):
        out += [f"no {_command(x)}" for x in sorted(a.storm - b.storm)]
        out += [_command(x) for x in sorted(b.storm - a.storm)]
    if a.egress != b.egress and None not in (a.egress, b.egress):
        if a.egress:
            out.append(f"no {_SHAPER} {a.egress}")
        if b.egress:
            out.append(f"{_SHAPER} {b.egress}")
    return out

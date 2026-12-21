"""Whole numbers from the controller: system_cfg values and one-off command arguments are text the agent does not
control, and `str.isdigit()` accepts digits (superscripts, other scripts) that `int()` then refuses or reads
differently. Everything that turns one into a number goes through here."""

import re

_DECIMAL = re.compile(r"[0-9]{1,18}")


def ascii_int(value, lo, hi):
    """`value` as an int when it is an int (not a bool) or a string of ASCII decimal digits only (no sign, space,
    point or exponent) and lo <= n <= hi; None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not _DECIMAL.fullmatch(value):
            return None
        value = int(value)
    if not isinstance(value, int):
        return None
    return value if lo <= value <= hi else None

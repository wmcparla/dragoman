"""Remove secrets from decoded UniFi messages before they are logged or saved for reading.

Used by tools/decode-pcap.py and the agent's message log. JSON fields whose names look secret, and
key=value lines inside config texts whose keys look secret, become "<redacted>".
"""

import re

SECRET_KEY = re.compile(r"(auth|pass|secret|token|hash|psk|cert|private|^x_|key$|_key|ssh|community)", re.I)
SECRET_LINE = re.compile(r"(?im)^([^=\n]*(?:pass|key|secret|token|hash|psk|community)[^=\n]*)=.*$")


def redact(obj):
    if isinstance(obj, dict):
        return {k: (_blank(v) if SECRET_KEY.search(str(k)) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str) and "=" in obj:
        return SECRET_LINE.sub(r"\1=<redacted>", obj)
    return obj


def _blank(value):
    """A secret-named field: a dict is searched further (its own keys decide), anything else is blanked whole."""
    if isinstance(value, dict):
        return redact(value)
    if isinstance(value, list):
        return [_blank(v) for v in value]
    return "<redacted>"


def redact_text(text):
    return SECRET_LINE.sub(r"\1=<redacted>", text)

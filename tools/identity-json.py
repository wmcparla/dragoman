#!/usr/bin/env python3
"""Write agent/identity.py's table for the on-switch agent: switch/internal/identity/models.json and ports.json. The entry "" is what a
model that is not listed reports. tests/test_identity.py fails while the file is out of date."""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
import identity  # noqa: E402

with open(os.path.join(ROOT, "switch", "internal", "identity", "models.json"), "w") as out:
    json.dump({m: identity.fields(m) for m in [*identity.MODELS, ""]}, out, indent=1, sort_keys=True)
    out.write("\n")
with open(os.path.join(ROOT, "switch", "internal", "identity", "ports.json"), "w") as out:
    json.dump(identity._COUNT, out, indent=1, sort_keys=True)
    out.write("\n")

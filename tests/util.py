"""Shared helpers for the unit tests: run with `python3 -m unittest discover -s tests -t .` from the repo root."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))

import settings  # noqa: E402

# The tests set what they need. Where a configured agent's settings are in the environment, they would count too.
for _name in settings.BY_NAME:
    os.environ.pop(_name, None)

FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as fh:
        return fh.read()


def every_port(n):
    """A line for each of the ports 1 to n, as a system_cfg has for every port the switch reports. One without any is a port the model does not have
    (identity.of_the_model())."""
    return "\n".join(f"switch.port.{i}.opmode=switch" for i in range(1, n + 1)) + "\n"


def no_ssh_gap():
    """The SG300 backend leaves 3 s between connections to its switch (a real SG300 answers a faster one with text).
    The tests talk to an emulator on 127.0.0.1, which has no such habit, and would pay the 3 s at every connect."""
    import sg300
    sg300.SSH_GAP = 0.0


no_ssh_gap()

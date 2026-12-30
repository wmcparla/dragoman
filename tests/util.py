"""Shared helpers for the unit tests: run with `python3 -m unittest discover -s tests -t .` from the repo root."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as fh:
        return fh.read()


def every_port(n):
    """A line for each of the ports 1 to n, as every system_cfg of a controller has: a port without any is one the model does not have."""
    return "\n".join(f"switch.port.{i}.opmode=switch" for i in range(1, n + 1)) + "\n"

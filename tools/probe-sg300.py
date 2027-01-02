"""A scratch probe: what the controller's config asks for and what the switch runs now."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import portcfg
import sg300
import sg300_cli
import sg300_write

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "fixtures", "sg300")


def text(name):
    with open(os.path.join(HERE, name + ".txt")) as fh:
        return fh.read()


CFG = ("switch.port.1.name=Port 1\n"
       "switch.port.1.pvid=1\n"
       "switch.port.1.opmode=switch\n"
       "switch.port.3.name=SBC New\n"
       "switch.port.3.pvid=1\n"
       "switch.port.3.opmode=switch\n")

r = sg300_cli.running_config(text("running-config"))
live = sg300.config(list(range(1, 11)), r, sg300_cli.vlans(text("vlan")))
want, notes = portcfg.parse(CFG, 10)
print("NOTES:", notes)
print("WANT port 3:", want.ports.get(3))
print("LIVE port 3:", live.ports.get(3))
print("DIFF:", portcfg.diff(want, live))

# what fit() would do
named = {1, 3}
ports = {i: p for i, p in want.ports.items() if i in named}
want2 = want._replace(ports=ports)
print("DIFF after fit:", portcfg.diff(want2, live))
modes = {n: sg300.port_mode(e) for n, e in r.ports.items()}
plan = sg300_write.translate(want2, live, r, modes, None)
print("PLAN changes:", plan.changes)
print("PLAN commands:", plan.commands)

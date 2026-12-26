# TP-Link Easy Smart backend

> **A starting point.** It runs on one TL-SG108PE v2 (firmware 1.0.1 Build 20211021), adopted by a UDM Pro SE on Network
> 11.1, where everything it sets and the undo are proven on an unused port ("Proven, and not"). Start in dry run.

`DEVICE_BACKEND=tplink` puts a TP-Link Easy Smart switch behind the controller, through its web pages: it has no API, SNMP or
command line. Other models of the series may have the same pages; when they differ, the agent says so and changes nothing.
For Omada and JetStream switches see `docs/snmp.md`.

## Running it

Turn on 802.1Q VLAN on the switch first (that deletes its port-based VLANs, so the agent does not do it). Then as in
`examples/tplink.env`, with `TPLINK_PW` in the secrets file.

- **The password crosses the network in clear text** at every login, twice a minute or more: the switch offers nothing
  else. Use one that is used nowhere else, and keep the switch on a management network.
- The switch remembers a login by address, not by cookie. The agent logs out after every visit; still, run nothing else
  you do not trust at its address. Using the web page yourself while the agent runs may end your login or the agent's.
- After a refused login the agent waits ten minutes before it tries again.

## Where the agent may run

> **After a lockout, only turning the switch off and on brings it back.** By itself the agent protects **only the uplink's
> untagged VLAN and link**. Every other port, and every tagged VLAN, is the controller's to change.

So the machine that runs the agent, and everything between it and the switch, must reach the switch through the uplink's
**untagged** VLAN:

- **not on another port of this switch.** One change to that port in the controller cuts the agent off;
- **not behind a tagged VLAN**, on the uplink or any other port. Taking that VLAN off the port does the same.

The same goes for the UniFi controller, and for anything else you cannot afford to lose. If one of them has to be on another
port, name that port in `TPLINK_PROTECT`, e.g. `TPLINK_PROTECT=3,5-7`. A config that would change anything on it
(VLANs, off or on) is then refused whole, with the reason in the log, until the controller asks for
what the port already has. The uplink can be in the list too, which also keeps its tagged VLANs. This stops the agent's own
changes only, not ones made on the switch itself or on the switches before it. A dry run logs what
would be refused, and why.

## What it sets

| UniFi | Switch |
|---|---|
| native VLAN | the port's PVID, and its untagged membership in that VLAN |
| tagged VLANs | tagged membership in the 802.1Q VLANs, which are made as `VLAN<id>` and deleted when no port is left in them |
| port disabled | Status on the Port Setting page |

At most 32 VLANs. Speed, flow control, IGMP snooping, QoS, mirroring and loop prevention stay as they are. Port names
exist in UniFi only. Not translated: link aggregation (the agent sends nothing while a port is in one), a port without an
untagged VLAN, PoE, forced speeds, Restart, Reset Stats. The switch has no spanning tree.

It reports link, speed, duplex and packets with errors. The switch has no MAC table page, byte counters, uptime or
LLDP, so the controller shows no clients or traffic rates for it.

## Applying

A change runs at once, but the switch forgets it at a restart until it is saved. So:

- the uplink (`TPLINK_UPLINK`) is never disabled and its untagged VLAN never changed: a config that asks for it is refused
  whole, with the reason in the log. So is every config while that port has no link, as the number is then wrong;
- a port in `TPLINK_PROTECT` is never changed at all, in the same way;
- ports are added to VLANs first, then their PVID moves, then they leave the old VLANs;
- the settings are read back. When they are right they are saved, otherwise the old ones are written back;
- if a change cuts the agent off all the same, nothing was saved: turn the switch off and on.

Saving stores everything the switch runs, including changes made by hand and not saved.
If the agent itself is stopped between a change and its save, it does not know afterwards that the save is missing: the
config matches, so nothing is sent. The switch then goes back at its next restart, and the agent applies the change again.

## Proven, and not

On a TL-SG108PE v2, from the controller and on a port with nothing plugged in: another VLAN, one the switch did not have yet
(added, and deleted when the port left it), and the port disabled and enabled, saved each time. Also the port table, the
config of all ports read right, and the first-push hold and its release. The undo ran there too, with one write that
failed and with one dropped without an error (both forced in the agent): both times the switch's backup file was identical to
the one before.

Not proven: traffic through a port after its change; an undo when the agent has really lost the switch, and turning the
switch off and on for it; other models.

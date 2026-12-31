# Zyxel GS1200 backend

> **Showing works. Changing is a starting point.** It runs on a real GS1200-8 on firmware V2.00(ABME.2)C0, adopted on UniFi Network 11.1.65 (a UDR7). On the same
> switch an unused port was moved to a new VLAN and back, and two tagged VLANs were
> put on all ports from the controller. The undo has run
> against an emulated switch only. Start in dry run.

`DEVICE_BACKEND=zyxel` puts a Zyxel GS1200-5 or GS1200-8 behind the controller, through its web page: it has no API, SNMP or command line.
[The setup command](setup.md) asks for what it needs and writes the files. By hand, use `examples/zyxel.env`, with `ZYXEL_PW` in the secrets file.

It reports uptime, link, speed, duplex and packets. The switch has no MAC table, byte counters or LLDP on its page, so the controller
shows no clients or traffic rates for it.

- **The switch lets one user in at a time.** The agent logs in about once a minute for a moment, and logs out. While you are on the web
  page the agent cannot read: it repeats the last port table, and after ten minutes the controller shows the switch disconnected.
- **The password crosses the network only scrambled**, not encrypted. Use one that is used nowhere else.
- After a refused login the agent waits ten minutes before it tries again.

| Setting | What the agent does |
|---|---|
| `ZYXEL_READ_ONLY=1` | shows the switch. The controller is offered no VLANs |
| neither (the default) | a dry run: the controller is offered VLANs, and the log has every form the agent would send |
| `ZYXEL_APPLY=1` | changes the switch's VLANs |

## Where the agent may run

> **The switch has no save: a change is kept at once.** After a lockout, turning it off and on does not bring it back; only a port
> that still reaches it, or a factory reset, does.

By itself the agent protects **only the uplink**: it never leaves a VLAN, and its untagged VLAN never changes. So the machine that runs
the agent, the controller, and everything between them and the switch must be reached through the uplink. If one of them has to be on
another port, name that port in `ZYXEL_PROTECT`, e.g. `ZYXEL_PROTECT=3,5-7`. A config that would change anything on it is then refused
whole, with the reason in the log.

As the uplink never leaves a VLAN, one that you delete in UniFi, or take off the uplink there, has to be taken off it on the switch's own
page. Until then every config is refused. The same goes for an uplink that is untagged in more than one VLAN, which UniFi cannot express.

## What it sets

| UniFi | Switch |
|---|---|
| native VLAN | the port's PVID, and its untagged membership in that VLAN |
| tagged VLANs | tagged membership in the 802.1Q VLANs, which are made when they are needed and deleted when no port is left in them |

At most 32 VLANs. Not translated: a port switched off (it stays on, in the VLANs it has), port names, link aggregation (the agent sends
nothing while the switch has one), a port without an untagged VLAN, PoE, speeds, Restart.

Ports are added to VLANs first, then their PVID moves, then they leave the old VLANs. The settings are read back, and when they are not
right the old ones are written back.

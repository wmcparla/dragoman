# MikroTik SwOS Lite backend

> **Showing works. Changing is a starting point.** It runs on one CSS610-8G-2S+ with SwOS Lite 2.21, adopted by a UDM Pro SE on Network 11.1, where
> everything it sets and the undo are proven on an unused port ("Proven, and not"). Start in dry run.

`DEVICE_BACKEND=swos` puts a MikroTik on SwOS Lite behind the controller, over the API its own web page uses. Full SwOS
(CSS3xx, CRS3xx) names its settings differently: this backend says so and changes nothing; for one of those see `docs/swos_full.md`. For RouterOS see `docs/routeros.md`.

## Running it

[The setup command](setup.md) asks for what it needs and writes the files. By hand, `examples/mikrotik-swos.env` is a whole example:

    DEVICE_BACKEND=swos
    DEVICE_MODEL=USLP8P
    DEVICE_MODEL_DISPLAY=USW-Pro-8-PoE
    DEVICE_SYSID=60762
    SWOS_HOST=192.0.2.10
    SWOS_USER=admin
    SWOS_UPLINK=1
    SWOS_APPLY=0

`SWOS_PW` goes in the secrets file. SwOS has HTTP only: digest authentication keeps the password itself off the network,
but the settings are readable on it, so keep the switch on a management network. Save a backup on the switch's System
page before setting `SWOS_APPLY=1`.

## Where the agent may run

> **Nothing on SwOS undoes a lockout.** A change that cuts the agent off stays until somebody reaches the switch another
> way, and may need a factory reset. By itself the agent protects **only the uplink's untagged VLAN and link**. Every other
> port, and every tagged VLAN, is the controller's to change.

So the machine that runs the agent, and everything between it and the switch, must reach the switch through the uplink's
**untagged** VLAN:

- **not on another port of this switch.** One change to that port in the controller cuts the agent off;
- **not behind a tagged VLAN**, on the uplink or any other port. Taking that VLAN off the port does the same.

The same goes for the UniFi controller, and for anything else you cannot afford to lose. If one of them has to be on another
port, name that port in `SWOS_PROTECT`, e.g. `SWOS_PROTECT=3,5-7`. A config that would change anything on it
(VLANs, name, spanning tree, off or on) is then refused whole, with the reason in the log, until the controller asks for
what the port already has. The uplink can be in the list too, which also keeps its tagged VLANs. This stops the agent's own
changes only, not ones made on the switch itself or on the switches before it. A dry run logs what
would be refused, and why.

## What it sets

| UniFi | SwOS |
|---|---|
| native VLAN | the port's Default VLAN ID, and its membership in that VLAN; none: VLAN Receive "only tagged" |
| tagged VLANs | membership in the VLANs table; VLAN Receive "any" with some, "only untagged" with none |
| VLANs at all | VLAN Mode "strict" on every port, Force VLAN ID off |
| port name | Name on the Link page, at most 15 characters |
| port disabled | Enabled on the Link page |
| spanning tree on a port | RSTP per port |

Every port not in `SWOS_PROTECT` is the controller's. Port isolation, mirroring, rate limits, speeds, ACLs and IGMP snooping stay as they are on
the switch. Not translated: link aggregation (the agent sends nothing while a port is in one), bridge priority, BPDU
guard, forced speeds, Restart, Reset Stats.

It reports link, speed, duplex, traffic, errors, spanning tree, uptime, CPU temperature and the MAC table. SwOS Lite does
not say which VLAN a MAC address is in, so each is shown in its port's untagged VLAN. It has no LLDP either.

## Applying

SwOS has no transaction and does not undo a change by itself. Instead:

- the uplink (`SWOS_UPLINK`) is never disabled, and its untagged VLAN and spanning tree are never changed: a config that asks
  for it is refused whole, with the reason in the log. So is every config while that port has no link, as the number is then wrong. The agent must reach the switch through that untagged VLAN;
- a port in `SWOS_PROTECT` is never changed at all, in the same way;
- ports are added to VLANs first, then moved, then taken out of the old VLANs;
- the settings are read back, and when they differ after 30 seconds the old ones are written back. The pages are then compared
  with the ones read before the change, value by value: when one differs, the log says that the old settings are not confirmed.

If the agent stops in the middle of this, the switch keeps what was written so far.

## Proven, and not

On a CSS610-8G-2S+ with SwOS Lite 2.21, from the controller and on a port with nothing plugged in: another VLAN, a port name,
spanning tree off and on, the port disabled and enabled, and a trunk without an untagged VLAN. Also the port table, the
config of all ports read right, and the first-push hold and its release. The undo ran there too, with one write that
failed and with one dropped without an error (both forced in the agent): both times the switch's backup file was identical to
the one before.

Not proven: traffic through a port after its change; an undo when the agent has really lost the switch; other models.

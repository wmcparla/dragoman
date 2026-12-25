# SNMP backend: TP-Link Omada, Netgear and others

> **Read-only, and a starting point.** It shows a switch in the UniFi controller; it never changes the switch. It ran
> against the SNMP of a virtual MikroTik and a virtual Juniper. **No TP-Link or Netgear switch has run it**: it is built
> on the standard tables their documents list. Try it and report what you see; with a read-only community it cannot
> harm the switch.

`DEVICE_BACKEND=snmp` reads any managed switch that answers SNMPv2c with the standard MIBs: TP-Link Omada and JetStream,
Netgear smart and fully managed models, and most others. Switches without SNMP do not work, Netgear's Plus series
(GS105E, GS108E and the like) and TP-Link's Easy Smart series among them
(the latter has a backend of its own, `docs/tplink.md`).

## Setting up the switch

Turn SNMP on with a **read-only** community of your own (not `public`), accepted only from the agent's host if the
switch can do that. In an Omada controller the setting is in the site's SNMP settings; on a Netgear it is in the web
interface under System, SNMP. SNMPv2c sends the community in clear text, so keep it on a management network. SNMPv3 is not
supported yet.

## Running it

    DEVICE_BACKEND=snmp
    DEVICE_MODEL=US24PRO2
    DEVICE_MODEL_DISPLAY=USW-Pro-24
    DEVICE_SYSID=60215
    SNMP_HOST=192.0.2.10
    SNMP_UPLINK=25

`SNMP_COMMUNITY` goes in the secrets file. The agent logs which interface became which UniFi port:

    snmp: UniFi port 1 is interface 49153 (gigabitEthernet 1/0/1)

If that is not the order on the front of the switch, or a management port is in it, name the interfaces by number:
`SNMP_PORTS=49153-49176,49177-49178`. The other settings are in `docs/deploy.md`.

## What it shows

| In the controller | From |
|---|---|
| ports: link, speed, disabled, traffic, errors | IF-MIB |
| clients per port and VLAN | Q-BRIDGE-MIB, else BRIDGE-MIB |
| spanning-tree state and cost | BRIDGE-MIB |
| neighbours in the topology | LLDP-MIB |
| uptime | SNMPv2-MIB |

A table the switch does not have leaves its part empty. PoE, temperature, CPU and duplex are not read. A port counts as
SFP+ when it runs at 10G or its name says so.

## The controller's settings

Nothing the controller sends reaches the switch. The agent compares it with the switch's port names and disabled ports, and
logs the differences. VLANs and spanning tree are compared only if the config mentions them: this backend does not claim
them, and Network 10.6.109 then sends nothing about them. With `CONTROLLER_URL` set it writes the switch's own settings into the controller
(`docs/seed.md`), so that the controller shows the ports as they are; a change made there has no effect on the switch.
The controller still offers settings such as VLANs, and shows them as applied: remember that they are not.

## Why it does not write

One model is an exception, as an option: a Netgear GS348T can be changed too (`docs/gs348t.md`).

Q-BRIDGE-MIB defines writable VLAN tables, but whether a model accepts writes, in which order, and whether it keeps
them differs, and neither brand's documents say. There is also nothing like Junos's `commit confirmed` to undo a change
that cuts the agent off. That needs the switch at hand.

## Proven, and not

On a RouterOS 7.25.3 CHR: ports, traffic, clients with their VLAN, spanning tree and uptime, and adoption by a UniFi
Network 10.6.109 lab controller. On a vQFX with Junos 19.4R1: interfaces, traffic and uptime. A wrong community is
reported as such.

Not proven: every physical switch, TP-Link and Netgear included; the VLAN tables and LLDP neighbours, which neither
virtual switch served (they are tested against a small SNMP agent in `tests/test_snmp.py`).

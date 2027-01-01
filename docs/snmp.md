# SNMP backend: TP-Link Omada, Netgear and others

> **Read-only by default. Showing works on older Cisco Catalysts with classic IOS; on every other switch it is a starting point.** It shows a switch in the UniFi controller; it changes one only as an option, on three kinds of switch ("Why it does not write"). It has
> shown two real Netgear GS348T (issue #109), an Aruba Instant On 1930 JL686A (`docs/aruba1930.md`), a Cisco Catalyst 3560V2 (issue #139), a 2960-X (issue #146), a [3850](#catalyst-3850-with-four-sfp-cages) and a TP-Link T1500G-8T (issue #195). **We have no report from another TP-Link or Netgear
> model yet**: it is built on the standard tables their documents list. Try it and report what you see; with a read-only community it cannot harm the
> switch.

`DEVICE_BACKEND=snmp` reads any managed switch that answers SNMPv2c with the standard MIBs: TP-Link Omada and JetStream,
Netgear smart and fully managed models, and most others. Switches without SNMP do not work, Netgear's Plus series
(GS105E, GS108E and the like; for a GS308Ev4 see `docs/netgear_web.md`) and TP-Link's Easy Smart series among them
(the latter has a backend of its own, `docs/tplink.md`).

## Setting up the switch

Turn SNMP on with a **read-only** community of your own (not `public`), accepted only from the agent's host if the
switch can do that. In an Omada controller the setting is in the site's SNMP settings; on a Netgear it is in the web
interface under System, SNMP. SNMPv2c sends the community in clear text, so keep it on a management network. SNMPv3 is not
supported yet.

**Before turning LLDP on, check the PoE ports.** The topology needs LLDP on the switch, everything else works without it. On
a Catalyst 3560V2, whose ports give at most 15.4 W (802.3af), `lldp run` put a UniFi U7 Pro (802.3at) that had run on such a port into a
restart loop. It ended with `no lldp run`; turning off only `lldp transmit` on that port did not help (issue #139). An access point
that needs more than its port can give may do the same on other switches.

## Running it

[The setup command](setup.md) asks for what it needs and writes the files. By hand, `examples/snmp.env` is a whole example:

    DEVICE_BACKEND=snmp
    DEVICE_MODEL=US24PRO2
    DEVICE_MODEL_DISPLAY=USW-Pro-24
    DEVICE_SYSID=60215
    SNMP_HOST=192.0.2.10
    SNMP_UPLINK=25

`SNMP_COMMUNITY` goes in the secrets file. The agent logs which interface became which UniFi port:

    snmp: UniFi port 1 is interface 49153 (gigabitEthernet 1/0/1)

VLAN interfaces are left out. If that is not the order on the front of the switch, or a management port is in it, name the interfaces by number:
`SNMP_PORTS=49153-49176,49177-49178`. The other settings are in `docs/deploy.md`.

When there are fewer ports than before, UniFi keeps showing the ones that are gone, empty. Forget the switch and adopt it again.

## What it shows

| In the controller | From |
|---|---|
| ports: link, speed, disabled, traffic, errors | IF-MIB |
| clients per port and VLAN | Q-BRIDGE-MIB, else BRIDGE-MIB ("Classic IOS" below) |
| spanning-tree state and cost | BRIDGE-MIB |
| aggregated ports | IEEE8023-LAG-MIB, CISCO-PAGP-MIB |
| neighbours in the topology | LLDP-MIB |
| uptime | SNMPv2-MIB |
| CPU and memory (Cisco switches, when reported) | CISCO-PROCESS-MIB, CISCO-MEMORY-POOL-MIB |
| PoE, with `SNMP_POE=1` | POWER-ETHERNET-MIB, CISCO-POWER-ETHERNET-EXT-MIB |

A table the switch does not have leaves its part empty, also when the switch ignores the request instead of saying so; the log names
that table once, and it is asked for again every 10 minutes. Cisco's tables are not asked for when the switch says it is another vendor's. Of a MAC table with more than 20,000 entries (one per VLAN on classic IOS)
only about the first 20,000 are read, and the log says so. The tables of one read have four minutes together, and the MAC table
gets no more than half of that: what is not read by then is left out, and said in the log. A switch that takes longer for the
rest counts as one that does not answer. Temperature and duplex are not read; on Cisco switches the CPU (5-minute
average from `cpmCPUTotal5minRev`) and the "Processor" memory pool (`ciscoMemoryPoolUsed` + `ciscoMemoryPoolFree`)
are read when those tables exist, and the controller's system statistics show them. By default a port counts as
SFP+ when it runs at 10G or its name says so. A 3850 can instead use the explicit map below.

**Spanning tree shows "-" on a TP-Link?** Its web interface has two settings: one for the switch (Spanning Tree, STP Config) and a Status for
each port (Port Config). A port whose Status is off takes no part, and the switch reports it as disabled. Turning it on can interrupt the
network for up to about a minute.

## Catalyst 3850 with four SFP cages

**Read-only, next release.** The map was checked on a WS-C3850-48P running IOS XE 16.12.11 with UniFi Network
11.1.65. It reported 48 copper ports and four Te cages. The Gi and mixed layouts were tested on a simulated
SNMP switch only. This reports interfaces, not the identity of the optical modules.

For one IOS XE member with 24 or 48 gigabit copper ports,
check the installed module and its native interface names against Cisco's [network module guide](https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst3850/hardware/installation/guide/b_c3850_hig/m_install_netmod.html).
For member 1 the supported layouts are

| Module | `IOSXE_SFP_PORTS` in cage order |
|---|---|
| C3850-NM-4-1G | `Gi1/1/1,Gi1/1/2,Gi1/1/3,Gi1/1/4` |
| C3850-NM-2-10G | `Gi1/1/1,Gi1/1/2,Te1/1/3,Te1/1/4` |
| C3850-NM-4-10G | `Te1/1/1,Te1/1/2,Te1/1/3,Te1/1/4` |

Match each `ifName` and `ifDescr` in IF-MIB to its actual `ifIndex`. For example, `Te1/1/3` must pair with
`TenGigabitEthernet1/1/3` even with a 1G optic. IOS XE can expose both Gi and Te names for one cage.
Select only its native interface. Leave out the management port, VLANs, port channels and other members.

List each ifIndex separately in `SNMP_PORTS`, first `Gi1/0/1` through `Gi1/0/24` or `Gi1/0/48`, then the four cages.
Use the same member number (1–8) throughout. Here are example indices for a 24-port switch with the fourth cage as uplink.
Replace them with your measurements. Choose a UniFi model that covers the whole port map.

    SNMP_PORTS=101,102,103,104,105,106,107,108,109,110,111,112,113,114,115,116,117,118,119,120,121,122,123,124,707,603,802,701
    IOSXE_SFP_PORTS=Gi1/1/1,Gi1/1/2,Te1/1/3,Te1/1/4
    SNMP_UPLINK=28

The agent reports the cages as UniFi ports 25–28 or 49–52, with media SFP for Gi and SFP+ for Te even when down.
Link speed comes from IF-MIB. Module presence follows link state, so a down port cannot tell you whether a module
is inserted. LLDP neighbours need a matching local interface name or description. PoE readings are limited to copper ports.

The agent rechecks the entire mapping on every read. A missing or duplicate name, an ifIndex change, or a second
active interface on the same cage fails the read. Check the log and verify the map again after a module or member
change. Leave `IOSXE_SFP_PORTS` unset for ordinary SNMP discovery. The map cannot be combined with the classic IOS, Aruba or Netgear control options.

## Classic IOS

For a Catalyst without IOS XE (2960, 2960-X, 3560, 3750). `snmp-server community <name> RO` is all it needs.

- **Clients:** this IOS lists only VLAN 1's clients under the plain community, and those of VLAN 4 under `<name>@4`. The agent takes the VLANs
  from CISCO-VTP-MIB and reads each one; the switch accepts these names by itself. A VLAN that does not answer is logged and tried
  again after 10 minutes. With many VLANs they take turns, so a client can show up a little later.
- **Port-channels** are shown as aggregated ports ("Link aggregation" below). Spanning-tree state is
  that of VLAN 1.
- **Port VLANs:** read from Cisco's own tables (CISCO-VTP-MIB for trunks, CISCO-VLAN-MEMBERSHIP-MIB for access ports and their voice VLAN). UniFi
  shows them only when the agent may write them into the controller: set `CONTROLLER_URL` and a login ("The controller's settings"
  below). Without it UniFi shows its own default, every VLAN on every port, whatever the switch does. Each VLAN has to be a network in UniFi.
- **`Fa0`**, the management port, is not mapped.
- **UniFi access points** are placed by the same client tables, so one in another VLAN than 1 needs them read too.

## Link aggregation

Ports the switch has bundled (LACP, and on a Catalyst also a static or PAgP channel) are shown as an aggregation. UniFi cannot make, change or undo one
on this backend.

- The clients behind it are shown on its first port with a link.
- As the uplink, name any of its ports in `SNMP_UPLINK`. While that one has no link, another port of the bundle counts.
- A port that is set up for a bundle but not taken into it is shown as an ordinary port. `show etherchannel summary` says why.

## The switch's own MAC

The UniFi devices next to the switch know it by the MAC in its LLDP frames, not by `DEVICE_MAC`. The agent reads that MAC and reports it as the
switch's `service_mac`, so the controller does not draw a second, unknown switch. `DEVICE_MAC` keeps its Ubiquiti prefix. It needs LLDP on the
switch. The switch's management address can still be listed as a client.

## The parent's port

When the neighbour on `SNMP_UPLINK` gives its port id as `Port N` (UniFi switches and switches on RTLPlayground do) or as `N`, the agent
sends `N` as `if_table.uplink_remote_port`. The controller then draws the switch under the parent on that port, also where the parent
reports no LLDP neighbour list of its own. Seen on a Catalyst WS-C3560V2 behind a GoodTop GT-ST018M on RTLPlayground: GoodTop port 7 -> Catalyst
port 46 (issue #234). A neighbour that names its port in another form, none on the uplink, or more than one neighbour on the uplink port, leaves the field out as before.

## PoE

`SNMP_POE=1` shows which ports have PoE, which of them power a device, and the switch's budget. UniFi then also offers PoE Off and
Power Cycle, and cannot leave them out. **They do nothing**, though the controller accepts them, except on an older Catalyst (`docs/catalyst-snmp.md`, "PoE") or an Aruba Instant On 1930 (`docs/aruba1930.md`) that UniFi may change: that is why it is off by default.

The watts of each port come from Cisco's own table or (on an Aruba Instant On 1930) the re-rooted RADLAN table; the standard one does not have them, so other brands show 0 W. Ports are shown as
802.3af, or as PoE+ when either table names more than 15.4 W for any port.

The switch has to say which port a PoE reading belongs to: Cisco through ENTITY-MIB, others by numbering them as their interfaces or
from 1 without a gap. Where it does not, the agent shows no PoE rather than guess. The log says how many it matched:

    snmp: PoE: 48 of the switch's 48 PoE ports matched to UniFi ports

Run on one switch: @AKASGamingYT, whose patch this follows, tried it on a Catalyst 3560V2 (issue #139). UniFi showed all 48 ports as
802.3af, the 370 W budget, and the same five powered ports and 74.5 W as the switch's own `show power inline`, with the class of each
device. The watts are what that switch set aside for a device, not what the device draws: on every port it reports the same number as
allocated and as consumed. The number can still change while a device is connected, when the device asks for another amount over LLDP.

Also on a Catalyst WS-C2960X-48LPD-L (issue #150): the watts per port and the 370 W budget, ports that only power something included.

## The controller's settings

Nothing the controller sends reaches the switch. The agent compares it with the switch's port names and disabled ports, and
logs the differences. VLANs and spanning tree are compared only if the config mentions them: this backend does not claim
them, and Network 10.6.109 then sends nothing about them. With `CONTROLLER_URL` set it writes the switch's own settings into the controller
(`docs/seed.md`), so that the controller shows the ports as they are; a change made there has no effect on the switch.
The controller still offers settings such as VLANs, and shows them as applied: remember that they are not.

**To get rid of UniFi's Update button,** set `DEVICE_VERSION` to exactly the version it offers, e.g. `7.6.11.17272`. There is no UniFi firmware on the switch, so
there is nothing to update. This worked on a Catalyst 3560V2 (issue #139).

## Why it does not write

Three are an exception, as an option: a Netgear GS348T (`docs/gs348t.md`), older Cisco Catalysts (`docs/catalyst-snmp.md`), and an HPE Aruba Instant On 1930 (`docs/aruba1930.md`).

Q-BRIDGE-MIB defines writable VLAN tables, but whether a model accepts writes, in which order, and whether it keeps
them differs, and neither brand's documents say. There is also nothing like Junos's `commit confirmed` to undo a change
that cuts the agent off. That needs the switch at hand.

### What a GS348T does

Reported by @TechieOllie in issue #109, from two GS348T that a modified dragoman changed over SNMP:

- A port that joins a VLAN is untagged in it, whatever the same write says. Which ports are tagged has to follow in a
  second write.
- A change made over SNMP has to be saved: on one switch, an untagged VLAN was lost in a reboot when it was not saved, and
  kept when it was. Writing `agentSaveConfig` (`1.3.6.1.4.1.4526.11.1.3.1`) saves everything the switch runs.
- **Never write the numbers next to it:** `.3.2` resets the switch to factory settings and `.3.10` restarts it.

## Proven, and not

On a Cisco Catalyst WS-C3560V2-48PS (IOS 15.0(2)SE11), with UniFi Network 10.6.111 on a UniFi Express 7 and dragoman 0.21.0,
reported by @AKASGamingYT in issue #139: the port map (48 ports and 4 SFP as `US48PRO2`), port states, speeds, traffic, clients,
spanning tree, uptime, the uplink found by itself, and the LLDP neighbours while LLDP was on. This IOS does not have the standard VLAN tables, so VLANs were
not compared; Cisco's own tables are read since, not yet on this switch. The controller offered an update to 7.6.11.17272 until `DEVICE_VERSION` was set to that version.

On a Cisco Catalyst WS-C2960X-48FPS-L (IOS 15.2(7)E14), reported by u/Traviscat on Reddit (issue #146): the port map, link, speed, the
clients in every VLAN, access points behind it in the right place in the topology, and a two-port LACP uplink shown as one (issue #169). The switch's own management address
can still be listed as a client. On a WS-C2960X-48FPD-L (15.2(7)E10), reported by @FostWare in the same issue: the ports' VLANs.

On two Netgear GS348T (software 1.0.0.16 and 1.0.0.43), with UniFi Network 11.1.65 on a Cloud Gateway Fiber: port states,
speeds, traffic, clients, the LLDP neighbours in the topology, and the VLANs, read back after a change (issue #109). They ran
a modified dragoman based on 0.18.0, which reads the switch through this backend. The neighbours need the fix of
#108, which is in no release up to 0.20.0. Only 16-character communities were tried.

On a TP-Link T1500G-8T, with UniFi Network 11.1.67 on a Cloud Gateway Fiber and dragoman 0.24.1, reported by @jcesclapez in issue #195: the
port map with `SNMP_PORTS=49153-49160`, link, speed, traffic, clients and the uplink. It does not have the standard VLAN tables, so VLANs are not
compared. It reported spanning tree as disabled on every port, so its other states were not seen. Versions 0.23.0 and 0.24.0 cannot read it.

On a RouterOS 7.25.3 CHR: ports, traffic, clients with their VLAN, spanning tree and uptime, and adoption by a UniFi
Network 10.6.109 lab controller. On a vQFX with Junos 19.4R1: interfaces, traffic and uptime. A wrong community is
reported as such.

Not proven: other TP-Link, Netgear and Cisco models and firmware, and link aggregation on anything but that 2960-X.

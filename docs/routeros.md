# MikroTik backend

> **Showing works on physical switches. Changes on hardware have been tried only on ports without a link.** A CRS326-24S+2Q+
> (RouterOS 7.25.2) runs it with `ROUTEROS_READ_ONLY=1` on a UDM Beast (Network 10.5.67), and so do a CRS304, two CRS305
> and a CRS309 on a UDM Pro (Network 11.1.61). An RB951G-2HnD
> (RouterOS 7.22.1) had one port's VLAN changed from Network 11.1.65. On a CRS305 (7.24.8), the agent changed
> a port's name, enabled state and loop protection without enabling VLAN filtering, and the switch undid an
> unconfirmed name change. Everything else that changes the
> switch ran against a CHR (RouterOS 7.25.3) and a UniFi Network 10.6.109 lab controller. Start read-only or in dry run, on
> a switch whose loss you can afford and that you can reach another way (serial console, or WinBox by MAC address), and
> report what you see.

`DEVICE_BACKEND=routeros` puts a MikroTik switch running RouterOS 7 behind the controller, through its REST API. SwOS has
no such API; a switch on SwOS Lite has a backend of its own (`docs/swos.md`).

## Setting up the switch

1. HTTPS with a certificate; without one RouterOS refuses normal TLS clients. In its terminal, with the switch's address:

       /certificate/add name=rest-ca common-name=rest-ca days-valid=3650 key-usage=key-cert-sign,crl-sign
       /certificate/sign rest-ca
       /certificate/add name=rest common-name=192.0.2.10 days-valid=3650 key-usage=digital-signature,key-encipherment,tls-server
       /certificate/sign rest ca=rest-ca
       /ip/service/set www-ssl certificate=rest disabled=no tls-version=only-1.2

2. A login of its own, accepted only from the agent's host:

       /user/group/add name=dragoman policy=read,write,test,api,rest-api
       /user/add name=dragoman group=dragoman address=192.0.2.5/32 password=...

3. All mapped ports in one bridge, as RouterOS sets a switch up by default. The agent never adds a port to the bridge:
   one outside it may be a way to the internet.

Take a backup first: `/system/backup/save name=before-dragoman`, and copy it off the switch.

## Running it

[The setup command](setup.md) asks for what it needs and writes the files. By hand, the least it needs is the switch and its login, here with changes off:

    DEVICE_BACKEND=routeros
    ROUTEROS_HOST=192.0.2.10
    ROUTEROS_USER=dragoman
    ROUTEROS_APPLY=0

### What it finds itself

Without `DEVICE_MAC` or `ROUTEROS_PORTS`, the agent asks the switch at its first start. It only reads.

| Setting | What it takes |
|---|---|
| `ROUTEROS_PORTS` | the Ethernet ports in the bridge: copper first, then the cages, in the order of their factory names. A port outside the bridge is left out, since it may lead to the internet |
| `ROUTEROS_BRIDGE` | the switch's only bridge, whatever its name |
| `DEVICE_MAC` | a Ubiquiti prefix and three bytes made from the switch's serial number: the same switch always gets the same one |
| `DEVICE_MODEL` and its name and `DEVICE_SYSID` | the smallest UniFi switch in the agent's list with at least as many ports |

A setting you make yourself is never replaced. **Read the log of the first start:** it says which UniFi port is which port of the switch.

It stops and says why, instead of guessing, when there are several bridges, an aggregation made by hand, more than 52 ports or no port in the bridge.

The answers are kept in `device.json` in the state folder and used from then on, so the port numbers do not move when you add a port to the bridge. To manage that port
too, set `ROUTEROS_PORTS` yourself, with the new one at the end. If the switch gets another address, change `ROUTEROS_HOST`: the agent checks that it is the same switch.
The uplink is not among them: the log says which port it is taken to be, and `ROUTEROS_UPLINK` names it for certain. Set it before you turn changes on.

### All of it by hand

`examples/mikrotik.env` is a whole example:

    DEVICE_BACKEND=routeros
    DEVICE_MODEL=US24PRO2
    DEVICE_MODEL_DISPLAY=USW-Pro-24
    DEVICE_SYSID=60215
    ROUTEROS_HOST=192.0.2.10
    ROUTEROS_USER=dragoman
    ROUTEROS_PORTS=ether1-24,sfp-sfpplus1-2
    ROUTEROS_UPLINK=25
    ROUTEROS_APPLY=0

`ROUTEROS_PW` goes in the secrets file. `ROUTEROS_PORTS` names the interfaces, UniFi port 1 first; choose a model with the
same port layout (`docs/testing.md`). The other settings are in `docs/deploy.md`. With `ROUTEROS_APPLY=0` the agent logs
what it would change and changes nothing. Set `1` once that is what you expect.

After an adoption the controller's first config is held until it matches the switch, and with `CONTROLLER_URL` set the
agent writes the switch's port settings into the controller so that it does (`docs/seed.md`). While it is held, Re-enable
and a PoE power cycle from the controller are not done either.

The port list takes a range on the last number of a name. The four lanes of a QSFP+ cage are `qsfpplus1-1-4`; one lane
alone cannot be named, since `qsfpplus1-1` reads as a range. A name without a number is one interface, so renamed ports
go in as they are: `ROUTEROS_PORTS=ether5,uplink,macmini,workstation,racksw` is five ports.

## Read-only

`ROUTEROS_READ_ONLY=1` shows the switch in the controller and never changes it: ports, traffic, clients, spanning tree and
its place in the topology. Every request that is not a read is refused inside the agent, the controller is offered no
switch feature, and the config it sends is ignored, so a port setting made there has no effect. VLAN filtering may be off,
and bonds made by hand are shown as aggregations: name their ports in `ROUTEROS_PORTS`, not the bond. PoE is not shown,
since the controller would offer to change it: `ROUTEROS_POE` is refused.

After read-only, `ROUTEROS_APPLY=1` starts as after an adoption: the controller's config is held until it matches the
switch (`docs/seed.md`), since the one it sent meanwhile may name no VLANs. `FIRST_PUSH=apply` turns that off too.

Give the login a group that cannot write, so that the switch refuses a change too:

    /user/group/add name=dragoman policy=read,test,api,rest-api

`ROUTEROS_READ_EVERY=30` reads the switch every 30 seconds in place of before every inform, for a small switch whose CPU
notices. Each reading is about ten requests on one HTTPS connection. With this setting there is half a second between them,
so that the CPU is not busy without a break.

## Transparent bridge

For a bridge that passes every VLAN without filtering, set `ROUTEROS_TRANSPARENT=1`. Leave `FIRST_PUSH=hold`.
The agent compares port names, port on/off, loop protection, edge, BPDU guard and spanning tree, including bridge
priority. The first push can finish without turning on VLAN filtering. `ROUTEROS_PROTECT` refuses a whole change
that would alter a protected port's settings. It does not stop the agent from turning on spanning tree for the
bridge or changing its priority. Either can briefly interrupt traffic on protected ports. Try a dry run before
`ROUTEROS_APPLY=1`.

The agent offers no VLANs, link aggregation or IGMP snooping in this mode. **VLAN settings in UniFi do not isolate
traffic.** Neither a change nor its rollback writes the bridge VLAN table, PVIDs, frame admission or filtering.
Map individual bridge ports, not members of a bond. If filtering is on, the agent stops applying configurations.
Seeding is off because a controller port override also sets VLANs; match any other differences by hand.
Switching into or out of this mode starts the first-push check again. Read-only takes precedence.

## What it sets

| UniFi | RouterOS |
|---|---|
| native VLAN | the bridge port's `pvid`; none: `frame-types=admit-only-vlan-tagged` |
| tagged VLANs | the port in `tagged` of each VLAN's entry in `/interface/bridge/vlan`; new entries have the comment `dragoman` |
| port name | the interface's `comment`; one that differs only by signs UniFi's name cannot have here (`"`, `;`, accents) is left |
| port disabled | the interface's `disabled` |
| edge port | `edge` `yes`, `no` or `auto` |
| BPDU guard | `bpdu-guard`; a port it closed shows as blocked, and Re-enable disables and enables the bridge port |
| loop protection | `loop-protect` on the Ethernet interface; reported and re-enabled the same way |
| link aggregation | an LACP bond `dragoman-lag<N>`, below |
| IGMP snooping | the bridge's `igmp-snooping`: on when any network has it, since RouterOS snoops a whole bridge |
| Reset Stats | `/interface/reset-counters` |
| Restart | `/system/reboot`, only with `ROUTEROS_ALLOW_REBOOT=1` and `reboot` in the login's policy |
| bridge priority | the bridge's `priority` |
| VLANs at all | the bridge's `vlan-filtering=yes`, set last |

Setting something back to its default in the controller undoes it on the switch. A mapped port is the controller's: VLANs
it carried by hand are removed once the first config is through. Everything else stays: ports not mapped, the bridge's
own membership of a VLAN, and any VLAN with a VLAN interface on the bridge keeps the bridge as a member, so
management in a VLAN goes on working. An entry of the VLAN table that you disabled stays disabled and as it is. RouterOS takes no
second entry for a VLAN beside a disabled one ("vlan already added", RouterOS 7.25.3), so when the controller wants such a VLAN on a port
nothing is sent and the log names the VLAN: enable or remove the entry on the switch, or take the VLAN off the ports in the controller.

By default, VLAN filtering that is off holds the first push, because turning it on can cut off VLANs nobody told the
bridge about. To keep it off, see [Transparent bridge](#transparent-bridge). To manage VLANs, turn filtering on yourself
with the VLAN table filled in, or set `FIRST_PUSH=apply` and let the agent do it if no ports are protected.

Not translated, and logged where the controller asks for it: forced speed, mirroring, spanning tree off on
one port (RouterOS has no such setting), spanning tree off altogether (left as it is). Not claimed, so the controller
does not offer them: isolation, storm control, DHCP snooping, egress limits, 802.1X, routing, ACLs, and PoE unless you
turn it on (below).

`DEVICE_FEATURES_OFF=igmp-snooping` leaves the bridge's own IGMP snooping setting alone. Changing it restarts the bridge's
spanning tree, so ports stop for a few seconds.

## Link aggregation

UniFi's aggregation becomes a bond in LACP mode. Its ports leave the bridge and the bond joins it, with the VLANs and
spanning-tree settings UniFi keeps on the lowest port. Set up the other end too: until it speaks LACP, only one link
of the bond carries traffic. The controller shows which links are bundled. Dissolving it puts the ports back.

A bond made by hand is never changed, and shown as an aggregation only with `ROUTEROS_READ_ONLY=1`. To manage one, put its name in `ROUTEROS_PORTS` in place of its ports.

## PoE

> **Written from MikroTik's manual and not tested**, not even on a virtual switch: a CHR has no PoE. We have no report from a real one yet. Off by default.

`ROUTEROS_POE=<watts>`, the switch's PoE budget, turns it on: the controller then shows each port's power, and can turn
PoE on (`auto-on`) or off and power-cycle a port, though never the one in `ROUTEROS_UPLINK`, where Off is logged and not done. Without it the agent neither
reads nor changes PoE. Before turning it on:

- **A port whose PoE you turned off by hand is turned on** once the first config is through, unless you set it to Off in
  the controller first: PoE is not part of the hold or of seeding.
- PoE changes are outside the rollback. If the agent or its controller is powered by a port, leave that one alone.
- A port set to `forced-on` (passive PoE) is left out altogether: UniFi has no setting for it.

## Applying

RouterOS has no transaction and saves every change at once. So before the first change the agent puts an entry named
`dragoman-rollback` in `/system/scheduler`, holding a script that restores the settings from before. The agent then makes
the changes, reads the configuration back over a new connection and, if it is right, removes the entry. If the agent
is cut off, the switch runs the script after `ROUTEROS_ROLLBACK` seconds (60). A change RouterOS refuses is undone at once, and so is one
that goes so slowly that the last ten seconds would not be left to read it back: raise `ROUTEROS_ROLLBACK` then. Where
an aggregation is involved, undoing it builds the bonds and their bridge ports again as they were.

A change is right only if the whole VLAN table is as written, ports outside `ROUTEROS_PORTS` included. While the entry is
there, after a restart of the agent too, nothing is compared or reported as applied. When the entry is gone before the agent
has an answer to removing it, the agent reads the configuration once more and reports what the switch runs then: the change, or
the settings from before.

The rollback proves that the agent still reaches the switch, not that everything behind it still works.

## Ports it must not change

Name a port that must stay as it is in `ROUTEROS_PROTECT`, by its UniFi number: `ROUTEROS_PROTECT=1,5-7`. A config that would change
anything on it is refused whole, before anything is sent, and the log says what would change. So is one that would change which ports
share its aggregation, or its place in the VLAN table where the controller cannot express it: tagged in the VLAN that is also its `pvid`, or
untagged there with `frame-types=admit-only-vlan-tagged`. Re-enable, and PoE where it is on, leave such a port alone too, and Re-enable every
port in one aggregation with it. The port that leads to the rest of the network is a good candidate: when only some of its VLANs are taken
away the agent may still reach the switch, so the rollback does not help.

What belongs to the bridge and not to a port is still changed: its priority, IGMP snooping and spanning tree. Only VLAN filtering is not
turned on while a port is protected, because that changes what every port carries. A protected port changed by hand is not put back, and
nothing else is sent until it is as the controller has it again.

RouterOS 7.17 and later takes no second entry for a VLAN. An entry of the VLAN table that names several VLANs (`vlan-ids=20,30`) is changed
in place when a push changes all of them alike. When it changes only some, the largest group that still gets the same ports stays in the entry;
the other VLANs are taken out of it and written again one at a time, and a port in those, a protected one too, loses them for a moment.
A VLAN the switch itself may be reached in, which is one with a VLAN interface on the bridge or the bridge's pvid, is the one that stays, so
management there is not cut off. When two such VLANs of one entry would have to part, nothing is sent and the log names the VLAN.
Give each VLAN an entry of its own to avoid both. Taking VLANs out of an entry has run on a virtual switch (CHR 7.25.3), on no physical one.

Run on a CHR (RouterOS 7.22.1), without UniFi: four configs that would change the protected port were refused with nothing sent, and another
port was changed and put back. Also refused was a change of another port that would have taken a protected one out of its place in the VLAN table, in
both of the cases above. The aggregation was tried on the simulated switch only.

## Drift

Once a minute the switch's configuration is compared with the controller's. A difference made by hand is logged and put
back, at most every ten minutes.

## Identity pinning

The switch's certificate is pinned on the first connection, and a different one is refused before the password is sent.
After replacing the certificate, start the agent once with `ROUTEROS_REPIN=1`.

## SFP modules

The same Ethernet monitor request that reads link rates also asks about SFP cages without a link. When RouterOS
reports a module, the agent sends its vendor, part number, revision and serial number if available. A module can
be present even with the cable unplugged. A link always counts as a module, even if a lane of a QSFP cage
has no presence flag or reports no module.

The agent also reports temperature (°C), transmit bias current (mA) and transmit and receive power (dBm) when
the module gives them. It does not request the EEPROM dump.

## Neighbours

The controller links switches by their LLDP chassis ID, which the agent reads from `/ip/neighbor/lldp` (RouterOS 7.23 and
later). An older RouterOS gives only the MAC the LLDP frames come from. On UniFi switches that is one above the chassis ID
(seen on a USW Aggregation and a US-8), so there the agent reports the MAC one below when the switch has also learned it.

The UniFi switches next to a MikroTik know it by the chassis ID in its own LLDP frames, not by `DEVICE_MAC`. The agent reports that MAC as well
(`service_mac`), so the MikroTik is drawn once, with the UniFi switches behind it under it. **Keep a Ubiquiti prefix in `DEVICE_MAC`**, as
`docs/deploy.md` advises. If you gave `DEVICE_MAC` the MikroTik's own MAC, as this guide said for versions up to 0.22.0, it goes on working; a changed
`DEVICE_MAC` is a new device, to be adopted again.

RouterOS does not say which chassis ID it sends. It is the lowest factory MAC of its Ethernet ports (`orig-mac-address`), whatever MAC the bridge has: so on
virtual switches (CHR) with 7.19.4, 7.21.2 and 7.25.3, and on a physical CRS305 and CRS326 with 7.17beta4. If a UniFi switch lists another MAC for your MikroTik as its LLDP neighbour, please report it.

## Proven, and not

On a CHR with seven ports, its management address on the bridge: adoption; seeding the controller from the switch; VLAN,
name and BPDU guard changes made in the controller; a config with access ports, trunks, a blocked port and a disabled
port, and all of it back to default; a hand-made change put back; a change refused half way, undone within 1 s; and a
change that disabled the management port itself, undone by the switch without help. Port counters, MAC table, spanning
tree, uptime, CPU and memory were read from it.

With a second CHR on two direct links: an aggregation made in the controller, both links bundled and the partner shown;
dissolving it; and the undo of a refused or cutting change while making and while dissolving one. IGMP snooping and loop
protection switched on and off; Reset Stats; LLDP neighbours; and a port that BPDU guard closed, shown as blocked in the
controller and enabled again.

On a CRS326-24S+2Q+ with `ROUTEROS_READ_ONLY=1`, presented as a USW Pro Aggregation: adoption over inform; link speeds of
SFP+ ports, counters, MAC table and temperature; a bond of two ports made by hand; the spanning tree's root and a blocked
port; and its place in the topology, between the UniFi switches at both ends. With `ROUTEROS_READ_EVERY=30` a reading took
its one 650 MHz core to 46% at most. The controller did not list the pending device under a model code it does not know
(`CRS326`).

Also with `ROUTEROS_READ_ONLY=1`, reported by their owner on Network 11.1.61: a CRS304-4XG (RouterOS 7.19.4) and two
CRS305-1G-4S+ (7.21.2) presented as a USW Flex XG, and a CRS309-1G-8S+ (7.19.4) as a USW Pro Aggregation. All were adopted
and placed under their UniFi uplink, with neighbours read the way of RouterOS before 7.23; the CRS304, with renamed ports,
was drawn between the UniFi switches at both ends.

On a CRS305-1G-4S+ (RouterOS 7.24.8), all four modules gave a vendor, part number, revision and serial number.
An inform built from that reading had all four, including one without a link; the other three links were at 10 Gb/s.
None gave optical readings, so those have been tested with sample answers only. What UniFi displays was not checked.

On an RB951G-2HnD (RouterOS 7.22.1, no hardware offload), presented as a USW Lite 8 PoE on Network 11.1.65, with its management address on
the bridge: a port with nothing plugged in was moved to another VLAN and back in the controller. Each change was read back and confirmed
within about 4 seconds, no rollback entry was left, and the router answered every ping meanwhile. The first one also wrote the VLAN table
as the agent keeps it.

The MikroTik's own LLDP MAC was read from a CHR and compared with its frames. With simulated switches on Network 10.6.109 and 11.1.65, a UniFi switch
behind one was drawn under it, on the right port, where it had been under an unknown switch before.

On a physical CRS305-1G-4S+IN and CRS326-24S+2Q+ (RouterOS 7.17beta4, `ROUTEROS_READ_ONLY=1`), `service_mac` matched the
recorded LLDP chassis ID on both switches, even though the CRS326's bridge had a different MAC. Both kept a Ubiquiti prefix in
`DEVICE_MAC`. With dragoman 0.23.0 and 0.24.1, Network 11.1.65 on a UDM Pro drew the CRS305 once under a US-8-150W, with
a US-8 below it on port 5 (`sfp-sfpplus4`). Only the CRS305 had a downstream UniFi switch in this test
([issue #200](https://github.com/wmcparla/dragoman/issues/200)).

On a CRS305-1G-4S+ (RouterOS 7.24.8) presented as a USW Flex XG to a UDM Pro (Network 11.1.65), the first push
matched with `ROUTEROS_TRANSPARENT=1`.

With the agent stopped, the same backend took an edited copy of the controller's config, not changes made in
the UI. On the unlinked cage it set a name, disabled the port, enabled it with loop protection on and returned
it to its defaults. It also set edge and BPDU guard on that port and restored them to auto and off. No BPDU
was sent to trip the guard. SSH showed the `H` flag on all five bridge ports after each change, with the 10 Gb/s uplink
forwarding and copper still the backup. For a second name change the backend exited before confirmation.
The switch's 90-second scheduler restored the name and removed itself. The configuration export matched the
original, VLAN filtering stayed off and the switch answered all 138 management pings during the test.

Not proven: traffic through a changed port, rollback of VLAN or bond changes on hardware, hardware offload after
such changes, and PoE. IGMP snooping and loop protection were set, but no multicast traffic or loop was put through them.

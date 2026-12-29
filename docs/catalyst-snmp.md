# Older Cisco Catalysts: changing one from UniFi

> **A starting point, new and off by default.** Showing one works (`docs/snmp.md`); this page is about changing it. It was written from Cisco's MIB documents. We have one report from a real switch, a 2960-X: VLANs, tagging, names and PoE worked.
> Try it on ports you can do without, and have another way into the switch, such as its console port.

The `snmp` backend (`docs/snmp.md`) only shows a switch. With `CATALYST_CONTROL=1` the controller can also change a Catalyst 2960, 3560 or 3750
with classic IOS, the X, S and C models included: VLANs per port, port on or off, port names, and PoE ("PoE", below). A Catalyst with IOS XE uses the `cisco` backend.

## Setting it up

1. Set the switch up read-only first, as in `docs/snmp.md`, and compare its ports, VLANs and clients in UniFi with the switch.
2. Save the switch's config and keep a copy of it: `write memory`, then `copy running-config flash:before-dragoman.cfg`.
3. Set `CATALYST_CONTROL=1` and `SNMP_UPLINK`, the port toward the router. Nothing is changed yet: the agent logs what it would change.
4. Make UniFi agree with the switch. With `CONTROLLER_URL` and a login (`docs/seed.md`) the agent does that; without it, set every port in
   UniFi by hand. Until they agree, the first config is held, and with
   `CATALYST_APPLY=1` **UniFi shows the switch as "Getting Ready"**. The log says what differs (`first push:`), also in a dry run.
5. Add a read-write community that only the agent's host may use, here 192.0.2.5:

       access-list 90 permit host 192.0.2.5
       snmp-server community <name> RW 90

   An access list with that number may be in use already: check with `show access-lists`. Set `CATALYST_WRITE_COMMUNITY`, then `CATALYST_APPLY=1`.
6. Change one unused port in UniFi and look at it on the switch: `show running-config interface Gi1/0/20`.

SNMPv2c sends the community in clear text, and a read-write one can change anything on the switch. Keep it on a management network.

## What it does

| In UniFi | On the switch |
|---|---|
| a native network, no tagged ones | an access port in that VLAN |
| tagged networks | a trunk with those VLANs; the native network is its native VLAN |
| the only tagged network is the port's voice VLAN | stays an access port with a voice VLAN |
| port disabled, name | `shutdown`, `description` |

- **VLANs are not made or deleted.** A network whose VLAN the switch does not have is left out, and a port whose native network is such a VLAN
  is refused: make it on the switch first (`vlan 30`).
- **Ports in a port-channel** stay as they are on the switch, whatever UniFi shows.
- **The uplink** keeps the tagged VLANs it has. More can be added.
- **A trunk that allows every VLAN** keeps doing so while UniFi has all the switch's VLANs on it.
- Port settings such as `spanning-tree portfast` are not touched. A port that becomes a trunk keeps them.

## What it refuses

A config is refused whole, and the log says why:

- any switch that does not say it is one of these Catalysts
- turning off the uplink, changing its untagged VLAN, making it a trunk, or an uplink without a link
- any change to a port in `CATALYST_PROTECT`
- changing the untagged VLAN, the kind (access or trunk), the state or the PoE of more than `CATALYST_MAX_PORTS` ports at once
- switching off the uplink's PoE: leave it on in UniFi
- a changed port without an untagged VLAN

Every change is read back. If it did not take, the old settings are written back.

## PoE

With `SNMP_POE=1` as well, UniFi's PoE setting and Power Cycle work. Confirmed on one real switch, a 2960-X (issue #163).

- **PoE off** is `power inline never`. On again brings back how the port gave power before the agent switched it off, for example `static`.
- **Power Cycle** takes the power away for 5 seconds. The port is written down first, so if the agent or the connection stops in between, the power comes
  back as soon as the agent reaches the switch again. If it cannot, the log warns: check with `show power inline`, and bring it back with
  `power inline auto` on the port.
- Neither is done on the uplink, on a port in `CATALYST_PROTECT`, in a dry run, or while the first config is held. Power Cycle also leaves ports in a
  port-channel alone.
- **Turning this on, or updating from 0.23.0 with it on, holds the next config once**, until UniFi agrees with the switch: UniFi says "on" for every port, and
  a port with `power inline never` must not get power because of that. With `CONTROLLER_URL` the agent sets those ports to off in UniFi; without it, do that
  yourself. UniFi says "Getting Ready" until then.

## Saving

**A change is lost when the switch restarts, unless it is saved.** That is also the way back: until you save, a restart brings back the old config.
Save with `write memory` once it works. With `CATALYST_SAVE=1` the agent saves after every confirmed change, and once when it
first agrees with UniFi. That saves everything the switch runs, what was changed by hand included.

## Proven, and not

On a Catalyst WS-C2960X-48LPD-L (IOS 15.2(7)E14) with 0.23.0-rc.3, reported by u/Sumpkit on Reddit (issue #149): the switch's settings copied into UniFi, and port
names, VLANs and tagging changed in UniFi reaching the switch. With 0.24.0-rc.1 also PoE off and on, and a Power Cycle, after which an access point came back (issue #163).

On a simulated switch: every change above, and that a change that fails at any step is undone. With lab controllers (Network 10.6.109 and 11.1.65)
and that switch: a VLAN, a trunk and a name set in UniFi reach it. So do PoE off and Power Cycle, and a port with PoE off on the switch stays off and is shown so. Not reported yet: turning a port off, saving,
a change undone on a real switch, VTP domains, private VLANs, stacks, the 3560 and 3750.

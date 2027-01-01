# Juniper backend

> **Showing works on two real EX2300-C-12P and one EX3400-24P. Of the changes, VLANs have been set on the two EX2300-C-12P; the
> rest was done on a virtual Juniper only** (a vQFX, Junos 19.4R1), and the EX3400-24P ran read-only
> ([what is proven](#proven-and-not)). Field names may differ on other models and releases. Start in dry run, on a switch whose
> loss you can afford and that you can reach over its console, and report what you see.

`DEVICE_BACKEND=junos` puts a Juniper EX or QFX behind the controller, over NETCONF. It needs the ELS command line
(`interface-mode`, `vlans` with `family ethernet-switching`): EX2300, EX3400, EX4300, EX4400, EX4600, QFX5100 and later.
The older EX2200, EX3200, EX3300, EX4200, EX4500, EX4550, EX6210 and EX8200 are refused at the first read.

## Setting up the switch

A login for the agent, and NETCONF:

    set system services netconf ssh
    set system login user dragoman class super-user authentication plain-text-password
    commit

`super-user` may do everything. A narrower class was enough on two EX2300-C-12P (Junos 18.2 and 20.4) for all readings but PoE, which
was not tried, and for VLAN changes:

    set system login class dragoman-write permissions [ view view-configuration configure ]
    set system login class dragoman-write allow-configuration-regexps [ "interfaces .*" "vlans .*" "protocols rstp .*" "protocols layer2-control .*" ]
    set system login user dragoman class dragoman-write

The switch then refuses anything else, such as a change to its routes or host name. Reset Stats and Restart were not tried with it
and probably need more permissions. For a dry run, a class with `permissions [ view view-configuration ]` is enough.

Manage the switch through its management port (`me0`, `em0` or `vme`) if you can: then nothing the agent changes on a
port can cut off its own access.

## Running it

[The setup command](setup.md) asks for what it needs and finds the ports. By hand, `examples/juniper.env` is a whole example:

    DEVICE_BACKEND=junos
    DEVICE_MODEL=US24PRO2
    DEVICE_MODEL_DISPLAY=USW-Pro-24
    DEVICE_SYSID=60215
    JUNOS_HOST=192.0.2.10
    JUNOS_USER=dragoman
    JUNOS_PORTS=ge-0/0/0-23,xe-0/1/0-1
    JUNOS_UPLINK=25
    JUNOS_APPLY=0

`JUNOS_PW` goes in the secrets file. `JUNOS_PORTS` names the interfaces, UniFi port 1 first: Junos counts from 0, so
`ge-0/0/0` is UniFi port 1. The other settings are in `docs/deploy.md`. With `JUNOS_APPLY=0` the agent logs what it would
change and changes nothing. Set `1` once that is what you expect.

With `JUNOS_READ_ONLY=1` the agent only ever shows the switch (`JUNOS_APPLY` and `JUNOS_ALLOW_REBOOT` must be `0`): UniFi is not offered VLANs or
spanning tree, and Reset Stats and Restart do nothing.

After an adoption the controller's first config is held until it matches the switch, and with `CONTROLLER_URL` set the
agent writes the switch's port settings into the controller so that it does (`docs/seed.md`). A port that is on but in no
VLAN has no equivalent in UniFi and must be set by hand on one side.

## What it sets

| UniFi | Junos |
|---|---|
| a network the switch lacks | `vlans unifi-<id> vlan-id <id>`; a VLAN that exists keeps its name |
| native VLAN alone | `interface-mode access` and that VLAN |
| native and tagged VLANs | `interface-mode trunk`, `native-vlan-id`, and every VLAN as a member |
| no VLAN at all | a trunk of the VLAN `unifi-blocked` alone (the highest free id), since Junos refuses a trunk without one |
| port name, port disabled | the interface's `description` and `disable`; a description that differs only by signs a name cannot have here (`"`, `;`, accents) is left |
| spanning tree | `protocols rstp interface`, with `disable` where it is off |
| edge port | `edge`; "auto" means an access port is an edge and a trunk is not |
| bridge priority | `protocols rstp bridge-priority` |
| BPDU guard | `protocols layer2-control bpdu-block interface`; a port it shut shows as blocked in the controller |
| Reset Stats | the ports' counters are cleared |
| Restart | the switch restarts a minute later, only with `JUNOS_ALLOW_REBOOT=1` |

A port BPDU guard shut opens again when guard is turned off for it in the controller, or with `clear error bpdu interface`
on the switch. The controller's Re-enable does not reach it: that needs loop protection, which this backend does not have.
A switch-wide `protocols rstp bpdu-block-on-edge` is not read, so its ports look unguarded here.

**A trunk with `vlan members all` gets a list instead.** UniFi has no "all": a port that allows every network is sent as the list of
your networks. When that leaves out no VLAN the switch has, it counts as harmless and is sent with the first change, the uplink
included, even with `FIRST_PUSH=hold`. Nothing is cut off by it, but a VLAN you make on the switch later is not carried
on that trunk until it is a network in UniFi too, and adding it to the trunk by hand is put back (Drift, below). Make the network in
UniFi first. No setting leaves one port's VLANs alone.

Setting something back to its default in the controller undoes it on the switch; a VLAN the agent made stays defined.
The rest of the configuration stays as it is. The factory's DHCP client on a port is removed when the port becomes a
switch port, but a port with an address of its own is a routed port and the config is refused. On a switch running MSTP or
VSTP the agent leaves spanning tree alone. A setting that comes from a group or an interface range cannot be removed on
the port: the change is then not confirmed, and Junos undoes it.

Not translated, and logged where the controller asks for it: forced speed, link aggregation, mirroring, spanning
tree off altogether. PoE is only shown, with `JUNOS_POE=1`
(below). Not claimed, so the controller does not offer them: isolation, storm control, IGMP and DHCP
snooping, egress limits, 802.1X, routing, ACLs.

## PoE

`JUNOS_POE=1` shows each port's PoE state, class and watts, and the switch's budget. UniFi then also offers PoE Off and Power
Cycle, and cannot leave them out. **They do nothing**: that is why it is off by default.

## Link aggregation

An aggregated interface (`ae0`) is shown on its member ports, with what LACP says of each: `ae0` is UniFi's aggregation 1.
Its clients are on its lowest port, its VLANs and spanning-tree state on every member. It is never changed.

**With `JUNOS_APPLY=1`, one member port in the port map stops every change to the switch**, not only that port's: the agent logs
`REFUSED` and sends nothing. The ports it finds by itself include the members, so set `JUNOS_PORTS` by hand and leave them out.

UniFi Network 11.1.65 marked the member ports but did not list the aggregation. The likely reason is that the controller
computes this from its own port settings, so it shows only what was configured in UniFi (`docs/cisco.md`).

## Applying

The agent locks the candidate configuration (it refuses to start while somebody else is editing), loads its changes and
commits them with `commit confirmed`. It then reads the configuration back over a new connection and confirms the
commit if it is right. The time for that starts when the commit is done, which can take a switch minutes. If it cannot, Junos goes back to the old configuration after `JUNOS_ROLLBACK` minutes (2; the vQFX
took one minute longer than asked). Until then the agent sends nothing more, because any commit would confirm the bad
one, and reports nothing as applied, after a restart of the agent too (`junos-pending.json` in the state directory): do
not commit by hand either in that time. A change Junos refuses is discarded and never committed.

## Drift

Once a minute the committed configuration is compared with the controller's. A difference made by hand is logged and put
back, at most every ten minutes.

## Neighbours

The UniFi switches next to a Juniper know it by the chassis ID in its own LLDP frames, not by `DEVICE_MAC`. The agent reads that
MAC (`get-lldp-local-info`, `show lldp local-information`) and reports it as `service_mac`, so the controller draws the switch
once, on its parent's port. Without it the switch was drawn under the right parent but on no port. It needs LLDP on the switch;
a view-only login may read it.

The spanning tree's root and the switch's own bridge priority are read with `get-stp-bridge-information` (`show spanning-tree
bridge`). The controller then shows the real root, and a Juniper only when it is the root, with the agent's MAC. Before, every
Juniper showed as a root at priority 32768, whatever its tree said. Without spanning tree nothing is reported; a view-only login
may read it.

The brief neighbour list (`get-lldp-neighbors-information`, `show lldp neighbors`) has no port ID for a neighbour that also
sends a port description, so a UniFi neighbour showed its port's name instead of `Port 25`. For those neighbours the agent
asks that interface (`get-lldp-interface-neighbors`, `show lldp neighbors interface`): one RPC for the interface, however many
neighbours it has, when one first shows and then every ten minutes. If that fails, the port ID it had stays. Neighbours that
the brief list gives a port ID for cost nothing more.

One read of the switch, with its login and all these RPCs, has four minutes. A switch that takes longer counts as not
answering: the last port table is reported, and the next read starts again.

## Identity pinning

The switch's SSH host key is pinned on the first connection, and a different one is refused before the password is sent.
After replacing the switch, start the agent once with `JUNOS_REPIN=1`.

## Proven, and not

On the vQFX, through the lab controller: adoption; seeding the controller from the switch; a VLAN and name change; a
config with access ports, trunks, a blocked port, a disabled port and one without spanning tree, and all of it back to
default; a syntax error and a refused commit, both leaving the switch as it was; and a change that deleted the agent's own
management address, undone by Junos without help.

On its live ports, by running this backend without a controller: link, speed, counters, a learned client, LLDP neighbours,
and spanning tree blocking one side of a loop; BPDU guard set, reported on that loop, and removed; Reset Stats; Restart.

On two physical EX2300-C-12P, Junos 18.2R3-S2.9 and 20.4R3-S2.6, in dry run (`JUNOS_APPLY=0`) with a view-only login, through
UniFi Network 11.2.51, each behind a UniFi switch: adoption; reading the ports (copper and SFP+), clients and LLDP neighbours;
seeding the controller from the switch; the switch drawn on its parent's port once `service_mac` was sent; and each UniFi
neighbour's port ID (`Port N`) read from `get-lldp-interface-neighbors`.

On the same two switches with `JUNOS_APPLY=1` (dragoman 0.26.0), managed over their own uplink with the narrower login class above:
the VLANs they lacked were made, the uplink's `vlan members all` became a list (31 lines on the 20.4 one, and management stayed up), and the
VLAN of an access port was changed on copper ports (18.2) and on an SFP+ port (20.4). Every change was confirmed on
the switch, and the next comparisons found nothing to change. From sending to confirmed, two lines took 22 s on 18.2 and 54 s on 20.4, and 31 lines took 48 s on 20.4.
If a change on your switch is not confirmed in time, raise `JUNOS_ROLLBACK`.

On a physical EX3400-24P, Junos 24.4R1-S3.6, with `JUNOS_READ_ONLY=1` and `JUNOS_POE=1`, through UniFi OS Server 6.0.24 with
UniFi Network 11.1.65: PoE and watts per port; port speeds; and the members of link aggregations marked. The VLAN columns showed
UniFi's defaults, as expected when it is offered no VLANs.

Not proven: on a physical switch, any change but those above (port names, ports turned off, spanning tree, BPDU guard, Reset Stats, Restart) and Junos undoing one that was
not confirmed; static aggregations on a physical switch; that BPDU guard cuts the link (the vQFX reported the error and left the port up);
half duplex, and changes on Junos releases other than 18.2, 19.4 and 20.4. Versions up to 0.12.0 showed no spanning-tree role or state on
any port, because this Junos names those fields differently.

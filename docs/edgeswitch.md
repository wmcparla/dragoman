# Ubiquiti EdgeSwitch backend

> **A starting point. Showing has run on one real switch**, an ES-16-XG on firmware 1.12.2 (issue #83). **Changing has never run on
> a real one**, only on a simulated switch. Its commands are from Ubiquiti's command reference. Read "Trying it safely" first, and
> use a switch whose loss would not hurt.

`DEVICE_BACKEND=edgeswitch` logs in to an EdgeSwitch over SSH, reads it with `show` commands, and shows it in the UniFi
controller. With `EDGESWITCH_APPLY=1` it also sets VLANs, port names, and ports on or off. The switch keeps its EdgeSwitch
firmware. It is meant for the models with the full command line: ES-8-150W,
ES-12F, ES-16-150W, ES-16-XG, and the ES-24 and ES-48 families. The EdgeSwitch X models (ES-5XP, ES-8XP, ES-10XP) run other
software and are not supported.

## Setting up the switch

SSH must be on (`ip ssh server enable`, or the web page). Make a login of its own for the agent if you can. If the switch asks
for a password after `enable`, give it to the agent as `EDGESWITCH_ENABLE_PW`: log in with an SSH client and type `enable` to
see. The agent sends it once per login and does not try again when it is refused.

The agent also accepts the SSH algorithms of old firmware (SHA-1 key exchange, CBC ciphers), after the current ones. Keep the
switch's management on a network you trust.

## Running it

    DEVICE_BACKEND=edgeswitch
    DEVICE_MODEL=USXG
    DEVICE_MODEL_DISPLAY=US-16-XG
    EDGESWITCH_HOST=192.0.2.10
    EDGESWITCH_USER=dragoman
    EDGESWITCH_UPLINK=16

`EDGESWITCH_PW` and `EDGESWITCH_ENABLE_PW` go in the secrets file (`examples/edgeswitch.env`). The other settings are in
`docs/deploy.md`. The controller draws the ports of the model in `DEVICE_MODEL`, and these UniFi switches have the same ones:

| EdgeSwitch | `DEVICE_MODEL` | `DEVICE_MODEL_DISPLAY` |
|---|---|---|
| ES-16-XG | `USXG` | US-16-XG |
| ES-8-150W | `US8P150` | US-8-150W |
| ES-16-150W | `US16P150` | US-16-150W |
| ES-24-250W | `US24P250` | US-24-250W |
| ES-24-500W | `US24P500` | US-24-500W |
| ES-48-500W | `US48P500` | US-48-500W |
| ES-48-750W | `US48P750` | US-48-750W |

With the container on a Docker bridge network, the controller shows the container's own address (172.18.0.2, say). That is
harmless: adoption works without it. To show an address the controller can reach, set `DEVICE_IP` (`docs/deploy.md`).

The agent logs its port map, every port from `0/1` up:

    edgeswitch: UniFi ports 1 to 16 are 0/1, 0/2, ... 0/16

To choose them yourself, set `EDGESWITCH_PORTS`, for example `0/1-8,0/16`. Set `EDGESWITCH_UPLINK` to the UniFi number of the
port that leads to your router. Without it the agent takes the port with the most clients, which may be one with an access
point: the controller then draws the switch behind that.

## What it shows

| In the controller | From |
|---|---|
| ports: link, speed, duplex, disabled | `show port all` |
| port names, only with `CONTROLLER_URL` set | `show interfaces description`, else `show interfaces status all` (cut at 28 characters) |
| which ports are SFP cages | the model in `show version`; for an unknown model, the module in `show interfaces status all` |
| traffic | `show interface counters` |
| clients per port and VLAN | `show mac-addr-table` |
| spanning tree: role, forwarding or blocked | `show spanning-tree mst port summary 0 all`; where the firmware refuses it (1.12.2 does), `show spanning-tree`, which lists only the active ports |
| neighbours in the topology | `show lldp remote-device all` |
| uptime | `show sysinfo` |
| temperature (the hottest sensor's) and fan level | `show environment` |

The clients of a link aggregation (`show port-channel all`) are shown on its first port with a link. A command the switch
refuses leaves its part empty and is logged once; only `show port all` is required. PoE, errors, drops, CPU,
memory and aggregations as such are not read, and an SFP cage is shown as SFP+ even if it only does 1 Gbit/s. The agent reads
the switch before every inform, about every 15 to 35 seconds as the controller asks, over a new login each time.

## Where the agent may run

> **After a lockout, only turning the switch off and on brings it back.** By itself the agent protects **only the uplink**: its
> link, its untagged VLAN and the VLAN the switch is managed in. Every other port is the controller's to change.

So the machine that runs the agent, the UniFi controller, and everything between them and the switch must reach the switch through
the uplink (`EDGESWITCH_UPLINK`), in a VLAN that stays on it. If one of them has to be on another port, name that port in
`EDGESWITCH_PROTECT`, e.g. `EDGESWITCH_PROTECT=3,5-7`. A config that would change anything on it (VLANs, name, off or on) is then
refused whole, with the reason in the log. A new network in UniFi is a change too: it is tagged on every port that allows all VLANs.

## Trying it safely

1. Run it with `EDGESWITCH_READ_ONLY=1` and compare what it shows with the switch.
2. Take a backup of the switch's configuration, save it on the switch (`write memory`), and make sure that you can get to the
   switch to turn it off and on: that brings back what was saved last.
3. Take `EDGESWITCH_READ_ONLY` out: a dry run. The log must say `nothing to change`, or `the controller's config matches`. If it
   says `HOLDING`, set the ports it names in UniFi as they are on the switch.
4. In UniFi, change the VLAN of **a port that does not matter, with nothing plugged in**. Read the `would send` lines in the log.
5. Set `EDGESWITCH_APPLY=1` and `EDGESWITCH_SAVE=0`. Every change is then gone after the switch is turned off and on.
6. After the change compare `show interfaces switchport` with UniFi. When you trust it, take `EDGESWITCH_SAVE` out.

## What it sets

| UniFi | On the switch |
|---|---|
| native VLAN | `vlan pvid`, `vlan participation include`, `no vlan tagging`; the VLANs it replaces are set to `vlan participation exclude` |
| tagged VLANs | `vlan participation include`, `vlan tagging` |
| no native VLAN, only tagged ones | the same, with `vlan acceptframe vlanonly` |
| a new network | `vlan <id>` in `vlan database`, up to 255 of them, 2 to 4093 |
| port name | `description`, up to 64 characters, without `'`, `!` and `|`. A port with UniFi's default name keeps the switch's |
| port disabled | `shutdown` |

Not translated, and not offered to the controller: spanning tree, link aggregation, forced speeds, PoE, Restart, Reset Stats. VLANs
that UniFi does not have stay on the switch. The controller still shows some of these settings, and shows them as applied.

A config is refused whole, with the reason in the log, when

- the agent does not know the uplink for sure: `EDGESWITCH_UPLINK` is not set, or that port has no link;
- it would switch the uplink off, change its untagged VLAN or take the management VLAN (`show network`) from it, or change a port in
  `EDGESWITCH_PROTECT`;
- it would change the VLANs of a port in access or trunk mode. The agent sets them in general mode, the factory setting: set
  `switchport mode general` on the port, and its VLANs in that mode, first;
- a mapped port is in a link aggregation or is a mirror port (map the others with `EDGESWITCH_PORTS`), or UniFi puts one in an
  aggregation;
- a port would have no VLAN at all, or there would be a VLAN the switch cannot have;
- the same config failed on the switch before.

## Applying

- Before the first command the settings are read again. If they are not the ones that were compared, nothing is sent.
- VLANs are made first. A port joins its new untagged VLAN before it leaves the old one; one that is disabled goes off first.
- After the last command everything is read back over a new login. Only when it is right is it saved (`write memory confirm`),
  unless `EDGESWITCH_SAVE=0`. Saving stores everything the switch runs, including changes made by hand and not saved.
- When it is not right, or the switch refused a command, the ports are put back as they were, the VLANs just made are deleted, and
  nothing is saved. Only a port name stays. The same config is not sent again until it is changed in UniFi.
- When the switch cannot be reached, nothing is saved and the log says that turning it off and on brings its saved settings back. The
  agent remembers the change, also when it is restarted, and finishes or undoes it before anything else.
- Every minute the settings are compared again. What was changed by hand is set back to UniFi's, at most every 10 minutes.

In a dry run, and with `EDGESWITCH_READ_ONLY=1`, the code sends no command but `show ...`, `enable` and `terminal length 0`. The
read-only mode offers the controller no VLANs, compares its config with the switch (spanning tree too) and logs the differences.
With `CONTROLLER_URL` set the agent writes the switch's own settings into the controller (`docs/seed.md`).

## Proven, and not

On a real ES-16-XG with firmware 1.12.2, dragoman 0.17.0 was adopted by a UniFi OS console as a `USXG` (issue #83). It showed the
ports, the links and speeds of an SFP+ and a copper port, a client, traffic and uptime. Spanning tree stayed empty, as the
switch refuses the port summary. Reading it from `show spanning-tree`, and the temperature and fans, came after that: both
read that switch's output correctly, but have not run on it yet.

The parsers read whole recordings correctly:

- from that ES-16-XG on 1.12.2: `show interfaces switchport` (every port in general mode, VLAN 1 only), `show interface
  counters`, `show mac-addr-table` and `show lldp remote-device all`;
- from an ES-16-XG on 1.7.4, published by the Ansible project (`NOTICE`): `show interfaces status all`, `show interfaces
  description`, `show version`, `show sysinfo`, and `show interfaces switchport` with ports in general mode;
- from a Broadcom ICOS switch, which has the same command line, published by ntc-templates (`NOTICE`): the MAC table and the
  LLDP neighbours.

The layouts of `show port all` and `show port-channel all` are from switches on 1.8.0 and 1.7.1 in Ubiquiti's forum; that of
the spanning tree port summary is from the command reference alone. The SSH login, `enable`, the pager and refused
commands ran against a small SSH server (`tests/test_edgeswitch.py`).

That stand-in, posing as an ES-16-XG with moving counters, was also adopted by a self-hosted controller (Network 10.6.109) as
a `USXG`: it drew the twelve SFP+ and four copper ports, and showed the links, speeds, clients, neighbours, a blocked port and
steady traffic rates as the stand-in had them.

Changing has run only on a simulated ES-16-XG (`tests/edgeswitch_sim.py`), whose commands do what Ubiquiti's reference says. From
Network 11.1.65 (UniFi OS Server) it was adopted on dragoman 0.17.1 and upgraded in place. A new network, a port in it with a name, and
a disabled port were then logged in a dry run, applied, read back, saved, and set back again.

Not proven: any change on a real switch, any other real model, a port-channel with members, ports in access and trunk mode, seeding with
`CONTROLLER_URL`, and the drawing of the other models above.

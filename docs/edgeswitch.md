# Ubiquiti EdgeSwitch backend

> **Read-only, and a starting point: it has run on one real switch**, an ES-16-XG on firmware 1.12.2 (issue #83). Its parsers
> were written from recorded output of other people's switches and from Ubiquiti's command reference. It never changes the
> switch. Reports from other models are what this backend needs next.

`DEVICE_BACKEND=edgeswitch` logs in to an EdgeSwitch over SSH, reads it with `show` commands, and shows it in the UniFi
controller. The switch keeps its EdgeSwitch firmware. It is meant for the models with the full command line: ES-8-150W,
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
| port names, only with `CONTROLLER_URL` set (below) | `show interfaces description`, else `show interfaces status all` (cut at 28 characters) |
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

## The controller's settings

Nothing the controller sends reaches the switch: the code sends no command but `show ...`, `enable` and `terminal length 0`
(which turns paging off for that login only). The agent compares the controller's config with the switch's port names and
disabled ports, and logs the differences. VLANs (`show interfaces switchport`) and whether a port takes part in spanning tree
are compared only if the config mentions them: this backend does not claim them. With `CONTROLLER_URL` set it writes the
switch's own settings into the controller (`docs/seed.md`), so that the controller shows the ports as they are. The controller
still offers settings such as VLANs, and shows them as applied: remember that they are not.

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

Not proven: any other real model, a port-channel with members, ports in access and trunk mode, seeding with
`CONTROLLER_URL`, and the drawing of the other models above.

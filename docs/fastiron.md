# Brocade and Ruckus ICX backend (FastIron)

> **Read-only, and a starting point: one real switch has run it**, an ICX7250-24P on FastIron 08.0.95 (#57). There is no
> virtual ICX to test on, so its parsers were written from recorded output of other switches (FastIron 08.0.30 to
> 08.0.90). It never changes the switch. If you have another ICX, a report of what it shows is what it needs next.

`DEVICE_BACKEND=fastiron` logs in to a Brocade or Ruckus ICX over SSH, reads it with `show` commands, and shows it in
the UniFi controller. It is meant for the ICX6430, 6450 and 6610 on 08.0.30, which have no API, as much as for the
ICX7000 series. A switch without SSH set up can be shown over SNMP instead (`docs/snmp.md`).

## Setting up the switch

Turn SSH on and make a login for the agent:

    configure terminal
    crypto key generate rsa modulus 2048
    username dragoman password <password>
    aaa authentication login default local
    write memory

The backend needs `show running-config vlan`. If the login starts at the user level (the prompt ends in `>`), the agent
types `enable`; give it that password as `FASTIRON_ENABLE_PW` if the switch asks for one. An `enable` that asks for a
user name is not supported: let the login start privileged (`aaa authentication login privilege-mode`). Whether a login with
fewer rights can read everything the agent needs was not tried.

08.0.30 only speaks SSH algorithms that are switched off elsewhere for their age (SHA-1 key exchange, CBC ciphers). The
agent accepts them for this backend, after the current ones, so a newer release does not use them. Keep the switch's
management on a network you trust.

## Running it

    DEVICE_BACKEND=fastiron
    DEVICE_MODEL=US24PRO2
    DEVICE_MODEL_DISPLAY=USW-Pro-24
    DEVICE_SYSID=60215
    FASTIRON_HOST=192.0.2.10
    FASTIRON_USER=dragoman
    FASTIRON_UPLINK=25

`FASTIRON_PW` and `FASTIRON_ENABLE_PW` go in the secrets file (`examples/icx.env`). The agent logs its port map:

    fastiron: UniFi ports 1 to 28 are 1/1/1, 1/1/2, ... 1/2/4

It holds every port but the stacking ones. If that is not what you want, name them: `FASTIRON_PORTS=1/1/1-24,1/2/1-4`. The
other settings are in `docs/deploy.md`.

Set `FASTIRON_UPLINK` to the UniFi number of the port that leads to your router. Without it the agent takes the port with the
most clients, which may be one with an access point: the controller then draws the switch behind that.

The controller draws the ports of the model in `DEVICE_MODEL`. A USW Pro 24 has two SFP+ cages, so of an ICX7250-24P's
eight it draws two; all eight are in its list of SFP ports.

## What it shows

| In the controller | From |
|---|---|
| ports: link, speed, duplex, disabled, name, traffic, errors | `show interfaces` |
| spanning tree: forwarding or blocked | `show interfaces` |
| clients per port and VLAN | `show mac-address` |
| neighbours in the topology | `show lldp neighbors detail` (needs `lldp run` on the switch) |
| uptime | `show version` |
| PoE, with `FASTIRON_POE=1` | `show inline power` |

The clients of a link aggregation are shown on its first port with a link. A command the switch refuses leaves its part
empty and is logged once. Temperature, CPU, memory, the spanning-tree root port and aggregations as such are not read. It
reads the switch before every inform, about every 15 to 35 seconds as the controller asks, over a new login each time: the
controller works the traffic rates out from the counters of two informs, and shows 0 when they have not moved.

## PoE

`FASTIRON_POE=1` shows which ports have PoE, the watts each draws and the switch's budget. It is off by default, because
UniFi cannot show PoE without offering to change it: a port's PoE Off and its Power Cycle are then in the controller, which
accepts them, and **they do nothing**. A device you power-cycle there keeps running. The agent logs each one it did not do.

Every PoE port is shown as PoE+ (802.3at), also one that can do more. Voltage and current are not in the switch's answer and are left
out; the class is reported, but Network 10.6.109 did not show it anywhere we looked. A switch without PoE, or one that
refuses the command, is shown as without the setting.

## The controller's settings

Nothing the controller sends reaches the switch: the code sends no command but `show ...`, `enable` and
`skip-page-display`. The agent compares the controller's config with the switch's port names and disabled ports, and logs the
differences. VLANs (`show running-config vlan`), BPDU guard and spanning tree are compared only if the config mentions them: this
backend does not claim them, and Network 10.6.109 then sends nothing about them. With `CONTROLLER_URL` set it writes the switch's
own settings into the controller (`docs/seed.md`), so that the controller shows the ports as they are. The controller
still offers settings such as VLANs, and shows them as applied: remember that they are not.

## Why it does not write yet

FastIron has no `commit confirmed`. A change that cuts the agent off would have to be undone by something on the
switch, such as a scheduled `reload` without `write memory`, and that needs somebody with the switch to work out and
to test.

## Proven, and not

The parsers read whole recordings published by the ntc-templates project (`NOTICE`): `show interfaces` of a 24-port
switch and of a stack, `show interfaces brief` of five switches, MAC tables in both layouts, LLDP neighbours, VLANs and
versions. Every port, address and neighbour in them is found, and where two commands of one stack show the same 84
ports, they agree on link, state and speed. The SSH login, with 08.0.30's algorithms, `enable`, the pager and a changed host key,
ran against a small SSH server (`tests/test_fastiron.py`).

On a real ICX7250-24P (08.0.95q, dragoman's first ICX, reported in #57 by @Barrel0Memes97) with a self-hosted UniFi OS Server: the
login, adoption, the port map, links and speeds, clients, traffic totals and, since 0.17.0, traffic rates. The parsers read its
`show inline power` and `show lldp neighbors detail` right.

PoE reads the output of that switch and two samples in Ruckus's manuals (08.0.30 and 08.0.70), and was shown in a lab controller from a
stand-in for the switch; nobody has run it with `FASTIRON_POE=1` on a real one yet. No sample shows a port with PoE switched off, one
denied power or a stack of several units.

Not proven: any other model, and FastIron 09 and 10. Up to 0.16.0 every rate the controller showed for that switch was 0, because it was
read less often than the controller hears from the agent; read before every inform, the rates follow the traffic.

# MikroTik backend

> **A starting point, tested on a virtual MikroTik only.** It ran against a CHR (RouterOS 7.25.3) and a UniFi Network
> 10.6.109 lab controller. No physical MikroTik has run it. Start in dry run, on a switch whose loss you can afford and
> that you can reach another way (serial console, or WinBox by MAC address), and report what you see.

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
agent writes the switch's port settings into the controller so that it does (`docs/seed.md`).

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
management in a VLAN goes on working.

VLAN filtering that is off holds the first push, because turning it on can cut off VLANs nobody told the bridge about.
Turn it on yourself with the VLAN table filled in, or set `FIRST_PUSH=apply` and let the agent do it.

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

A bond made by hand is never changed. To manage one, put its name in `ROUTEROS_PORTS` in place of its ports.

## PoE

> **Written from MikroTik's manual and never run on a switch**, not even a virtual one: a CHR has no PoE. Off by default.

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
there, after a restart of the agent too, nothing is compared or reported as applied.

The rollback proves that the agent still reaches the switch, not that everything behind it still works.

## Drift

Once a minute the switch's configuration is compared with the controller's. A difference made by hand is logged and put
back, at most every ten minutes.

## Identity pinning

The switch's certificate is pinned on the first connection, and a different one is refused before the password is sent.
After replacing the certificate, start the agent once with `ROUTEROS_REPIN=1`.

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

Not proven, because a CHR has none of it: anything on a physical switch, link speeds, SFP ports, hardware offload (check
the `H` flag in `/interface/bridge/port/print` after the first apply), temperature, PoE, and how fast a small switch's
CPU answers. IGMP snooping and loop protection were set, but no multicast traffic or loop was put through them.

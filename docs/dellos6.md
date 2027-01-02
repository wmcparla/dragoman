# Dell N-Series backend (DNOS 6)

> **Works on three switches, and much of it is not proven yet.** It runs on an N2048P (6.7.1.28) with UniFi Network 11.1.69 on a Cloud Gateway Ultra. Showing it works, and once the controller's
> config was edited to match the switch, there was nothing to change. These changes ran on it and were taken off again, on two ports with nothing plugged in and a spare VLAN,
> without saving: name, VLANs, isolation, PoE, edge port, speed, storm control, egress limit, port off and on, link aggregation, mirroring, loop protection, port security, ACL rules
> by IP and by MAC address, a blocked client, voice VLAN, a QoS profile, IGMP snooping with its querier, and routing with a DHCP server and a route. The switch took them and listed them as asked;
> no traffic went through them. One change that failed was taken back by the agent. Everything else, 802.1X, DHCP snooping, jumbo frames, spanning tree priority and restart among it, has only run against a simulated switch.
> With 0.27.1 that N2048P was changed from UniFi itself (#286): name, VLAN, PoE off and 100 Mbit/s on an empty copper port and back, and the speed of an SFP+ port in use.
> An N1124T-ON (6.7.1.10, UniFi Network 11.2.51) was changed from UniFi too, in a test of half an hour (#292): names, ports off and on, VLANs, copper speeds and an egress limit that held a client's download.
> On an N1124P-ON, PoE was switched off and on and power cycled from UniFi, and the power a device draws is shown (#292).
> It changes nothing until you set `DELLOS6_APPLY=1`. Read "Trying it safely" before you do.

`DEVICE_BACKEND=dellos6` puts a Dell N-Series switch behind the UniFi controller, over SSH. The N1100, N1500, N2000 and N3000 share one command line; a stack
was not tried.

## Setting up the switch

Turn SSH on and make a login for the agent:

    configure
    crypto key generate rsa
    ip ssh server
    username dragoman password <password> privilege 15
    exit
    copy running-config startup-config

If the login starts at the user level (the prompt ends in `>`), the agent types `enable`; give it that password as `DELLOS6_ENABLE_PW` if the switch asks for one.

## Running it

[The setup command](setup.md) asks for what it needs and writes the files. By hand: the settings are in `examples/dellos6.env` and `docs/deploy.md`. An N2048P has 48 copper ports and two SFP+: UniFi ports 1 to 48 are `Gi1/0/1` to `Gi1/0/48`,
49 and 50 are `Te1/0/1` and `Te1/0/2`. As a US-48-750W it is drawn with four cages, of which the last two stay empty.
The setup command picks a UniFi model without PoE for it: for PoE, set `DEVICE_MODEL` and `DEVICE_MODEL_DISPLAY` as in the example.

| Setting | What the agent does |
|---|---|
| `DELLOS6_READ_ONLY=1` | shows the switch. The controller is offered no VLANs; its config is compared and the differences are logged |
| neither (the default) | a dry run: the controller is offered VLANs, and the log has every command the agent would send |
| `DELLOS6_APPLY=1` | changes the switch |

## What it shows

Links, speed, duplex, names, packet counts, clients, spanning-tree state, LLDP neighbours, uptime and, with `DELLOS6_POE=1`, PoE. The switch gives no byte
counts in the table the agent reads, so UniFi shows no traffic graph. No temperatures or CPU load.

## What it sets

| UniFi | Dell |
|---|---|
| A network | `vlan 20` |
| Native VLAN, nothing tagged | `switchport access vlan 20` |
| Tagged VLANs | `switchport trunk allowed vlan`, `switchport trunk native vlan`, `switchport mode trunk` |
| Port name | `description "..."` |
| Port off | `shutdown` |
| PoE off (`DELLOS6_POE=1`) | `power inline never` |
| Link speed | `speed auto 10`, `100` or `1000`: only that speed is advertised, as copper needs its negotiation; `speed 1000` or `10000` on SFP+, without negotiation; UniFi's auto is the port's default. Full duplex only. See below |
| Link aggregation | `channel-group <n> mode active` (LACP), up to 8 ports; the VLANs go on `interface port-channel <n>` |
| Port isolation | `switchport protected 0` |
| Storm control | `storm-control broadcast`, `multicast` and `unicast` with a `level` in percent or a `rate` in packets per second |
| Egress rate limit | `traffic-shape <kbit/s> kbps`, at least 64 |
| Port mirroring | `monitor session 1`, one mirror. The port that gets the copy carries nothing else |
| Clear counters | `clear counters` |
| Loop protection | `keepalive` on the port and for the whole switch. It works only where spanning tree is off on the port (CLI guide) |
| Port security | `switchport port-security mac-address <mac> vlan <n>` for every client and VLAN, `dynamic 0`, and `switchport port-security` on the port and for the whole switch |
| DHCP snooping | `ip dhcp snooping`, for every VLAN, with `ip dhcp snooping trust` on the uplink: a DHCP server on any other port is no longer heard |
| Blocked clients | the access list `UNIFI-BLOCKED` |
| ACL rules by IP address | the access list `UNIFI-IP` |
| ACL rules by MAC address | the access lists `UNIFI-MAC` and `UNIFI-MAC-<vlan>`, see below |
| IGMP snooping | `ip igmp snooping vlan <n>`, its querier, immediate leave and router ports, see below |
| Routing, static routes, DHCP server and relay | `interface vlan <n>`, `ip routing`, `ip route`, `ip dhcp pool UNIFI-<vlan>`, `ip helper-address`, see below |
| Re-enable a port | `no shutdown` |
| Spanning tree (`DELLOS6_STP=1`) | see below |
| Restart (`DELLOS6_ALLOW_REBOOT=1`) | `reload`. What was not saved is gone, with `DELLOS6_SAVE=0` every change of the agent |
| Voice VLAN | `switchport voice vlan <n>` on the port and for the whole switch: phones are told it by LLDP-MED |
| LLDP-MED off | `no lldp med` |
| Jumbo frames | `system jumbo mtu 9216`, for the whole switch |
| QoS profile | `class-map` and `policy-map` `UNIFI-Q<n>`, and `service-policy in` on the port. Queue 7 is the switch's own, so UniFi's 7 becomes 6. The N1500 has none of this: withhold `qos-profile` there |
| 802.1X | see below |

**Speed of SFP+ ports.** On an N1124T-ON and an N2048P such a port runs at 10000 Mbit/s without negotiation unless told otherwise, and its running config does not say so.
There UniFi's auto means that default: after 1 Gbit/s, auto brings the port back to 10000. `speed auto` is not used for it, as the link did not renegotiate with it (#292).
A port that has `speed auto` on the switch keeps it until UniFi asks for a speed. The agent has to have seen a port at its default to know it. One that was at another
speed from the start gets `speed auto`: set it to 10 Gbit/s in UniFi instead. 1000 and 10000 set from UniFi were confirmed on the N1124T-ON, and
auto after 1000 on the N2048P: the link came back at 10000 by itself. At 1000 that link was down; whether its cable and the other end can do 1000 is not known.

**Spanning tree.** UniFi shows what the switch does; it sets it only with `DELLOS6_STP=1`. The bridge priority is `spanning-tree priority`, a port that
takes no part `spanning-tree disable`, an edge port `spanning-tree portfast` (auto: `auto-portfast`, disabled: neither). BPDU guard is one setting here
(`spanning-tree bpdu-protection`) for every edge port at once: it is on when UniFi asks for it on one of them, and a port that is no edge port has none.
UniFi moves a port that is on auto to disabled and back by itself, by what it sees behind it: such a difference does not hold the first config, and does
not touch a port in `DELLOS6_PROTECT`. On any other port it is sent like every change, at the next check.
The uplink keeps its own, and spanning tree never goes off for the whole switch. UniFi's priority is 32768 at first: set what the switch has before the
first change, or another switch becomes the root. In the MSTP and the per-VLAN modes all of it stays as it is.

**Voice VLAN.** The switch has one only on a port in access mode, so a port whose only tagged VLAN is its voice VLAN becomes an access port. With more
tagged VLANs, or when that VLAN is the untagged one of any port, it is carried tagged and phones are not told; the log says so.

**802.1X.** On these switches a port asks for a login unless it is told not to. The agent first tells every port that UniFi leaves open, the uplink and those
in `DELLOS6_PROTECT` too (`authentication port-control force-authorized`), asks the switch whether the uplink has it, and only then turns 802.1X on.
UniFi's `auto` is `host-mode multi-host`, `multi_host` is `multi-auth`, and `mac_based` is `multi-auth` with `mab`. The VLAN for clients that fail and
the idle timeout are not set. The RADIUS key is typed in the session and is in no log; the state directory has a digest of it, to see that it changed.
A RADIUS server that somebody else set up is left alone, but the switch may ask it too; when it is the one UniFi names, 802.1X is not set until it is
taken off the switch. `mac_based` needs an access port: one with tagged VLANs stays open.

**Access lists.** A port drops what none of its lists allows, so a third one, `UNIFI-REST`, allows the rest: it goes on a port first and comes off
last. They are for what comes in, on every port but the uplink, those in `DELLOS6_PROTECT` and those that have a list of their own; a client that is
blocked is not stopped there. The rules begin with one that lets SSH to `DELLOS6_HOST` through when that is an address. At most 69 entries fit; with
more, nothing changes.

**ACL rules by MAC address.** UniFi's name a VLAN, and the switch matches that only in tagged frames (CLI guide). A port that carries tagged VLANs gets
`UNIFI-MAC`, with every rule for the tagged frames of its VLAN, and a port with only an untagged one gets the rules of that VLAN without it,
`UNIFI-MAC-<vlan>`. So a rule does not work on the untagged VLAN of a port that has tagged ones too; the log says where. The MAC rules come before the
IP rules, and what one of them allows is not checked against those.

**IGMP snooping is off in UniFi by default, and on in the switch.** Set it in UniFi for the networks that have it, with this switch as the querier of those
where it is, before the first change: until then the agent holds the config, so that streaming does not break. Where UniFi gives no querier address, the
switch keeps its own. The agent never turns snooping off for the whole switch, and leaves alone when it is off there. MLD snooping, the timers, report
suppression and what happens to unknown multicast stay as they are on the switch.

**Routing.** Nothing is routed until a network has this switch as its router in UniFi. What goes between two such networks no longer passes the gateway, nor
its firewall. The uplink has to carry the VLAN to the gateway that UniFi makes for it (4040). VLAN 1, where the switch has its own address, every
`interface vlan`, route and `ip routing` that the agent did not make, and a network with Isolate Network are left alone; the log says so. The DHCP
server gives out one DNS server, and a lease of 59 days at most.
What is added by hand to an `interface vlan` or a pool of the agent's goes with it. A port with isolation is no longer kept apart in a VLAN that the switch
routes (configuration guide), and the switch's own answers to other networks then take UniFi's way out too: keep the agent in the network of VLAN 1.

**DHCP snooping is on in UniFi by default.** Turn it off there, or withhold `dhcp-snooping`, unless the switch has it.

**Storm control is often already on.** UniFi's own setting is off, so before the first change set in UniFi what the switch has (`show storm-control all`):
until everything matches, the agent holds the config and sends nothing. What you would rather keep on the switch goes in `DEVICE_FEATURES_OFF`
(`storm-control`, `storm-control-percent`, `lacp`, `isolation`, `egress-rate-limit`, `port-speed`,
`mirror`, `loop-protection`, `port-security`, `dhcp-snooping`, `acl-ip`, `acl-mac`, `igmp-snooping`, `igmp-snooping-advanced`, `l3-routing`,
`lldp-med`, `jumbo`, `dot1x`, `qos-profile`).

The uplink keeps its speed, its storm control, its egress limit, its loop protection, its isolation and its link aggregation whatever UniFi says: set those on the switch.

An access port that gets tagged VLANs becomes a trunk, with its VLANs set first. A trunk stays one. A port that goes back to UniFi's own name (`Port 5`) keeps its description. So does one whose description has `|`, `!`, `"`, `?` or `\`, which the agent could not type back: change that on the switch first. VLANs that UniFi does not know stay on the switch.

**Left to the switch, and not offered in UniFi**: MLD snooping and its querier, and what the
table does not name. A port in general mode or in a port-channel without LACP is never changed, and
UniFi's settings cannot match it, so leave it out of `DELLOS6_PORTS`: the agent sends nothing at all while one is in it.

## Trying it safely

The switch does not undo a change that cuts the agent off. Four things limit that:

- `DELLOS6_UPLINK` is required: a config that would turn that port off, change its untagged VLAN, take a VLAN from it or cut its PoE is refused whole.
- `DELLOS6_PROTECT` names ports that never change. Put the port of the machine the agent runs on in it.
- A change is read back over a new connection and taken back if it is not what was asked. It is saved only then.
- With `DELLOS6_SAVE=0` nothing is saved: turning the switch off and on undoes everything.

Start with `DELLOS6_READ_ONLY=1`, go on to the dry run and read the log, then change one port that nothing is plugged into.

## PoE

Off unless `DELLOS6_POE=1`. UniFi's PoE Off is `power inline never`, and PoE+ `auto`; a port on `static` is left alone.
UniFi has one choice, PoE+, for a port that does both kinds, so ordinary PoE devices work on it too. Power Cycle takes the power away for five
seconds.

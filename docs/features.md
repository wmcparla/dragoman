# Features

What you can set from UniFi, switch by switch. The README's [switch table](../README.md#does-it-work-with-my-switch) says how well each one
works; the switches that are only shown are left out here.

✅ built in · **some** on the models and firmwares its guide names · **opt-in** off until you turn it on in the settings · **untested** written, no report of a change on a real switch yet · – not available

**✅ does not mean proven on real hardware.** Each guide says what was measured and what was not. On OpenWrt, many features
also depend on the switch chip and its driver: dragoman tests them and offers only what the driver accepts, and some need a
patched driver or extra packages ([`switch.md`](switch.md#which-features)).

## Switches with a command line or an API

| | OpenWrt | Catalyst | RouterOS | Juniper | EdgeSwitch | Dell | ICX | SG350 |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| VLANs, tagged and untagged | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Port on or off | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Port names | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Port speed | ✅ | ✅ | – | – | ✅ | ✅ | – | – |
| Spanning tree | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Edge ports, BPDU guard | ✅ | ✅ | ✅ | ✅ | – | ✅ | ✅ | ✅ |
| Loop protection | ✅ | ✅ | ✅ | – | – | ✅ | ✅ | – |
| Link aggregation (LACP) | opt-in | ✅ | ✅ | – | ✅ | ✅ | – | – |
| IGMP snooping | ✅ | ✅ | ✅ | – | ✅ | ✅ | ✅ | – |
| Port isolation | ✅ | ✅ | – | – | ✅ | ✅ | ✅ | ✅ |
| Port mirroring | ✅ | ✅ | – | – | – | ✅ | – | – |
| Storm control | ✅ | ✅ | – | – | ✅ | ✅ | – | – |
| Egress rate limits | ✅ | ✅ | – | – | ✅ | ✅ | – | – |
| Jumbo frames | ✅ | ✅ | – | – | – | ✅ | – | – |
| DHCP snooping | ✅ | ✅ | – | – | – | ✅ | – | – |
| Port security | ✅ | ✅ | – | – | – | ✅ | – | – |
| Blocked clients | ✅ | ✅ | – | – | – | ✅ | – | – |
| 802.1X with RADIUS | ✅ | ✅ | – | – | – | ✅ | – | – |
| Voice VLAN (LLDP-MED) | ✅ | ✅ | – | – | – | ✅ | – | – |
| ACL rules by IP address | ✅ | ✅ | – | – | – | ✅ | – | – |
| ACL rules by MAC address | ✅ | – | – | – | – | ✅ | – | – |
| Routing, static routes, DHCP server | opt-in | ✅ | – | – | – | ✅ | – | – |
| QoS profiles | opt-in | – | – | – | – | ✅ | – | – |
| PoE | untested | – | untested | – | untested | opt-in | untested | – |
| Reset port counters | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Restart the switch | opt-in | opt-in | opt-in | opt-in | opt-in | opt-in | – | – |

Catalyst is the 3850 and 3650, with IOS XE. The Dell sets spanning tree, edge ports and BPDU guard only with `DELLOS6_STP=1`.

## Switches with a web page or SNMP

| | SwOS | SwOS Lite | TP-Link | Zyxel | Horaco | RTLPlayground | Netgear NSDP | Older Catalysts | GS348T | Aruba 1930 | 3850 PoE | 3850 ports |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| VLANs, tagged and untagged | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | – | ✅ |
| Port on or off | ✅ | ✅ | ✅ | – | ✅ | ✅ | GS116Ev2, JGS516PE | ✅ | ✅ | ✅ | – | ✅ |
| Port names | ✅ | ✅ | – | – | – | ✅ | – | ✅ | ✅ | ✅ | – | – |
| Port speed | – | – | – | – | some | – | – | – | – | – | – | – |
| Spanning tree | ✅ | ✅ | – | – | some | – | – | – | – | – | – | – |
| Link aggregation (LACP) | – | – | – | – | some | – | – | – | – | – | – | – |
| IGMP snooping | – | – | – | – | some | – | – | – | – | – | – | – |
| Port isolation | – | – | – | – | some | – | – | – | – | – | – | – |
| Port mirroring | – | – | – | – | some | – | – | – | – | – | – | – |
| Storm control | – | – | – | – | some | – | – | – | – | – | – | – |
| Egress rate limits | – | – | – | – | some | – | – | – | – | – | – | – |
| PoE | ✅ | – | – | – | – | untested | – | opt-in | – | opt-in | untested | – |
| Reset port counters | – | – | – | – | some | – | – | – | – | – | – | – |
| Restart the switch | – | – | – | – | some | – | – | – | – | – | – | – |

The [3850 PoE option](iosxe-poe.md) reads over SNMP and changes power over SSH only on explicitly allowed copper ports.
The [3850 ports option](iosxe-ports.md) handles selected administrative states and approved access or trunk profiles
on existing VLANs. Both options are experimental for the next release. The new port and optical paths have
run on simulated switches only.
Here **untested** applies to the integrated agent on hardware. Separate tools [cycled power on one port](iosxe-poe.md#hardware-test)
under supervision.

Older Catalysts (2960, 3560, 3750 with classic IOS), the Netgear GS348T and the HPE Aruba Instant On 1930 are only shown until you set
`CATALYST_CONTROL=1` ([`catalyst-snmp.md`](catalyst-snmp.md)), `GS348T_CONTROL=1` ([`gs348t.md`](gs348t.md)) or `ARUBA1930_CONTROL=1`
([`aruba1930.md`](aruba1930.md)). A feature that no switch in a table has is left out of it.

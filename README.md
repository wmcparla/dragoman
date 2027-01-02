# dragoman

**Manage the switches you already own from your UniFi Network controller.**

dragoman makes a Cisco, MikroTik, OpenWrt or other switch appear in UniFi as a UniFi switch. You see its ports, traffic and
clients next to your UniFi gear, and on [many switches](#does-it-work-with-my-switch) you set VLANs and ports there too.

![UniFi's Port Manager showing a 26-port switch: link speeds, clients, a link aggregation and a mirror port](docs/images/port-manager.png)

*A simulated switch run by dragoman, in a UniFi Network 10.6 test controller.*

> Unofficial community project, not affiliated with or endorsed by Ubiquiti Inc. It contains no Ubiquiti firmware, binaries
> or code ([`NOTICE`](NOTICE)).

[Does it work with my switch?](#does-it-work-with-my-switch) · [Before you start](#before-you-start) · [Quick start](#quick-start) ·
[Unraid](docs/unraid.md) · [Synology](docs/synology.md) · [TrueNAS](docs/truenas.md) · [Web page](docs/web.md) · [OpenWrt](docs/switch.md#installing) · [Features](docs/features.md) · [Help wanted](#help-wanted)

## Does it work with my switch?

**Yes** means it works on a real switch, so far on the models named in the guide. **Early** means little or no use on a real one yet:
don't rely on it. Where **Change it** says No, UniFi still lets you change a setting, but the switch never gets it.
*(next release)* means it is not in the latest image yet.

| Your switch | See it in UniFi | Change it from UniFi | Guide |
|---|---|---|---|
| **Brocade, Ruckus** ICX | Yes | Yes | [fastiron](docs/fastiron.md) |
| **Cisco** Catalyst 3850 | Yes | Yes | [cisco](docs/cisco.md) |
| **Cisco** Catalyst 3650 | Early | Early | [cisco](docs/cisco.md#catalyst-3650) |
| **Cisco** Catalyst 3750G (classic IOS 12.2), over SSH | Yes | No | [cisco12](docs/cisco12.md) |
| **Cisco** Catalyst 2960, 3560, 3750 (classic IOS), over SNMP | Yes | Early, as an option | [snmp](docs/snmp.md#classic-ios), [changing it](docs/catalyst-snmp.md) |
| **Cisco** SG200-08, SG200-08P | Early | No | [sg200](docs/sg200.md) |
| **Cisco** SG300 series, firmware 1.x | Yes | No | [sg300](docs/sg300.md) |
| **Cisco** 350 and 550 series, such as the SG350 | Early | Early | [sg350](docs/sg350.md) |
| **Cisco** Mobility Express access points | Yes | Early, radios only | [mobilityexpress](docs/mobilityexpress.md) |
| **Dell** N-Series on DNOS 6 | Yes | Yes | [dellos6](docs/dellos6.md) |
| **EnGenius** access points (Private Cloud) | Yes | No | [engenius](docs/engenius.md) |
| **GoodTop** GT-ST018M | Yes | Yes | [horaco](docs/horaco.md) |
| **HomePlug** powerline pair | Early | No | [homeplug](docs/homeplug.md) |
| **Horaco**, Sodola, keepLINK, Hasivo, AMPCOM 2.5G | Yes | Yes | [horaco](docs/horaco.md) |
| **HPE Aruba** Instant On 1930 | Yes | Early, as an option | [snmp](docs/snmp.md), [changing it](docs/aruba1930.md) |
| **Juniper** EX and QFX (ELS) | Yes | Early | [junos](docs/junos.md) |
| **Linux bridge** | Early | No | [linuxbridge](docs/linuxbridge.md) |
| **MikroTik** with RouterOS 7 | Yes | Early | [routeros](docs/routeros.md) |
| **MikroTik** with SwOS (CRS3xx, CSS3xx) | Yes | Yes | [swos_full](docs/swos_full.md) |
| **MikroTik** CSS106-5G-1S (RB260GS) with SwOS | Early | Early | [swos_full](docs/swos_full.md#css106) |
| **MikroTik** with SwOS Lite | Yes | Early | [swos](docs/swos.md) |
| **MokerLink** POE-2G040210GSM, with RTLPlayground firmware | Yes | Early | [rtlplayground](docs/rtlplayground.md) |
| **Netgear** GS108PEv2, GS116Ev2 | Yes | Early | [netgear-nsdp](docs/netgear-nsdp.md) |
| **Netgear** JGS516PE | Early | Early | [netgear-nsdp](docs/netgear-nsdp.md) |
| **Netgear** GS308Ev4 | Yes | Early, as an option | [netgear_web](docs/netgear_web.md) |
| **Netgear** GS348T | Early | Early, as an option | [snmp](docs/snmp.md), [changing it](docs/gs348t.md) |
| **OpenWrt** on a Realtek RTL9302D | Yes | Yes | [switch](docs/switch.md) |
| **OpenWrt** on a GoodTop GT-SWTXG8F3M (Realtek RTL9303) | Yes | Early | [switch](docs/switch.md#reported-by-others) |
| **OpenWrt** on an HPE 1920-8G JG920A (Realtek RTL8380) | Yes | Early | [switch](docs/switch.md#reported-by-others) |
| **OpenWrt** on a XikeStor SKS8300-8X (Realtek RTL9303) | Yes | Early | [switch](docs/switch.md#reported-by-others) |
| **OpenWrt** on another switch | Early | Early | [switch](docs/switch.md#using-it-on-another-switch) |
| **RTLPlayground** firmware (RTL8372, RTL8373) | Yes | Yes | [rtlplayground](docs/rtlplayground.md) |
| **TP-Link** Easy Smart | Yes | Early | [tplink](docs/tplink.md) |
| **TP-Link** TL-SG1024DE v2, build 20151221 | Yes | Early | [tplink](docs/tplink.md), [v2](docs/tplink-v2.md) |
| **TP-Link** Omada, JetStream | Early | No | [snmp](docs/snmp.md) |
| **TP-Link** TL-SG108 (unmanaged), with an ESP32 wired to its board | Yes | Yes | [esp32](docs/esp32.md) |
| **Ubiquiti** EdgeRouter Lite, shown as a UniFi gateway | Early | Early, off by default | [edgeos](docs/edgeos.md) |
| **Ubiquiti** EdgeSwitch | Yes | Yes | [edgeswitch](docs/edgeswitch.md) |
| **Zyxel** GS1200 | Yes | Early | [zyxel](docs/zyxel.md) |
| **Any other** managed switch with SNMP | Early | No | [snmp](docs/snmp.md) |

[What you can change on each](docs/features.md): VLANs on every switch that can be changed, and on some also PoE, spanning tree, link aggregation and more.

**Yours isn't listed?** Other models will likely work with some tinkering.
[Open an issue](https://github.com/wmcparla/dragoman/issues/new/choose) with your model, and we'll help you promptly.

## Before you start

- **A UniFi update can break it.** Turn off automatic updates of the Network application. If dragoman stops working, the switch
  keeps running as it was; you only can't manage it from UniFi.
- **Nothing is changed on the switch until you turn that on.** Before you do, have another way in, such as its serial console: a
  wrong VLAN can lock you out, and only some switches undo it by themselves. The guide says which.
- **It holds your switch's password**, and a key to your controller if you give it one. Run it on a computer only you can reach.

Tested with UniFi Network 10.6 and 11.1 (self-hosted) and 11.2 (UDM Pro).

## Quick start

**Without a terminal:** start [this Compose file](docs/web.md#starting-it) and set the switch up in your browser. Or use the commands below.

You need a computer that is always on and runs Docker, such as a NAS or a small server. Four setups have a guide of their own:

- **Unraid:** install dragoman from the Apps page, as [the Unraid guide](docs/unraid.md) says.
- **Synology:** paste a Compose file, or use commands that differ a little: [the Synology guide](docs/synology.md).
- **TrueNAS:** paste a Compose file, as [the TrueNAS guide](docs/truenas.md) says.
- **A switch that runs OpenWrt:** dragoman runs on the switch itself, without Docker. See [the OpenWrt guide](docs/switch.md#installing).

**1. Set it up.** Find your switch in [the table](#does-it-work-with-my-switch), and prepare it as its guide says. Then, in a new folder for this switch:

```sh
mkdir office-switch && cd office-switch
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/out" ghcr.io/wmcparla/dragoman:latest python configure.py
```

It asks which switch it is, its address and login, and where your UniFi controller is. It finds out the rest, and only reads from the switch:

```
In UniFi it will be a USW-Pro-8-PoE.

    1  ether1           1000 Mbit/s, 12 devices behind it
    2  ether2           1000 Mbit/s, 1 device behind it
    3  ether3           no link
    ...

Which number leads to your router [1]:
```

**2. Start it, and adopt the switch in UniFi.**

```sh
docker compose up -d
```

The switch shows up under Devices in UniFi. Press **Adopt**. If you let setup do so, dragoman then
[copies the switch's port names and VLANs into UniFi](docs/setup.md#copying-the-port-settings-into-unifi). Nothing on the switch is changed yet, so look around.

**3. Turn changes on,** when it looks right and [the table](#does-it-work-with-my-switch) says that your switch can be changed. Read [Before you start](#before-you-start) first.

```sh
docker compose exec dragoman python changes.py
```

**Something is not right?** This says what, and what to do: `docker compose run --rm dragoman python check.py` ([more](docs/check.md)).

One container manages one switch: for another, do it again in another folder. A few switches are not in setup yet, and start from
[an example file](docs/deploy.md#setting-up-by-hand). [`docs/deploy.md`](docs/deploy.md) also has every setting, networking, health checks and upgrades.

Setup is new, and has run on [only a few real switches](docs/setup.md#tested) so far. [Tell us](https://github.com/wmcparla/dragoman/issues) how it went on yours, right or wrong.

## Help wanted

**Does yours work, or not?** [Tell us](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md): that is how an Early
becomes a Yes. [`report.py`](docs/report.md) writes the report for you. We most want to hear from owners of a Cisco SG350 or a Catalyst 3650,
and of a Juniper on which you change more than VLANs.

**Want to add a switch, or finish one?** [`CONTRIBUTING.md`](CONTRIBUTING.md) lists what each one needs. Report security problems
[privately](SECURITY.md), not in an issue.

## How it works

dragoman talks to your controller [the way a UniFi switch does](docs/protocol.md). When you change something in UniFi, it compares
that with the switch and sends only the difference.

Claude, Anthropic's AI model, wrote the code, tests and docs. The maintainer decides what is built, reviews it, and runs it on a
Catalyst and an OpenWrt switch. Other owners wrote or tested much of the rest on theirs. Treat it like any code from a stranger: read what
it would change before you let it.

## Licence

[GPL-3.0](LICENSE). [`NOTICE`](NOTICE) lists material from other projects.

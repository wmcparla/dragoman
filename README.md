# dragoman

**Manage the switches you already own from your UniFi Network controller.**

dragoman makes a Cisco, MikroTik, OpenWrt or other switch appear in UniFi as a UniFi switch. You adopt it, see its ports,
traffic and clients, and on [supported switches](#does-it-work-with-my-switch) set VLANs and ports from the same pages as
your UniFi gear.

![UniFi's Port Manager showing a 26-port switch: link speeds, clients, a link aggregation and a mirror port](docs/images/port-manager.png)

*A simulated switch run by dragoman, in a UniFi Network 10.6 test controller.*

> Unofficial community project, not affiliated with or endorsed by Ubiquiti Inc. It contains no Ubiquiti firmware, binaries
> or code ([`NOTICE`](NOTICE)).

[Quick start](#quick-start) · [Does it work with my switch?](#does-it-work-with-my-switch) · [Before you run it](#before-you-run-it) ·
[Unraid](docs/unraid.md) · [OpenWrt](#on-the-switch-openwrt) · [Features](#features) · [Help wanted](#help-wanted)

## Quick start

You need a computer that is always on and runs Docker, such as a NAS or a small server. **On Unraid**, install dragoman from the Apps page instead: [the Unraid guide](docs/unraid.md).
For **OpenWrt**, see [below](#on-the-switch-openwrt): there it runs on the switch itself.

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

**3. Turn changes on,** when it looks right and [the table](#does-it-work-with-my-switch) says that your switch can be changed. Read [Before you run it](#before-you-run-it) first.

```sh
docker compose exec dragoman python changes.py
```

**Something is not right?** This says what, and what to do: `docker compose run --rm dragoman python check.py` ([more](docs/check.md)).

One container manages one switch: for another, do it again in another folder. A few switches are not in setup yet, and start from
[an example file](docs/deploy.md#setting-up-by-hand). [`docs/deploy.md`](docs/deploy.md) also has every setting, networking, health checks and upgrades.

Setup is new, and has run on virtual and emulated switches only so far. [Tell us](https://github.com/wmcparla/dragoman/issues) how it went on yours, right or wrong.

## Does it work with my switch?

- **Show** is what UniFi displays: ports, links, speeds, traffic and clients, as far as the switch reports them. **Change** is what you set in UniFi reaching the switch.
- **Working** means an owner has run it on their own network, on the models named. The guide says what was proven and what was not.
- **Starting point** means expect rough edges and missing features. Under Change, it also means: leave changes off on a network you need.
- **No** under Change means nothing you set in UniFi reaches the switch, even though UniFi shows the setting as applied. That is also so on any other switch until you turn changes on.

| Switch | Show | Change | Real switches we know of | Guide |
|---|---|---|---|---|
| **Cisco Catalyst 3850** | **Working** | **Working** | Two switches, one in production | [cisco](docs/cisco.md) |
| **OpenWrt**, Realtek RTL9302D | **Working** | **Working** | One switch, in daily use | [switch](docs/switch.md) |
| **MikroTik**, full SwOS (CRS3xx, CSS3xx) | **Working** | **Working** | A CRS328-24P-4S+ running a home network | [swos_full](docs/swos_full.md) |
| **Ubiquiti EdgeSwitch** | **Working** | **Working** | An ES-16-XG | [edgeswitch](docs/edgeswitch.md) |
| **Horaco**, Sodola, keepLINK and similar 2.5G | **Working** | **Working** | An HC-SWTGW218AS and a GoodTop GT-ST018M, VLANs changed on both (power cut on the GoodTop); other settings and models simulated only | [horaco](docs/horaco.md) |
| **Brocade, Ruckus** ICX | **Working** | **Working** | An ICX7250-24P, an unused port's untagged VLAN changed and changed back; other settings and models simulated only | [fastiron](docs/fastiron.md) |
| **MokerLink, GoodTop** and other RTL8372 or RTL8373 switches running the open RTLPlayground firmware | **Working** | **Working** | Two MokerLink POE-2G040210GSM, in dry run only, and a GoodTop GT-ST018M; on the GoodTop an unused port was turned off and on, and an untagged and a tagged VLAN changed and changed back; PoE, port names and other models simulated only | [rtlplayground](docs/rtlplayground.md) |
| **MikroTik**, RouterOS 7 | **Working** | Starting point | CRS304, CRS305, CRS309, CRS326; one VLAN change, on an RB951G | [routeros](docs/routeros.md) |
| **MikroTik**, SwOS Lite | **Working** | Starting point | A CSS610; changes on an unused port | [swos](docs/swos.md) |
| **HomePlug** powerline pair *(next release)* | Starting point | No | Two NetComm NP511 adapters, their readings replayed; the powerline rates are only in the agent's log, not in UniFi | [homeplug](docs/homeplug.md) |
| **TP-Link** Easy Smart | **Working** | Starting point | Two TL-SG108PE and a TL-SG108E; changes on an unused port | [tplink](docs/tplink.md) |
| **Netgear** ProSAFE Plus: GS108PEv2, GS116Ev2, JGS516PE | **Working** | Starting point | A GS108PEv2 and a GS116Ev2, VLANs changed on both; no report from a JGS516PE yet | [netgear-nsdp](docs/netgear-nsdp.md) |
| **Zyxel** GS1200 | **Working** | Starting point | A GS1200-8; changes on an unused port | [zyxel](docs/zyxel.md) |
| **Older Cisco Catalysts**, classic IOS: 2960, 3560, 3750 | **Working** | Option: starting point | A 3560V2 and three 2960-X; changes on one 2960-X | [snmp](docs/snmp.md#classic-ios), [changing it](docs/catalyst-snmp.md) |
| **EnGenius** access points (Private Cloud) | **Working** | No | Four access points: EWS356-FIT, EWS276-FIT | [engenius](docs/engenius.md) |
| **Cisco Mobility Express** access points | **Working** | Radios: starting point | Two access points on one Mobility Express: AIR-AP2802I, AIR-CAP3702I; radios changed on the 3702I | [mobilityexpress](docs/mobilityexpress.md) |
| **Netgear** GS308Ev4 | **Working** | Option: starting point | A GS308Ev4 on V1.0.1.3; changes on an unused port | [netgear_web](docs/netgear_web.md) |
| **TP-Link Omada, Netgear**, others with SNMP | Starting point | No; [GS348T](docs/gs348t.md) as an option | Two Netgear GS348T, a TP-Link T1500G-8T | [snmp](docs/snmp.md) |
| **Cisco SG200-08P and SG200-08** | Starting point | No | An SG200-08P | [sg200](docs/sg200.md) |
| **Linux bridge** with physical Ethernet ports and LLDP | Starting point | No | A Firewalla Gold SE firewall in transparent bridge mode | [linuxbridge](docs/linuxbridge.md) |
| **Cisco Catalyst 3650** | Starting point | Starting point | No report yet; same software as the 3850 | [cisco](docs/cisco.md#catalyst-3650) |
| **Cisco SG350**, 350 and 550 series | Starting point | Starting point | No report yet; simulated only | [sg350](docs/sg350.md) |
| **Juniper** EX and QFX (ELS) | Starting point | Starting point | Two EX2300-C-12P, read in dry run; changes on a virtual switch only | [junos](docs/junos.md) |
| **OpenWrt**, other switches | Starting point | Starting point | No report yet; a virtual machine only | [switch](docs/switch.md#using-it-on-another-switch) |

"No report yet" does not mean that nobody has tried it: others run dragoman without telling us. If yours works, or doesn't,
[tell us](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md). Not listed? See [Help wanted](#help-wanted).

As an experiment, even an unmanaged TP-Link TL-SG108 can be managed from UniFi, with an ESP32 wired to its board ([esp32](docs/esp32.md)).

## Before you run it

- **A UniFi update can break it without notice.** Turn off automatic updates of the Network application. If the controller
  stops accepting dragoman, you lose management, not the network: the switch keeps its configuration and keeps forwarding.
  (A Catalyst with `CISCO_SAVE=0` keeps it until its next reload.)
- **It holds the keys to your network**: the switch's login and, if you set one, a controller API key. Run the container on a
  host only you can reach.
- **It starts without changing anything.** It shows the switch and logs what it would change, until you [turn changes on](docs/changes.md).
- **Have another way into the switch**, such as its serial console, before you let it make changes. OpenWrt, RouterOS and
  Juniper undo a change that cuts dragoman off. Most others can't, full SwOS and EdgeSwitch included, so read in the guide where the agent
  may run before you turn changes on. Manage a Catalyst through its management port.

It was tested with UniFi Network 10.6 (self-hosted) and 11.2 (UDM Pro); some switches with other versions, as their guides say.

## On the switch: OpenWrt

1. Download the binary for your switch's processor from the
   [latest release](https://github.com/wmcparla/dragoman/releases/latest). Every Realtek switch uses
   `dragoman-switch-linux-mips-softfloat`.
2. Copy it to the switch's `/tmp` and look first. This changes nothing:

   ```sh
   chmod +x /tmp/dragoman-switch-linux-mips-softfloat
   /tmp/dragoman-switch-linux-mips-softfloat -probe
   ```

3. Install it with its service and settings file, as [`switch/openwrt/README.md`](switch/openwrt/README.md) describes.
4. Leave `apply '0'`, adopt the switch in UniFi ([how](docs/switch.md#adoption)), and set its ports there to match how the
   switch is configured now.
5. When `logread -e dragoman` shows only changes you expect, set `apply '1'` and restart the service.

On anything but the RTL9302D, read [Using it on another switch](docs/switch.md#using-it-on-another-switch) first.

## Features

- **Nearly every switch that takes changes:** VLANs, tagged and untagged, and ports on or off.
- **Many:** port names, spanning tree, link aggregation, IGMP snooping, port isolation and storm control.
- **OpenWrt and the Catalyst 3850:** also 802.1X, DHCP snooping, port security, voice VLAN, ACL rules and routing.
- **PoE:** full SwOS, and older Catalysts as an option. Written for five others, with no report of a change on one yet.

[`docs/features.md`](docs/features.md) has the full table, switch by switch.

## Help wanted

**Have a switch? You don't need to write code.** Run dragoman, without changes if you like, then `docker compose exec dragoman python report.py`: it
[writes the report](docs/report.md) and sends nothing by itself. On OpenWrt, or by hand, use the
[form](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md). That is how a starting point becomes a working switch. **Most wanted:**

- a Cisco SG350, a Catalyst 3650 or a Juniper: we have no report from a real one
- an older Catalyst or an ICX that you want to change from UniFi: start by only looking, nothing is changed until you turn that on.
  On the ICX, tagged VLANs, PoE and every model but the ICX7250 still need a report
- an EdgeSwitch other than the ES-16-XG, the only one we have a report of

**Can code, or work with an AI tool?**

- **Finish a starting point.** Each guide lists what is missing. MikroTik's PoE is written and needs somebody to try it;
  Juniper has neither PoE nor link aggregation; EdgeSwitch's PoE needs somebody to try it; ICX has no link
  aggregation, and most of its settings need somebody to try them.
- **Add a switch**: Aruba, Arista, Dell, or anything with an API, a command line or SNMP. The UniFi side is
  done, so most of the work is translating ports and VLANs. Start with [`docs/backends.md`](docs/backends.md).

[`CONTRIBUTING.md`](CONTRIBUTING.md) has the setup and what a pull request needs. Report security problems privately, as
[`SECURITY.md`](SECURITY.md) describes, not in an issue.

## How it works

1. dragoman reports the switch to the controller every few seconds, the way a UniFi switch does. The controller lists it, and
   you adopt it.
2. When you change a setting, the controller sends the switch's whole configuration. dragoman translates it, compares it with
   the switch, and applies only the difference.
3. It offers UniFi only the features it can really carry out on that switch.

The protocol was worked out from observed traffic and other open projects: [`docs/protocol.md`](docs/protocol.md).

## How it was made

The code, tests and docs were written by Claude, Anthropic's model, working in Claude Code. The maintainer chose what to build,
reviewed the work and ran the Catalyst and OpenWrt versions on real equipment. Several backends came from contributors who ran
them on their own switches, and owners of others reported how theirs did; the guides link to those reports.

Treat it as you would any code from a stranger: read what it will send before you let it send it.

## Licence

[GPL-3.0](LICENSE): you may use, change and share it. If you distribute a changed version, you share its source under the same
terms. [`NOTICE`](NOTICE) lists material from other projects and their licences.

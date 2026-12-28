# dragoman

**Manage the switches you already own from your UniFi Network controller.**

dragoman makes a Cisco, MikroTik, OpenWrt or other switch appear in UniFi as a UniFi switch. You adopt it, see its ports,
traffic and clients, and on [supported switches](#does-it-work-with-my-switch) set VLANs and ports from the same pages as
your UniFi gear.

![UniFi's Port Manager showing a 26-port switch: link speeds, clients, a link aggregation and a mirror port](docs/images/port-manager.png)

*A simulated switch run by dragoman, in a UniFi Network 10.6 test controller.*

> Unofficial community project, not affiliated with or endorsed by Ubiquiti Inc. It contains no Ubiquiti firmware, binaries
> or code ([`NOTICE`](NOTICE)).

[Does it work with my switch?](#does-it-work-with-my-switch) · [Before you run it](#before-you-run-it) ·
[Quick start](#quick-start) · [Features](#features) · [Help wanted](#help-wanted)

## Does it work with my switch?

| Switch | Show | Change | Reported or tested on | Guide |
|---|---|---|---|---|
| **Cisco Catalyst 3850** | **Working** | **Working** | Two real switches, one carrying production traffic | [cisco](docs/cisco.md) |
| **Cisco Catalyst 3650** | Starting point | Starting point | No report yet; same software as the 3850 | [cisco](docs/cisco.md#catalyst-3650) |
| **OpenWrt**, Realtek RTL9302D | **Working** | **Working** | One real switch, in daily use | [switch](docs/switch.md) |
| **OpenWrt**, other switches | Starting point | Starting point | A virtual machine only | [switch](docs/switch.md#using-it-on-another-switch) |
| **MikroTik**, RouterOS 7 | **Working** | Starting point | Showing: real CRS304, CRS305, CRS309 and CRS326. Changing: one port's VLAN on a real RB951G, the rest on a virtual switch | [routeros](docs/routeros.md) |
| **MikroTik**, SwOS Lite | Starting point | Starting point | One real CSS610; changes on an unused port | [swos](docs/swos.md) |
| **MikroTik**, full SwOS (CRS3xx, CSS3xx) | Starting point | Starting point | One real CRS328-24P-4S+ on a UCG Fiber; changes on ports in use | [swos_full](docs/swos_full.md) |
| **TP-Link** Easy Smart | Starting point | Starting point | Two real TL-SG108PE (v2 and 5.0) and a TL-SG108E V3; changes on an unused port | [tplink](docs/tplink.md) |
| **Zyxel** GS1200 | Starting point | Starting point | A real GS1200-8; changes on an unused port | [zyxel](docs/zyxel.md) |
| **Netgear** ProSAFE Plus: GS108PEv2, GS116Ev2, JGS516PE | Starting point | Starting point | A real GS108PEv2 and GS116Ev2, VLANs changed on both; no report from a JGS516PE yet | [netgear-nsdp](docs/netgear-nsdp.md) |
| **Juniper** EX and QFX (ELS) | Starting point | Starting point | A virtual switch only | [junos](docs/junos.md) |
| **Brocade, Ruckus** ICX | **Working** | Starting point | Showing: a real ICX7250. Changing: a simulated switch only, no report yet | [fastiron](docs/fastiron.md) |
| **RTLPlayground** (RTL8372/RTL8373) | Starting point | Starting point | Showing: two real POE-2G040210GSM (PoE needs PR #1116). Changing: mock only | [rtlplayground](docs/rtlplayground.md) |
| **Ubiquiti EdgeSwitch** | Starting point | Starting point | One real ES-16-XG: showing, VLANs and most port settings | [edgeswitch](docs/edgeswitch.md) |
| **Cisco SG200-08P and SG200-08** | Starting point | No | One real SG200-08P on 1.0.8.3. SG200-08 simulated only | [sg200](docs/sg200.md) |
| **Cisco SG350**, 350 and 550 series | Starting point | Starting point | A simulated switch only; no report yet | [sg350](docs/sg350.md) |
| **Horaco**, Sodola, keepLINK and similar 2.5G | Starting point | Starting point | Showing: a real HC-SWTGW218AS. Changing: the makers' firmware in an emulator only | [horaco](docs/horaco.md) |
| **TP-Link Omada, Netgear**, others with SNMP | Starting point | No, except a [GS348T](docs/gs348t.md) as an option | Two real Netgear GS348T and a TP-Link T1500G-8T | [snmp](docs/snmp.md) |
| **Older Cisco Catalysts** with classic IOS: 2960, 3560, 3750 | **Working** | Option, off by default: starting point | Showing: a real 3560V2 and three 2960-X. Changing: one real 2960-X (VLANs, tagging, names) | [snmp](docs/snmp.md#classic-ios), [changing it](docs/catalyst-snmp.md) |
| **EnGenius Private Cloud (EPC)** APs | Starting point | No | Four real APs (EWS356-FIT, EWS276-FIT) on EPC 1.8.8 and a UCG Fiber | [engenius](docs/engenius.md) |

**Have a Cisco SG350, a Catalyst 3650, or an older Catalyst you want to change from UniFi? Testers wanted.** They are new in 0.23.0. We have no report from a real SG350 or 3650 yet, and
one of changing an older Catalyst. Nothing is changed until you turn that on, so start by only looking, and send a [hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md).

**Netgear GS348T:** as an option, off by default, the SNMP backend can also change it: VLANs, port on or off, port names. A starting
point, run on two real switches ([gs348t](docs/gs348t.md)).

**An unmanaged switch:** as an experiment, a TP-Link TL-SG108, which has no management at all, shows up in UniFi with an ESP32 wired to its board, and takes VLANs, spanning tree, 802.1X by MAC
address, port on or off, speed and storm limits, isolation and a mirror from it. One switch, and you have to open it ([esp32](docs/esp32.md)).

- **Reported or tested on** is what we know of. Others run dragoman without telling us, so "no report yet" does not mean that nobody has tried it. If yours works,
  or doesn't, [tell us](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md).
- **Show** is what UniFi displays: ports, links, speeds, traffic and clients. **Change** is what you set in UniFi reaching the switch.
- **Working** means used on a real network. Each guide says what was proven and what was not.
- **Starting point** means expect rough edges and missing features. Under Change, it also means: leave changes off on a network you need.
- **No** under Change means nothing you set in UniFi reaches the switch, even though UniFi shows the setting as applied. That is also so on any other switch until you turn changes on.

Not listed? See [Help wanted](#help-wanted).

## Before you run it

- **A UniFi update can break it without notice.** Turn off automatic updates of the Network application. If the controller
  stops accepting dragoman, you lose management, not the network: the switch keeps its configuration and keeps forwarding.
  (A Catalyst with `CISCO_SAVE=0` keeps it until its next reload.)
- **It holds the keys to your network**: the switch's login and, if you set one, a controller API key. Run the container on a
  host only you can reach.
- **It starts in dry run.** It logs what it would change and changes nothing until you turn that on.
- **Have another way into the switch**, such as its serial console, before you let it make changes. OpenWrt, RouterOS and
  Juniper undo a change that cuts dragoman off. SwOS Lite, TP-Link Easy Smart, Zyxel, Horaco, RTLPlayground, EdgeSwitch, ICX and SG350 can't, so read "Where the agent may run"
  in their guides. Manage a Catalyst through its management port.

It was tested with UniFi Network 10.6 (self-hosted) and 11.2 (UDM Pro); some switches with other versions, as their guides say.

## Quick start

There are two versions. The **container** runs on any Docker host and manages a switch over the network. The **on-switch
agent** runs on an OpenWrt switch itself.

### Container: every switch except OpenWrt

One container manages one switch. **First follow your switch's [guide](#does-it-work-with-my-switch)** to prepare the switch
and take a backup. This example is for MikroTik RouterOS.

1. Get the example files:

   ```sh
   git clone https://github.com/wmcparla/dragoman.git
   cp -r dragoman/examples my-switch && cd my-switch
   cp mikrotik.env switch.env
   ```

   For another switch, copy its file instead: `switch-a.env` or `catalyst-3650-48.env` (Catalyst), `mikrotik-swos.env`, `mikrotik-swos-full.env`, `tplink.env`, `zyxel.env`, `juniper.env`,
   `icx.env`, `edgeswitch.env`, `sg350.env`, `horaco.env`, `rtlplayground.env`, `snmp.env` or `netgear_nsdp.env`. For `sg200.env`, follow [the SG200 guide](docs/sg200.md) to make and mount its login file.

2. Edit the files:
   - `switch.env`: the switch's address, login name, ports and uplink. Change the last three bytes of `DEVICE_MAC`: it must be
     unique on your network, and stay the same afterwards.
   - `secrets/switch.env`: a new file with the password, `ROUTEROS_PW=...`. Your guide names the variable.
   - `one-switch.yaml`: your controller's IP address in `INFORM_URL`.

3. Start it, and read the log:

   ```sh
   chmod 600 secrets/switch.env
   docker compose -f one-switch.yaml up -d
   docker compose -f one-switch.yaml logs -f
   ```

4. Adopt the new switch in UniFi, and set its ports there to match how the switch is configured now.
5. When the log shows only changes you expect, set `ROUTEROS_APPLY=1` in `switch.env` and run the `up -d` command again. The
   show-only switches have no such setting.

[`docs/deploy.md`](docs/deploy.md) has every setting, networking, health checks and upgrades.

On Unraid, use the template instead of Docker Compose: [`docs/unraid.md`](docs/unraid.md).

### On the switch: OpenWrt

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

What you can set from UniFi. The show-only switches are left out.

| | OpenWrt | Catalyst | RouterOS | SwOS Lite | SwOS | TP-Link | Zyxel | Horaco | Juniper | EdgeSwitch | ICX | RTLPlayground | SG350 | Netgear NSDP |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| VLANs, tagged and untagged | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Port on or off | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | – | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | GS116Ev2, JGS516PE |
| Port names | ✅ | ✅ | ✅ | ✅ | ✅ | – | – | – | ✅ | ✅ | ✅ | ✅ | ✅ | – |
| Port speed | ✅ | ✅ | – | – | – | – | – | some | – | ✅ | – | – | – | – |
| Spanning tree | ✅ | ✅ | ✅ | ✅ | ✅ | – | – | some | ✅ | ✅ | ✅ | – | ✅ | – |
| Edge ports, BPDU guard | ✅ | ✅ | ✅ | – | – | – | – | – | ✅ | – | ✅ | – | ✅ | – |
| Loop protection | ✅ | ✅ | ✅ | – | – | – | – | – | – | – | ✅ | – | – | – |
| Link aggregation (LACP) | opt-in | ✅ | ✅ | – | – | – | – | some | – | ✅ | – | – | – | – |
| IGMP snooping | ✅ | ✅ | ✅ | – | – | – | – | some | – | ✅ | ✅ | – | – | – |
| Port isolation | ✅ | ✅ | – | – | – | – | – | some | – | ✅ | ✅ | – | ✅ | – |
| Port mirroring | ✅ | ✅ | – | – | – | – | – | some | – | – | – | – | – | – |
| Storm control | ✅ | ✅ | – | – | – | – | – | some | – | ✅ | – | – | – | – |
| Egress rate limits | ✅ | ✅ | – | – | – | – | – | some | – | ✅ | – | – | – | – |
| Jumbo frames | ✅ | ✅ | – | – | – | – | – | – | – | – | – | – | – | – |
| DHCP snooping | ✅ | ✅ | – | – | – | – | – | – | – | – | – | – | – | – |
| Port security | ✅ | ✅ | – | – | – | – | – | – | – | – | – | – | – | – |
| Blocked clients | ✅ | ✅ | – | – | – | – | – | – | – | – | – | – | – | – |
| 802.1X with RADIUS | ✅ | ✅ | – | – | – | – | – | – | – | – | – | – | – | – |
| Voice VLAN (LLDP-MED) | ✅ | ✅ | – | – | – | – | – | – | – | – | – | – | – | – |
| ACL rules by IP address | ✅ | ✅ | – | – | – | – | – | – | – | – | – | – | – | – |
| ACL rules by MAC address | ✅ | – | – | – | – | – | – | – | – | – | – | – | – | – |
| Routing, static routes, DHCP server | opt-in | ✅ | – | – | – | – | – | – | – | – | – | – | – | – |
| QoS profiles | opt-in | – | – | – | – | – | – | – | – | – | – | – | – | – |
| PoE | untested | – | untested | – | ✅ | – | – | – | – | untested | untested | untested | – | – |
| Reset port counters | ✅ | ✅ | ✅ | – | – | – | – | some | ✅ | ✅ | ✅ | – | ✅ | – |
| Restart the switch | opt-in | opt-in | opt-in | – | – | – | – | some | opt-in | opt-in | – | – | – | – |

✅ built in · **some** on the models and firmwares its guide names · **opt-in** off until you turn it on in the settings · **untested** written, never run on a switch · – not
available

**✅ does not mean proven on real hardware.** Each guide says what was measured and what was not. On OpenWrt, many features
also depend on the switch chip and its driver: dragoman tests them and offers only what the driver accepts, and some need a
patched driver or extra packages ([`docs/switch.md`](docs/switch.md#which-features)).
## Help wanted

**Have a switch? You don't need to write code.** Run dragoman in dry run, or `-probe` on OpenWrt, and send a
[hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) with what worked and what
didn't. That is how a starting point becomes a working switch. **Most wanted: an EdgeSwitch other than the
ES-16-XG**, the only one that has run that backend.

**Can code, or work with an AI tool?**

- **Finish a starting point.** Each guide lists what is missing. MikroTik's PoE is written and needs somebody to try it;
  Juniper has neither PoE nor link aggregation; EdgeSwitch's PoE needs somebody to try it; ICX has no link
  aggregation, and its changes need somebody to try them.
- **Add a switch**: Aruba, Arista, Zyxel, Dell, or anything with an API, a command line or SNMP. The UniFi side is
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
reviewed the work and ran the Catalyst and OpenWrt versions on real equipment. The SwOS Lite and TP-Link Easy Smart backends
came from a contributor who ran them on real switches (#43). Others ran the RouterOS (#65) and ICX (#57) backends on theirs.

Treat it as you would any code from a stranger: read what it will send before you let it send it.

## Licence

[GPL-3.0](LICENSE): you may use, change and share it. If you distribute a changed version, you share its source under the same
terms. [`NOTICE`](NOTICE) lists material from other projects and their licences.

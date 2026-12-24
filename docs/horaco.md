# Horaco backend (web-managed 2.5G switches with an RTL8372 or RTL8373)

> **Read-only, and a starting point: no physical switch has run it.** It ran against six of the vendors' own firmwares in an
> emulator ("Proven, and not"). It never changes the switch. A report of what it shows on a real one is what it needs next.

`DEVICE_BACKEND=horaco` shows one of the small web-managed 2.5G switches in the UniFi controller, through its web pages: most have
no API, SNMP or command line. Horaco, Sodola, keepLINK, Hasivo, AMPCOM and others sell them with much the same pages. There are two
generations, and the agent sees by itself which one it has:

- **firmware V1.x**: the VLAN page lists the member ports of every VLAN;
- **firmware V200.x**: the VLAN page lists every port as Access, Trunk or Hybrid.

A page that looks different is reported in the log and nothing is guessed from it. The switches with a MaxLinear chip and the
open-source RTLPlayground firmware have other pages and do not work.

## Running it

    DEVICE_BACKEND=horaco
    HORACO_HOST=192.0.2.10
    HORACO_USER=admin
    HORACO_UPLINK=9

`HORACO_PW` goes in the secrets file (`examples/horaco.env` has the rest). Set `HORACO_UPLINK` to the port that leads to your router;
without it the agent takes the port with the most clients. The agent logs what it found:

    horaco: 192.0.2.10 is a HC-SWTGW218AS on firmware V200.1.16 with 9 ports, SFP+: [9]

The controller draws the ports of the model in `DEVICE_MODEL`. A USW Lite 8 PoE has eight, so it does not draw a ninth.

- **The password crosses the network in clear text** at a login, and the cookie the switch knows a login by is the MD5 of user name
  and password, sent with every page. Use a password that is used nowhere else, and keep the switch on a management network.
- The agent logs in with the language set to English, which it needs to read the pages.
- After a refused login the agent waits ten minutes before it tries again.

## What it shows

| In the controller | From |
|---|---|
| ports: link, speed, duplex, disabled | Port Setting, Port Statistics |
| traffic: packets, and errors (V1.x) or bytes (V200.x) | Port Statistics |
| clients per port and VLAN | MAC Address Information |
| uptime | System Info (V200.x) |

V1.x counts no bytes, so the controller shows no traffic rates for it. The switch lists a link aggregation in place of its
ports: each port then gets the link of the aggregation, and the lowest one its counters and clients. The agent reads at most ten pages of
the MAC table, which on V200.x is 100 clients. It reads every 30 seconds. PoE, spanning tree, port names and neighbours are not
read.

## The controller's settings

Nothing the controller sends reaches the switch: apart from the login, the only form the agent sends is the one that turns to the next
page of the MAC table. It compares the controller's config with the switch's disabled ports, and logs the differences.
VLANs are read too, but compared only if the config names any, as in `docs/fastiron.md`. With `CONTROLLER_URL` set it writes the
switch's own settings into the controller (`docs/seed.md`). The controller still offers settings, and shows them as applied:
remember that they are not.

## Why it does not write yet

V1.x takes a whole VLAN at once and V200.x a whole port, so each needs writes of its own, and a wrong one can cut the agent off. A change
that was not saved is gone after a restart, by what others report, which would be the way back. That has to be seen on a real
switch first. PoE has pages of its own on some models; they differ between vendors.

## Proven, and not

Read with the agent's own code in [rtl51](https://github.com/brennoo/rtl51), which runs the vendors' firmware on an emulated RTL8372
or RTL8373 (2026-12-24):

| Firmware | Ports (2.5G, SFP+) |
|---|---|
| ZX-SWTGW218AS V1.9 and V1.9.1 | 8 + 1 |
| ZX-SWTG124AS V1.9 | 4 + 2 |
| Hasivo PoE V1.9.1 | 8 + 1 |
| HC-SWTGW218AS V200.1.16 | 8 + 1 |
| ZX310S-4T2XH V200.2.5 | 4, a 10G copper port, 1 |

On each: the login and a wrong password, links and counters, 260 clients on one port (V200.x: the first 100), tagged and untagged VLANs and a disabled port,
and that the settings were the same after a config from the controller as before. A link aggregation was read on all but the last,
where the emulated switch did not take one.

What the pages mean was first read from [terraform-provider-hrui](https://github.com/brennoo/terraform-provider-hrui) (no code taken).

Not seen: a physical switch, an adoption by a controller, a link on an SFP+ port, a 10G or 5G link, an aggregation with LACP,
counters above 32 bits, and what the switch does when somebody uses its web page at the same time.

## What to report

Open a [hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) with the model, the firmware
version, the agent's log, and screenshots of the port, VLAN and PoE pages. Take out passwords, MAC addresses and serial numbers.

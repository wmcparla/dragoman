# dragoman

Manage the switches you already own from a UniFi Network controller, alongside your UniFi gear.

An agent speaks UniFi's device protocol to the controller (inform, adoption, configuration) and drives the real
switch: it reports the switch's ports, counters, MAC table and LLDP neighbours, and turns the controller's
configuration into the switch's own. The controller adopts it, shows it in its device list and topology, and
configures it like any of its own switches.

## Which switches

| Switch | State | Run on | Docs |
|---|---|---|---|
| Cisco Catalyst 3850 | **Working** | real switches, production traffic | `docs/cisco.md` |
| OpenWrt on a Realtek RTL9302D | **Working** | a real switch, in daily use | `docs/switch.md` |
| OpenWrt on other Realtek switches (RTL838x, RTL839x, RTL930x, RTL931x) | Starting point | **a virtual machine without a switch chip only** | `docs/switch.md`, "Using it on another switch" below |
| MikroTik, RouterOS 7 | Starting point | **read-only on a CRS326-24S+2Q+; changes on a virtual switch only** | `docs/routeros.md` |
| MikroTik, SwOS Lite (CSS610) | Starting point | **one CSS610-8G-2S+: reading, and every setting on an unused port** | `docs/swos.md` |
| TP-Link Easy Smart (TL-SG108PE) | Starting point | **one TL-SG108PE v2: reading, and every setting on an unused port** | `docs/tplink.md` |
| Juniper EX and QFX (ELS) | Starting point | **a virtual switch only** | `docs/junos.md` |
| Horaco, and the same 2.5G switches as Sodola, keepLINK and others | Starting point, read-only | **six vendor firmwares in an emulator; no physical switch** | `docs/horaco.md` |
| Brocade and Ruckus ICX (FastIron) | Starting point, read-only | one ICX7250-24P on FastIron 08.0.95 | `docs/fastiron.md` |
| TP-Link Omada, Netgear, others with SNMP | Starting point, read-only | **other vendors' virtual switches; no TP-Link or Netgear** | `docs/snmp.md` |
| Anything else | **Your pull request** | | `docs/backends.md` |

> [!IMPORTANT]
> **The starting points are there for people with the hardware to finish.** Most were built and tested
> without a physical switch, and two have run on one switch each, so expect rough edges and missing features, and do not put
> one on a network you need. If you have
> one of these switches, you can take it further than we can: see "Help wanted".

## Help wanted

**Pull requests are open for any other hardware, and for finishing the ones above.** You do not need to write much code
to help:

- **Have a switch that runs OpenWrt?** Run `dragoman-switch -probe` on it (it changes nothing) and open a
  [hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) with the output.
- **Have a MikroTik, TP-Link, Horaco, Juniper, Brocade or Ruckus ICX, or Netgear?** Run it in dry run (the default: it changes nothing) and open a
  [hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) with what worked and what
  did not. That turns "starting point" into "works on this model".
- **Can code, or work with an AI tool?** Pick something that switch's doc lists as not translated or not claimed (MikroTik's
  PoE is written and needs somebody to try it; Juniper has neither PoE nor link aggregation) and open a pull request.
- **Have a different switch?** Aruba, Arista, Ubiquiti EdgeSwitch, Zyxel, Dell, anything with an API, a command
  line or SNMP: `docs/backends.md` is the checklist, and `agent/routeros.py` is an example to copy. Most of the work
  is translating VLANs and ports; the UniFi side is done.

`CONTRIBUTING.md` has the setup and what a pull request needs.

## The two agents

| | On the switch: `dragoman-switch` | Beside the controller: the container |
|---|---|---|
| For | switches running OpenWrt | switches whose own system stays on them |
| Runs on | one Realtek RTL9302D switch (24 x 2.5G, 2 x SFP+), and as a starting point other OpenWrt switches | Catalyst, and as starting points MikroTik, TP-Link Easy Smart, Horaco, Juniper, Brocade and Ruckus ICX, and others over SNMP |
| Written in | Go, one static binary, a service on the switch (`switch/`) | Python, one container per switch (`agent/`) |
| Changes the switch through | OpenWrt's own network config, locally | SSH and RESTCONF (Catalyst), REST (MikroTik RouterOS), the web page's own requests over HTTP (MikroTik SwOS Lite, TP-Link Easy Smart), NETCONF (Juniper); the ICX (SSH), Horaco (web pages) and SNMP backends only read |
| Features | VLANs, port disable and speed, RSTP, port isolation, IGMP snooping, jumbo frames, storm control, mirroring, egress rate limits, blocked clients, DHCP snooping, port security, loop protection, BPDU guard, edge ports and spanning tree off on a port (patched ustpd), voice VLAN (LLDP-MED), a backup uplink, port names, Reset Stats, Restart, IPv4 ACL rules, 802.1X with RADIUS; off by default: link aggregation, flow control, QoS profiles, DHCP servers by name, IGMP fast leave, routing with static routes and DHCP; PoE (untested on hardware); reports MAC tables, LLDP neighbours, temperature and SFP+ modules | Catalyst: VLANs, port names, disable and speed, spanning tree (RSTP or MST), link aggregation, mirroring, storm control, isolation, port security, DHCP snooping, IGMP snooping with querier and router ports, blocked clients, voice VLAN and LLDP-MED, egress rate limits, loop protection, 802.1X with RADIUS, routing between VLANs with static routes and DHCP, switch ACL rules. MikroTik RouterOS and Juniper: VLANs, port names, disable, RSTP with edge ports and BPDU guard, Reset Stats, Restart (off by default); RouterOS also link aggregation, loop protection and IGMP snooping, and PoE that nobody has run yet. MikroTik SwOS Lite: VLANs, port names, disable, RSTP on or off per port. TP-Link Easy Smart: VLANs, port disable. Brocade and Ruckus ICX, SNMP: show the switch, change nothing |
| Docs | `docs/switch.md` | `docs/deploy.md`, `docs/cisco.md`, `docs/routeros.md`, `docs/swos.md`, `docs/tplink.md`, `docs/horaco.md`, `docs/junos.md`, `docs/fastiron.md`, `docs/snmp.md` |

Each claims only what it really does on its hardware, so the controller offers nothing that would silently do
nothing.

> Unofficial community project; not affiliated with or endorsed by Ubiquiti Inc. It contains no Ubiquiti firmware,
> binaries or code: it speaks the device protocol a UniFi switch uses, worked out from observed traffic and other
> open projects (`NOTICE`). Tested with UniFi Network 10.6.109 (self-hosted) and 11.2.51
> (UDM Pro), the SwOS Lite and TP-Link Easy Smart backends with 11.1 (UDM Pro SE).

## Status

- **On the switch (OpenWrt): working.** Since 2026-12-23 `dragoman-switch` runs on an RTL9302D switch, adopted by a UDM
  Pro on Network 11.2 and in everyday use, with no container or other host involved. Checked there, through the
  controller: adoption, VLAN changes, the switch chip's MAC tables, LLDP both ways, port isolation, IGMP snooping,
  broadcast storm control, mirroring and egress rate limits (each done in the switch chip, and measured), blocked
  clients, DHCP snooping, port security, edge ports, a backup uplink, Restart, the jumbo frame MTU, port names, Reset Stats, temperature and SFP+ module details, and the rollback: a config that cut the
  switch off from the controller was undone by the agent after 98 seconds. Also measured in the chip,
  with a patched driver: multicast and unknown-unicast storm control, QoS profiles, MAC ACL rules, and IGMP fast leave, DHCP guarding and spanning tree off on a port. Not done: spanning tree cost per port (`docs/switch.md` says why). Forced port speed, jumbo frames end to end, loop protection against a
  real loop, BPDU guard shutting a port, 802.1X and LLDP-MED with a phone are written but not proven there. On any other OpenWrt switch it is a starting
  point: the agent reads the ports from the switch and offers only the features the driver takes, tried in a virtual
  machine and on fake switches only ("Using it on another switch", below).
- **Beside the controller (Catalyst): working.** Run against a Network 10.6 lab controller and a UDM Pro on Network 11.2
  with two Catalyst 3850s (a 3850-24T presented as a USW Pro 24, a 3850-12XS as a USW Pro Aggregation), including
  production traffic through the 24T.
- **Beside the controller (MikroTik RouterOS 7): a starting point; changes are tested on a virtual MikroTik only.** Run
  against a RouterOS 7.25.3 CHR and a Network 10.6 lab controller, and read-only on a CRS326-24S+2Q+ with Network 10.5.
  **No change was ever made to a physical MikroTik.** The switch chip's hardware offload and PoE (off by default) are
  written but unproven, and port isolation and storm control are not done. Try it on a switch you can afford to lose, in dry run first (`docs/routeros.md`).
- **Beside the controller (Juniper EX and QFX): a starting point, tested on a virtual Juniper only.** It ran
  against a vQFX on Junos 19.4 with working ports, its configuration side also with a Network 10.6 lab controller; **no
  physical Juniper has run it**. That BPDU guard cuts the link is not proven, and link aggregation, PoE, isolation, storm
  control and IGMP snooping are not done (`docs/junos.md`).
- **Beside the controller (MikroTik SwOS Lite): a starting point, on one CSS610-8G-2S+.** Behind a UDM Pro SE everything it
  sets, and the undo, ran on an unused port (`docs/swos.md`).
- **Beside the controller (TP-Link Easy Smart): a starting point, on one TL-SG108PE v2.** Behind a UDM Pro SE everything
  it sets, and the undo, ran on an unused port (`docs/tplink.md`).
- **Beside the controller (Horaco): read-only, a starting point.** It shows the switch and never changes it. It has read six of the
  vendors' firmwares in an emulator; no physical switch and no controller has run it (`docs/horaco.md`).
- **Beside the controller (Brocade and Ruckus ICX): read-only, a starting point.** It shows the switch in the controller
  and never changes it. It was written from recorded output of real switches, on FastIron 08.0.30 to 08.0.90, and has run
  on one ICX7250-24P (`docs/fastiron.md`).
- **Beside the controller (TP-Link Omada, Netgear and other switches with SNMP): read-only, a starting point.** It shows
  the switch in the controller and never changes it. It ran against a virtual MikroTik's and a virtual Juniper's SNMP;
  **no TP-Link or Netgear switch has run it** (`docs/snmp.md`).

## Before you run it

Ubiquiti does not support this, and any controller update can stop it working without notice. Turn off automatic
updates of the Network application and check that the agent still works after each update you install by hand. If
the controller stops accepting it or forgets it, the agent leaves the switch's configuration as it is and the switch
keeps forwarding (a Catalyst with `CISCO_SAVE=0`, until its next reload): you lose management, not the network.

The container holds the keys to your network: a full-privilege login on the switch and, with `CONTROLLER_URL` set, an
API key that can change anything on the controller. Run it on a host only you can reach. The on-switch agent runs as
root on the switch and keeps only its own inform key.

Start either one in dry run, the default: `CISCO_APPLY=0`, `ROUTEROS_APPLY=0`, `SWOS_APPLY=0`, `TPLINK_APPLY=0` or
`JUNOS_APPLY=0` for the container (the Horaco, ICX and SNMP backends never change the switch), and `apply '0'` on the switch. It then logs what it would change instead of changing it.

## How it was written

The code, tests and docs were written by Claude, Anthropic's model, working in Claude Code. The maintainer chose
what to build, reviewed the work and ran the Catalyst and OpenWrt agents on real equipment. The SwOS Lite and TP-Link Easy
Smart backends came from a contributor, who ran them on real switches (#43). Commits name their author, with Claude as
co-author. What the docs call proven was run against a real controller, with the versions given: on a real switch for
the Catalyst, OpenWrt, SwOS Lite and TP-Link Easy Smart, and on a virtual one for RouterOS (reading: on a real one), Juniper and SNMP. The ICX
backend was run by a user on one real switch (#57). Each one's doc says so at the top. What could not be tested (802.1X with a real supplicant, LACP with a partner,
optics with DOM) is marked as not proven. Treat it as you would any code from a stranger: read what it will send
before you let it send it.

## How it works

1. **Inform.** The agent POSTs an encrypted status report to the controller's `:8080/inform` every few seconds, in
   the same packet format and with the same fields a real switch sends (`docs/protocol.md`).
2. **Adoption.** An unadopted device reports with the well-known default key. When an admin presses Adopt, the
   controller logs in to the device over SSH with the factory login and runs `syswrapper.sh set-adopt <url>
   <key>`; the container runs a small SSH server that accepts exactly that. A controller that sees the device behind
   another address skips SSH and sends the key in its answer to the next inform; both agents take that, and it is
   the only way the on-switch agent is adopted (`docs/switch.md`, "Adoption"). Once adopted, the container takes the
   site's device credentials instead, and gives that login the switch's own CLI as its console.
3. **Configuration.** The controller answers informs with `setparam` messages carrying `system_cfg`, about 400
   lines of `key=value` settings. The agent translates what it understands and applies the difference to the
   switch; each backend's doc has the table of what becomes what (`docs/switch.md` for OpenWrt). A change that cuts the
   agent off is undone on OpenWrt, RouterOS and Juniper. SwOS Lite and TP-Link Easy Smart cannot do that, so there a config
   that would change the uplink's untagged VLAN or disable the uplink is refused.
4. **State.** The agent reads the switch and reports link, speed, counters, MAC table, LLDP neighbours, uptime, CPU,
   memory, temperature and SFP modules, and for a Catalyst also fans, as far as the switch can tell: a TP-Link Easy Smart has
   no MAC table or LLDP to read, for example. The controller shows them as the device's own.

## Layout

| Path | What |
|---|---|
| `agent/` | The container's agent and its image (`Dockerfile`, `requirements.txt`, `healthcheck.py`): `settings.py` (every setting, checked at start), `inform.py` (packet format), `sshd.py` and `devauth.py` (adoption, device SSH), `dragoman.py` (main loop, simulated backend), `backend.py` (what a backend implements: the abstract class every backend subclasses, controller command dispatch, PoE hooks; `docs/protocol.md`, "Backends"), `capabilities.py` (the capability bits claimed for what a backend honours), `lifecycle.py` (cfgversion after apply, authkey gate, missed Forget, URL checks), `mactimes.py` (MAC learn times), `rates.py` (port byte rates), `oneoff.py` (locate, restart, upgrade), `seed.py` and `controller_api.py` (first push after adoption, seeding the controller: `docs/seed.md`), `cisco.py` (Catalyst backend) with its feature modules `cisco_*.py` (`docs/cisco.md`), `routeros.py` (MikroTik, `docs/routeros.md`), `swos.py` (MikroTik SwOS Lite, `docs/swos.md`), `tplink.py` (TP-Link Easy Smart, `docs/tplink.md`), `junos.py` (Juniper, `docs/junos.md`), `fastiron.py` (Brocade and Ruckus ICX, read-only, `docs/fastiron.md`) and `snmp.py` (read-only, `docs/snmp.md`) on `polled.py` and `portcfg.py` (the base all but the Catalyst share: `docs/backends.md`), `openwrt_*.py` (the OpenWrt translators, not yet a backend: `docs/openwrt.md`), `blocklist.py` (the controller's blocked clients), `pin.py` (the switch's certificate and host key, pinned on first use), `webread.py` (size limit and no redirects for the APIs it asks), `redact.py` |
| `switch/` | The on-switch agent for OpenWrt, in Go (`docs/switch.md`): its translators (a port of `agent/openwrt_*.py`), the inform loop on unifi-emu's `inform.Session`, and `openwrt/` with the init script and an example settings file |
| `cisco/` | Bootstrapping a Catalyst over its console: `base-config.txt`, `console.py`, `setup-switch.sh` |
| `tools/` | `decode-pcap.py` (decode captured inform traffic, secrets removed), `lab-tests.py` and `lab-shots.js` (tests against a lab controller), `sanitize-replies.py` (scrub recorded controller replies into fixtures), `env-table.py` (the settings table in `docs/deploy.md`) |
| `tests/` | unit tests, the replay harness `replay.py` with recorded controller sequences in `fixtures/replay/` (`docs/testing.md`) |
| `docs/` | `deploy.md`, `protocol.md`, `cisco.md`, `routeros.md`, `swos.md`, `tplink.md`, `horaco.md`, `junos.md`, `fastiron.md`, `snmp.md`, `openwrt.md`, `switch.md`, `seed.md`, `testing.md`, `backends.md` (adding a backend) |
| `examples/` | a compose stack for two Catalysts with their settings files, and a settings file for each other backend |
| `.github/workflows/ci.yml` | unit tests, the image (amd64, arm64) and the on-switch agent's tests and builds (MIPS, ARM) on every push; a `v*.*.*` tag publishes the image and attaches the on-switch binaries to the release |
| `NOTICE` | material taken from other projects, with their licences |
| `CONTRIBUTING.md`, `SECURITY.md` | how to contribute; how to report a vulnerability |

## Running it on an OpenWrt switch

On any switch but the RTL9302D above, read the next section first. Take the binary for the switch's processor from a
release (`dragoman-switch-linux-mips-softfloat` for every Realtek switch; `SHA256SUMS` beside it) or build it (Go 1.27), add it
with its init script and settings file to the OpenWrt image or copy them onto the running switch, set the
controller's address, the switch's MAC and the uplink port in `/etc/config/dragoman`, and enable the service:
`switch/openwrt/README.md`, which also lists the OpenWrt packages some features need (`ustp` for RSTP, tc for storm
control, mirroring and egress rate limits). Then, in this order:

1. Leave `apply '0'` and adopt the switch (`docs/switch.md`, "Adoption", for the `ip` setting that needs).
2. Set the switch's ports in the controller to match how it is configured now, and read the changes the agent logs
   (`logread -e dragoman`) until they are only what you expect.
3. Set `apply '1'` and restart the service. Keep another way in, such as the serial console, for the first apply.

## Using it on another switch

What it takes depends on what the switch runs. Only the RTL9302D switch has been done.

| The switch | What it takes |
|---|---|
| Runs OpenWrt, Realtek RTL838x, RTL839x, RTL930x or RTL931x (Zyxel GS1900, Netgear GS108T and GS310TP, D-Link DGS-1210, HPE 1920 and many more) | The released binary and a settings file, then a careful test: the list below. **No such switch but one has run it** |
| Runs OpenWrt on another chip, with a DSA driver | The same, with the release's binary for its processor, and a network config in the form the agent expects |
| Could run OpenWrt, but has no port | Port OpenWrt to the board first (a way into the bootloader, a device tree, the PHYs and SFP cages). This is most of the work, and it has nothing to do with dragoman |
| Another Linux with root access (SONiC, some vendor systems) | New code for reading and changing the switch in place of the `uci` parts: `host.go`, the translators and the plan. The inform, adoption and LLDP code can be reused |
| A closed system (Catalyst IOS XE, most managed switches) | Not possible on the switch. Write a backend for the container instead: `docs/backends.md` |

For a switch that already runs OpenWrt:

1. **Look first.** Copy the binary to the switch's `/tmp` and run `/tmp/dragoman-switch -probe`. It changes nothing and prints
   the board, chip, ports, features and free flash, without MACs, serial numbers or addresses. Check that the ports, their
   kinds and speeds are right; the settings can correct them (`docs/switch.md`, "Which ports"). **Post the output as a
   [hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) even if you go no
   further.**
2. **Settings.** `model`, `model_display` and `sysid` should name a UniFi model with the same ports, and `uplink` is the port
   toward the controller: it must be right, as it is what the agent protects, and with DHCP snooping (on by default in
   UniFi) the only port DHCP servers are heard on.
3. **Room.** The binary takes about 1.5 MB of an image. Many of these boards have 16 MB of flash in all or less.
4. **Network config.** The agent expects one VLAN-filtering bridge called `switch`, and the switch's own address on an
   interface called `lan` on `switch.<vlan>`. OpenWrt's Realtek images start that way; most other targets use `br-lan`
   and have to be changed first. A section that clashes and is not in the agent's takeover list (`docs/switch.md`,
   "Takeover") makes it refuse the config and name the section.
5. **What the driver does in hardware.** The agent claims port isolation, storm control, mirroring, egress limits, DHCP and IGMP
   snooping, loop protection and jumbo frames only where the driver takes them (`docs/switch.md`, "Which features", with what each Realtek
   family has). **That a driver takes a setting does not prove that the chip acts on it**: measure what you rely on, as
   "Proven on hardware" there does, and turn off in the settings what does not work.
6. **PoE.** The agent uses OpenWrt's `realtek-poe` daemon or the kernel's PoE drivers, whichever the switch has
   (`docs/switch.md`, "PoE"). No switch with PoE has run it.
7. **First run.** Dry run, then apply with the rollback on, as above. Test the rollback on purpose before you rely on
   it.

A pull request that makes a switch work better is welcome: say what you ran it on and what you saw (`CONTRIBUTING.md`).

## Running the container

One container per switch, next to (or with a route to) the controller, from the image in `agent/`
(`ghcr.io/wmcparla/dragoman:<version>` for a release, or `docker build -t dragoman agent/`). All settings are
environment variables; `docs/deploy.md` has the table of every one, a compose example (`examples/`), the networking
(informs, the published adoption SSH port, `DEVICE_IP`), secrets and the health check. The agent checks every setting
before it starts and exits with code 78, one line per problem, on a wrong one. Manage a Catalyst through its
management port (out of band): on a switch managed in band the agent does not route, so nothing it writes can cut
off its own access (`docs/cisco.md`, "Management").

Changing `DEVICE_MAC` makes a new device: the controller must adopt it again and starts it from default port
settings. The agent holds that first config until it matches the switch, and with `CONTROLLER_URL` set it writes
the switch's port settings into the controller so that it does (`docs/seed.md`); without it, set the ports in the
controller by hand and the hold ends by itself. While applying, the agent refuses an adoption with the factory
login (it is public) or over inform unless the first push is held and the adoption keeps it on the controller in
`INFORM_URL`.

## Contributing

Pull requests for any switch are welcome ("Help wanted", above). `CONTRIBUTING.md` covers setting up, the tests, what a
change needs and how to add a switch backend (`docs/backends.md`). Report security problems privately (`SECURITY.md`), not in an issue.

## Licence

GPL-3.0 (`LICENSE`): you may use, change and share it, and if you distribute a changed version you share its source
under the same terms. Material taken from MIT-licensed projects is listed in `NOTICE` with their licence.

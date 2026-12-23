# dragoman

Manage the switches you already own from a UniFi Network controller, alongside your UniFi gear.

An agent speaks UniFi's device protocol to the controller (inform, adoption, configuration) and drives the real
switch behind it: it reports the switch's ports, counters, MAC table and LLDP neighbours, and turns the
controller's configuration into the switch's own commands. The controller adopts it, shows it in its device list
and topology, and configures it like any of its own switches: VLANs, port names, disable and speed, spanning tree
(RSTP or MST), link aggregation, mirroring, storm control, isolation, port security, DHCP snooping, IGMP snooping
with querier and router ports, blocked clients, voice VLAN and LLDP-MED, egress rate limits, loop protection,
802.1X with RADIUS, routing between VLANs with static routes and DHCP, and switch ACL rules. A backend claims only
what it really does on its hardware (`agent/capabilities.py`), so the controller offers nothing that would silently
do nothing; an operator can withhold more (`DEVICE_FEATURES_OFF`).

> Unofficial community project; not affiliated with or endorsed by Ubiquiti Inc. It contains no Ubiquiti firmware,
> binaries or code: it speaks the device protocol a UniFi switch uses, worked out from observed traffic and other
> open projects (`NOTICE`). Tested with UniFi Network 10.6.109 (self-hosted) and 11.2.51 (UDM Pro).

Status: working against a UniFi Network 10.6 lab controller and a UDM Pro on Network 11.2, with two Cisco
Catalyst 3850s behind it (a 3850-24T presented as a USW Pro 24, a 3850-12XS as a USW Pro Aggregation), including
production traffic through the 24T. For OpenWrt switches (Realtek RTL930x) there is an agent that runs on the switch
itself, `dragoman-switch` (`docs/switch.md`), not yet run on hardware.

## Before you run it

Ubiquiti does not support this, and any controller update can stop it working without notice. Turn off automatic
updates of the Network application and check that the agent still works after each update you install by hand. If
the controller stops accepting it or forgets it, the agent leaves the switch's configuration as it is and the switch
keeps forwarding (with `CISCO_SAVE=0`, until its next reload): you lose management, not the network.

The agent holds the keys to your network: a full-privilege login on the switch and, with `CONTROLLER_URL` set, an
API key that can change anything on the controller. Run it on a host only you can reach. Start with
`CISCO_APPLY=0`: the agent then logs the commands it would send instead of sending them.

## How it was written

The code, tests and docs were written by Claude, Anthropic's model, working in Claude Code. The maintainer chose
what to build, reviewed the work and ran it on real equipment. Commits are authored by the maintainer with Claude as
co-author. What the docs call proven was run against a Catalyst 3850 and a real controller, with the IOS version and
controller version given. What could not be tested (802.1X with a real supplicant, LACP with a partner, optics with
DOM) is marked as not proven. Treat it as you would any code from a stranger: read what it will send before you let
it send it.

## How it works

1. **Inform.** The agent POSTs an encrypted status report to the controller's `:8080/inform` every few seconds, in
   the same packet format and with the same fields a real switch sends (`docs/protocol.md`).
2. **Adoption.** An unadopted device reports with the well-known default key. When an admin presses Adopt, the
   controller logs in to the device over SSH with the factory login and runs `syswrapper.sh set-adopt <url>
   <key>`; the agent runs a small SSH server that accepts exactly that. A controller that sees the device behind
   another address skips SSH and sends the key in its answer to the next inform; the agent takes that too
   (`docs/protocol.md`, "Adoption"). Once adopted it takes the site's device credentials instead, and gives that
   login the switch's own CLI as its console.
3. **Configuration.** The controller answers informs with `setparam` messages carrying `system_cfg`, about 400
   lines of `key=value` settings. A backend translates what it understands and applies the difference to the
   switch (`docs/cisco.md` for the Catalyst backend).
4. **State.** The backend reads the switch on every inform: link, speed, counters, MAC table, LLDP neighbours,
   uptime, CPU, memory, temperature, fans and SFP modules. The controller shows them as the device's own.

## Layout

| Path | What |
|---|---|
| `agent/` | The agent and its image (`Dockerfile`, `requirements.txt`, `healthcheck.py`): `settings.py` (every setting, checked at start), `inform.py` (packet format), `sshd.py` and `devauth.py` (adoption, device SSH), `dragoman.py` (main loop, simulated backend), `backend.py` (what a backend implements: the abstract class both backends subclass, controller command dispatch, PoE hooks; `docs/protocol.md`, "Backends"), `capabilities.py` (the capability bits claimed for what a backend honours), `lifecycle.py` (cfgversion after apply, authkey gate, missed Forget, URL checks), `mactimes.py` (MAC learn times), `rates.py` (port byte rates), `oneoff.py` (locate, restart, upgrade), `seed.py` and `controller_api.py` (first push after adoption, seeding the controller: `docs/seed.md`), `cisco.py` (Catalyst backend) with its feature modules `cisco_*.py` (`docs/cisco.md`), `openwrt_*.py` (the OpenWrt translators, not yet a backend: `docs/openwrt.md`), `blocklist.py` (the controller's blocked clients), `pin.py` (the switch's certificate and host key, pinned on first use), `redact.py` |
| `switch/` | The on-switch agent for OpenWrt, in Go (`docs/switch.md`): its translators (a port of `agent/openwrt_*.py`), the inform loop on unifi-emu's `inform.Session`, and `openwrt/` with the init script and an example settings file |
| `cisco/` | Bootstrapping a Catalyst over its console: `base-config.txt`, `console.py`, `setup-switch.sh` |
| `tools/` | `decode-pcap.py` (decode captured inform traffic, secrets removed), `lab-tests.py` and `lab-shots.js` (tests against a lab controller), `sanitize-replies.py` (scrub recorded controller replies into fixtures), `env-table.py` (the settings table in `docs/deploy.md`) |
| `tests/` | unit tests, the replay harness `replay.py` with recorded controller sequences in `fixtures/replay/` (`docs/testing.md`) |
| `docs/` | `deploy.md`, `protocol.md`, `cisco.md`, `openwrt.md`, `switch.md`, `seed.md`, `testing.md`, `backends.md` (adding a backend) |
| `examples/` | a compose stack for two switches, with settings files |
| `.github/workflows/ci.yml` | unit tests, the image (amd64, arm64) and the on-switch agent's tests and MIPS build on every push; a `v*.*.*` tag publishes the image |
| `NOTICE` | material taken from other projects, with their licences |
| `CONTRIBUTING.md`, `SECURITY.md` | how to contribute; how to report a vulnerability |

## Running the agent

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

`CONTRIBUTING.md` covers setting up, the tests, what a change needs and how to add a switch backend
(`docs/backends.md`). Report security problems privately (`SECURITY.md`), not in an issue.

## Licence

GPL-3.0 (`LICENSE`): you may use, change and share it, and if you distribute a changed version you share its source
under the same terms. Material taken from MIT-licensed projects is listed in `NOTICE` with their licence.

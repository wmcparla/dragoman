# Contributing

Bug reports, hardware reports, fixes and pull requests for any other switch are all welcome. Most backends are starting points
for somebody with the hardware to finish: each guide says what it has run on.
This page is what a change needs to be merged.

## Setting up

Python 3.13, from the repository root:

    python3 -m venv .venv && . .venv/bin/activate
    pip install -r requirements-dev.txt
    python -W ignore -m unittest discover -s tests -t .
    python tools/env-table.py --check
    pip-audit -r agent/requirements.txt --require-hashes --no-deps --disable-pip
    pip-audit -r requirements-dev.txt

The on-switch agent (`switch/`, `docs/switch.md`) needs Go 1.27, from `switch/`:

    gofmt -l . && go vet ./... && go test ./...
    ./build.sh dist     # the release binaries: MIPS and ARM

The ESP32 firmware (`esp32/`, `docs/esp32.md`) needs ESP-IDF 5.5, from `esp32/`:

    idf.py build
    python test/check.py "$(bash test/run.sh | tail -1)"
    bash carrier/build.sh     # only after a change to carrier/carrier.c; needs SDCC

That is what CI runs (the pip-audit steps check the pinned Python packages against published advisories), and it
needs no switch and no controller (`docs/testing.md`). To try the agent against a controller, use a throwaway one in Docker
(`docs/testing.md`, "Lab controller"), never the one that runs your network.

## What a change needs

- **Tests.** Translators are pure functions from `system_cfg` to the switch's commands; test them with fixtures,
  not hardware. A change to the inform loop or adoption needs a replay test (`tests/replay.py`).
- **The docs, in the same change.** The docs describe what is true now: edit the paragraph that is wrong, don't
  add a note below it. A new setting goes in `agent/settings.py` and then `python tools/env-table.py` regenerates
  the table in `docs/deploy.md`.
- **What you ran it on.** For anything that touches a switch or a controller, the pull request says which switch
  and firmware, which controller and version, and what you saw. The backend's doc records it the same way. If you
  could not test something on hardware, say so: it can still be merged, marked as not proven.
- **The tables.** A new backend gets a row in the README's "Does it work with my switch?", marked *(next release)* until it is
  in one, and one that changes the switch a column in `docs/features.md`. `tests/test_readme.py` compares both with the code.
- **Honest claims.** A backend claims a feature to the controller (`features` in its class) only when the switch
  really does it, including undoing it when the setting goes back to default. Claiming something so that a
  control appears in the UI, when it does nothing on the switch, will not be merged.

Commit subjects follow Conventional Commits, `type(scope): summary`, as the history does: types `feat`, `fix`,
`docs`, `test`; scopes such as `agent`, `cisco`, `openwrt`, `switch`, `image`, `tests`.

## Fixtures and captures

Nothing from your own network goes in the repository. Before you commit a fixture:

- Controller replies and `system_cfg` files: run `tools/sanitize-replies.py`. It maps MACs to `02:00:00:00:00:NN`,
  addresses to `192.0.2.N`, ids to zero-based ones, and replaces secrets, names and the time zone.
- Switch output (running configs, RESTCONF answers): replace addresses, MACs, serial numbers, host names and
  descriptions by hand, using documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`,
  `198.18.0.0/15`) and locally administered MACs.
- Inform traffic: `tools/decode-pcap.py` removes keys and passwords, but not addresses or names.

The tools miss fields they do not know, so read every file before you commit it. Also don't commit firmware,
controller code or anything else copied from Ubiquiti. Field names and how the controller behaves are fine:
they are what the protocol docs record.

## Where things are

| Path | What |
|---|---|
| `agent/` | The container's agent and its image: the list below |
| `switch/` | The on-switch agent for OpenWrt, in Go (`docs/switch.md`): its translators, the inform loop on unifi-emu's `inform.Session`, and `openwrt/` with the init script and an example settings file. `cmd/dragoman-guestshell`, `internal/iosxe` and `guestshell/` are the Guest Shell experiment (`docs/guestshell.md`) |
| `esp32/` | Firmware for an ESP32 wired to an unmanaged TP-Link TL-SG108, in C for ESP-IDF (`docs/esp32.md`). `test/run.sh` tests it on a PC |
| `cisco/` | Bootstrapping a Catalyst over its console: `base-config.txt`, `console.py`, `setup-switch.sh` |
| `tools/` | `decode-pcap.py` (decode captured inform traffic, secrets removed), `lab-tests.py` and `lab-shots.js` (tests against a lab controller), `lab-stack.py` (the simulated stack against a throwaway controller), `sanitize-replies.py` (scrub recorded controller replies into fixtures), `env-table.py` (the settings table in `docs/deploy.md`) |
| `tests/` | unit tests, the replay harness `replay.py` with recorded controller sequences in `fixtures/replay/` (`docs/testing.md`) |
| `docs/` | a guide for each switch, and `deploy.md` (running the container), `protocol.md` (what UniFi and the agent say to each other), `backends.md` (adding a backend), `accesspoint.md` (showing an access point), `seed.md` (the first push), `testing.md` |
| `examples/` | `one-switch.yaml` (setting up by hand, `docs/deploy.md`), `compose.yaml` (two Catalysts) with their settings files, and a settings file for each other backend |
| `unraid/`, `ca_profile.xml` | the template for Unraid's Community Applications and its icon; the publisher file it wants in the root (`docs/unraid.md`) |
| `.github/workflows/ci.yml` | unit tests, the image (amd64, arm64) and the on-switch agent's tests and builds (MIPS, ARM) on every push; a `v*.*.*` tag publishes the image and attaches the on-switch binaries to the release |
| `.github/workflows/lab-stack.yml` | `tools/lab-stack.py` on a GitHub runner, started by hand (`docs/testing.md`, "Stack test") |
| `NOTICE` | material taken from other projects, with their licences |
| `CONTRIBUTING.md`, `SECURITY.md` | how to contribute; how to report a vulnerability |

In `agent/`, each module says at its top what it does:

- **the agent**: `dragoman.py` (main loop, simulated switch), `settings.py` (every setting, checked at start), `envfile.py` (the
  settings file), `discover.py` and `frontports.py` (what it finds out about its switch),
  `configure.py`, `changes.py` and `check.py` (the commands to set up, to turn changes on, and to find out what is wrong),
  `supervise.py` (what the image starts), `web.py` with `web/`, `webauth.py`, `wizard.py`, `webprobe.py`, `guided.py` and `live.py` (the web page), `onboard.py` (what both kinds of setup share), `inform.py` (packet
  format), `identity.py` (what each UniFi model says of itself), `lifecycle.py`, `oneoff.py` (locate, restart, upgrade), `sshd.py` and
  `devauth.py` (adoption, device SSH), `seed.py` and `controller_api.py` (the first push), `healthcheck.py`,
  `facts.py` and `report.py` (the hardware report);
- **what backends build on**: `backend.py` (the interface), `polled.py` and `portcfg.py` (the base all but the Catalyst share),
  `capabilities.py` (what the controller is told the switch can do), `clishell.py` and `cliwrite.py` (a switch with a command line),
  `accesspoint.py`, `webread.py`, `pin.py` (the switch's certificate and host key), `blocklist.py`, `mactimes.py`, `rates.py`, `redact.py`;
- **the backends**: `docs/backends.md` lists them with their modules.

## Adding a backend

`docs/backends.md` is the checklist. The agent around the backend (inform, adoption, capability claims) stays the
same, so a backend is mostly translators plus a way to read the switch's state. **Any other switch is welcome** (Aruba,
Arista and so on). A backend may start on a virtual switch, or read-only, as long as its doc says so
at the top. These exist and need somebody with the hardware:

- **MikroTik RouterOS 7** has changed ports without a link on an RB951G and a CRS305 (`docs/routeros.md`).
  Reports of traffic through a changed port, trying PoE (`ROUTEROS_POE`), and isolation and storm control are what it needs next.
- **MikroTik SwOS Lite** (`docs/swos.md`), **full SwOS** (`docs/swos_full.md`) and **TP-Link Easy Smart** (`docs/tplink.md`) have each
  run on one switch: reports from other models are what they need next.
- **Zyxel GS1200** (`docs/zyxel.md`) has run on one GS1200-8: reports from a GS1200-5 and from other firmware are what it needs next.
- **Netgear GS308Ev4** (`docs/netgear_web.md`) is shown only, and has run on one switch: a report from newer firmware, the Advanced 802.1Q
  mode and changing VLANs are what it needs next.
- **Horaco** and the same switches under other brands (`docs/horaco.md`): showing and changing VLANs have run on a real
  HC-SWTGW218AS (V1.9.1) and GoodTop GT-ST018M (V200.1.8), including a power cut on the GoodTop. Reports from other models and
  firmware come next. PoE is missing.
- **Juniper EX and QFX** has changed only a virtual Juniper, and read two physical EX2300-C-12P in dry run and one EX3400-24P
  read-only (`docs/junos.md`): a change on a physical switch, on a port that does not matter, comes next.
- **Brocade and Ruckus ICX** (`docs/fastiron.md`): showing and changing a port's untagged VLAN have run on one ICX7250-24P. Reports of
  tagged VLANs, PoE and other models come first, then link aggregation and port speeds.
- **Cisco SG200-08P** (`docs/sg200.md`) reads one real switch on 1.0.8.3. Reports from the SG200-08 and from an SG200-08P delivering power would help. Keep login files and raw pages private.
- **Cisco SG350** and the rest of the 350 and 550 series (`docs/sg350.md`): written from the command reference, run on a simulated switch only. A
  read-only report from a real one comes first.
- **Ubiquiti EdgeSwitch** (`docs/edgeswitch.md`): VLANs and most port settings work on one ES-16-XG. Reports from other models come first,
  then spanning tree, link aggregation and PoE (`EDGESWITCH_POE`).
- **Dell N-Series** (`docs/dellos6.md`) works on an N2048P, an N1124T-ON and an N1124P-ON, with VLANs, port speeds, PoE and ports off and on changed from UniFi. Reports from other models come first, then link aggregation,
  spanning tree, access lists and routing with real traffic.
- **RTLPlayground** (`docs/rtlplayground.md`): showing has run on three real switches, and changing on one, a GoodTop GT-ST018M: an unused
  port off and on, its untagged VLAN and a tagged one. Reports of PoE, port names and changes on other models come next.
- **TP-Link Omada and Netgear** are shown read-only over SNMP (`docs/snmp.md`), so far on two Netgear GS348T. That model can be
  changed too, as an option (`docs/gs348t.md`). Reports from other models come first. Setting VLANs on them needs somebody with
  the switch, to see what each model accepts and what undoes a change that cuts the agent off.
- **Linux bridge** (`docs/linuxbridge.md`) is shown only, and has run on one Firewalla Gold SE, with the learned addresses left out.
  Reports from other Linux hosts come first, above all from a plain two-port bridge: where does Network place the bridge and its
  clients? Then come ideas for how VLAN-aware bridges, bonds and virtual ports should look in UniFi.
- **A Catalyst from its own Guest Shell** (`docs/guestshell.md`) is an experiment that has run on no switch: the output of
  `dragoman-guestshell -probe` from a 3650 or 3850 is the first thing it needs.
- **Unmanaged switches with an ESP32** (`docs/esp32.md`) works on one TL-SG108, in daily use. The chip's ID and a copy of its settings memory from other cheap switches
  come first, then reports from other TL-SG108s.
- **OpenWrt switches** (`docs/switch.md`): the on-switch agent reads the ports and features of any switch with a DSA driver,
  and has run on a Realtek RTL9302D, two with an RTL9303 and one with an RTL8380. The output of `dragoman-switch -probe` from any other is the first thing it
  needs; then what each feature really does there.

Open an issue before you start a large one, so two people don't build the same thing.

## Code written with AI

This repository was written by Claude (see the README), so AI-assisted contributions are fine. They meet the
same bar as any other: you have read the change, you have run it, and the pull request describes in your own
words what you checked. Say that a tool wrote it. A change nobody has run against a switch, real or
virtual, will be sent back, whoever or whatever wrote it. Say which of the two it was.

## Reporting a bug

Include the controller version and whether it is self-hosted or a UniFi OS console, the backend, the switch model
and firmware, the `DEVICE_MODEL` it poses as, and the agent's log around the problem. The agent removes secrets from
its message log, but its other output holds your addresses and MACs: scrub what you paste.

Security problems go through `SECURITY.md`, not an issue.

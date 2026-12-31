# RTLPlayground backend (RTL8372 / RTL8373)

> **Showing works on three real switches, and changing on one of them (an unused port off and on, its untagged VLAN and a tagged
> one, issue #234).** PoE and port names have changed only on a mock. PoE support requires [RTLPlayground/firmware#1116](https://github.com/RTLPlayground/firmware/pull/1116),
> which is still open. Start with `RTLP_APPLY=0` (the default dry run) first.

`DEVICE_BACKEND=rtlplayground` manages RTL8372/RTL8373 switches running [RTLPlayground](https://github.com/RTLPlayground/firmware)
through their native JSON endpoints and `POST /cmd` CLI interface.

It has run on the MokerLink `POE-2G040210GSM` (dry run) and the GoodTop GT-ST018M. The switch must already run RTLPlayground: this
backend does not work with the maker's own firmware. On a MokerLink that still has it, we have no report of any backend working.

## Running it

[The setup command](setup.md) asks for what it needs and writes the files. By hand:

    DEVICE_BACKEND=rtlplayground
    RTLP_HOST=192.0.2.10
    RTLP_UPLINK=6
    RTLP_APPLY=0

`examples/rtlplayground.env` has these and the rest. `RTLP_PW` goes in the secrets file (`RTLPlayground` uses a password-only login over plain HTTP; use a dedicated password
on a management network).

| Variable | Default | Meaning |
|---|---|---|
| `RTLP_HOST` | required | Switch management address |
| `RTLP_PORT` | `80` | HTTP port |
| `RTLP_PW` | required | Web UI password (secret) |
| `RTLP_UPLINK` | unset | Uplink port (required when `RTLP_APPLY=1`) |
| `RTLP_PROTECT` | unset | Ports that must never be changed (refuses the whole config) |
| `RTLP_POE` | `1` | `1` reads and controls PoE via `/poe.json` and `poe port` |
| `RTLP_APPLY` | `0` | `1` sends commands via `POST /cmd`; `0` logs a dry run |
| `RTLP_READ_ONLY` | `0` | `1` hides VLAN/PoE capabilities and never changes the switch |
| `RTLP_LLDP` | unset | Optional LLDP neighbours the API does not list: `port=mac[/port]`, comma-separated (`7=74:83:c2:12:34:56/46`) |

## Where the agent may run

> **After a lockout, only turning the switch off and on brings it back**, and only if the change was not saved on its web page. By
> itself the agent protects **only the uplink's link, PoE and untagged VLAN, and the VLAN the switch is managed in on it**. Every
> other port, and every other tagged VLAN, is the controller's to change.

So the machine that runs the agent, and everything between it and the switch, must reach the switch through the uplink: not on another
port of this switch. The same goes for the UniFi controller, and for anything else you cannot afford to lose. If one of them has to be
on another port, name that port in `RTLP_PROTECT`, e.g. `RTLP_PROTECT=3,5-7`.

## What it reads

- `/information.json`: uptime, hostname, firmware/PCB version, chip temperature
- `/ports.json` + `/traffic.json`: link state, speed, copper admin enable, SFP+ presence (`sfp_found`) and DDM info, packet/error counters
- `/counters.json?port=N`: 64-bit received/transmitted byte counters (MIB counters 0 and 1, `rx_bytes`/`tx_bytes`), which give the controller port traffic rates (`rx_bytes-r`/`tx_bytes-r`/`bytes-r`). The switch is read every 10 s, below the 15 s between informs, so each inform carries fresh counters; the controller computes its rates from the change between informs, and repeated counters would show 0 then double. When the endpoint is unavailable or fails/times out, the failure is logged once and the byte counters are omitted, not faked as `0`
- `/l2.json`: MAC table entries per port/VLAN using unprefixed hex `idx` pagination
- `/vlanlist.json` + `/vlan.json?vid=N`: VLANs and active management VLAN (`mgmt`)
- `/poe.json`: per-port admin state, delivery state, class, voltage (`v2 / 2`), current (mA), and computed wattage

## Neighbours for the topology

RTLPlayground sends LLDP and keeps it link-local per port, but its JSON API and CLI do not list the neighbours:
`/lldp.json` is only the switch's own LLDP on/off and each port's permission, and `lldp` on the CLI takes only `on|off`.
The agent reports the switch's own MAC, which is in its LLDP frames, as its `service_mac`, so the controller does not draw a second,
unknown switch and that MAC does not have to be changed to `DEVICE_MAC` (seen on a GoodTop GT-ST018M
with its factory MAC: one switch, on the right port).
A switch behind a UniFi device is placed from that device's own LLDP. To show a device the switch is the parent of, name
it in `RTLP_LLDP`:

    RTLP_LLDP=7=74:83:c2:12:34:56/46

Comma-separated `port=chassis_mac[/remote_port]` entries. While that port has a link, the entry goes into `lldp_table`
(with `port_id` `Port 46` when the remote port is given), and the address is added to the port's `mac_table` when the
switch's FDB does not list it. The second part is for a device dragoman poses with a `DEVICE_MAC` that differs from its
wire address: the parent's FDB never holds that address, so the controller would not know which port it is on and would
show the port's last client instead (issue #234). Only list devices dragoman poses; the upstream UniFi switch is already
placed from its own LLDP.

## What it writes (`RTLP_APPLY=1`)

- VLANs (`vlan <vid> <ports...>`, `vlan <vid> d`) and PVID (`pvid <p> <vid>`)
- Copper port enable/disable (`port <p> on|off`) — SFP+ cages stay enabled since the CLI ignores disable on `SDS_SFP`
- Port names (`port <p> name <safe>`, or `port <p> name` to clear) sanitized to `[A-Za-z0-9_.\-]` (max 31 chars)
- PoE mode (`poe port <p> on|off`) and power-cycle (`poe port <p> reset`)

## Safety guards

- Refuses the whole config if any port in `RTLP_PROTECT` would change (VLANs, enable, name, or PoE)
- Refuses disabling the copper uplink, turning its PoE off, changing its native VLAN, or removing `mgmt_vlan` from it, and
  does not power-cycle it
- Does not power-cycle any port while the first config is held (`docs/seed.md`)
- Sends nothing when `RTLP_UPLINK` or `RTLP_PROTECT` names a port the switch does not have, or `RTLP_UPLINK` one without a link
- Reads the whole config back for up to 20 s after a change, and compares the members of every VLAN it wrote with what it sent. If
  a command failed or something differs, it puts the old settings back, with the members those VLANs had, also when VLAN 1 had none
  (a VLAN it had deleted comes back without its name). If the change cut the agent off, it cannot:
  turn the switch off and on, which brings its saved settings back
- Refuses removing all ports from VLAN 1 or `mgmt_vlan`
- A port that was an untagged member of two VLANs before is not reported and no reason for a change, as UniFi knows one untagged VLAN
  per port. A change to one of these VLANs leaves the port only in the VLAN of its PVID. For the uplink or a port in `RTLP_PROTECT`,
  the whole config is refused instead: make the port's PVID and its untagged VLAN the same on the switch first
- Refuses an enabled port without an untagged VLAN: on this switch a port always has a PVID. A port disabled in UniFi keeps its VLANs
- PoE counts for the first push: while it differs from UniFi, the config is held (`docs/seed.md`)
- Not translated (dropped with a note in `fit()`): edge ports, BPDU guard, per-port STP disable, LAG, loop protection, port isolation, empty VLANs
- **Persistence:** the agent does not save, so changes sent with `RTLP_APPLY=1` live in RAM until saved from the RTLPlayground web UI (a reboot reverts them)

## Proven, and not

- **Proven (real hardware, dry run `RTLP_APPLY=0`):** Two MokerLink `POE-2G040210GSM` (`2M-PCB49-V1.1`, `RTL8372` + `RTL8238B`) switches running RTLPlayground (PR #747 + PR #1116), adopted cleanly as `USLP8P` (`USW-Pro-8-PoE`, `DEVICE_SYSID=60762`) on a UniFi UCG-Fiber (Network 11.1.61). Live speeds (100M / 1G / 2.5G / 10G SFP+), L2 counts, and Class 4 PoE telemetry confirmed.
- **On a GoodTop GT-ST018M** (RTLPlayground `v0.1.0-8b544ef`), with UniFi Network 10.6.111 on a UniFi Express 7 (issue
  #234): ports, links (2.5G and 1G), L2 counts, LLDP, and unused port 1 disabled then enabled again from the controller
  with `RTLP_APPLY=1`, read back each time. Then, with ports 4 to 8 in `RTLP_PROTECT`, port 1 was moved to a new VLAN 100 (untagged) and
  back; the other ports kept their VLANs, and the switch ended as it began. Then port 1 got VLAN 100 untagged
  and VLAN 101 tagged, and went back, again with nothing left behind. That last test, and the one with the factory MAC, ran on a build of
  dragoman and of the firmware with changes that are not in a release. The byte counters from
  `/counters.json` were read too: with a reading every 10 s, the rates in UniFi matched the switch's own counters. No PoE (this model has none), no SFP+ module and no port with a link was changed.
- **Not yet proven on real hardware:** changing a port that has a link, port names and PoE with `RTLP_APPLY=1`, and putting the old settings back after a failed
  change.

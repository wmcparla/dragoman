# HPE Aruba Instant On 1930: changing one from UniFi

> **A starting point, off by default.** Tested on one real JL686A (48p Gigabit CL4 PoE 4p SFP+ 370W) running `InstantOn_1930_3.0.0.0 (12)` and `InstantOn_1930_3.4.3.0 (1)` with UniFi Network 11.1.65 on a UDM Pro. The switch has no SSH CLI and no serial console port: take a Startup Configuration backup before letting dragoman make changes.

The `snmp` backend (`docs/snmp.md`) only shows a switch. With `ARUBA1930_CONTROL=1` the controller can also change an HPE Aruba Instant On 1930 in **Local Web Management** mode: VLANs per port (untagged, tagged, or tagged-only), port on or off, port names, and with `SNMP_POE=1` also PoE on or off and Power Cycle.

## Setting it up

1. Confirm the switch is in **Local Web Management** mode (SNMP is unavailable in Cloud-Managed mode, and switching modes factory-resets the switch).
2. Save and export a backup in the Local Web UI (**Maintenance → Backup & Update Files → Backup → Startup Configuration → HTTP**) and keep it offline.
3. Under **Switching → SNMP**, create a read-only SNMPv2c community (`DefaultRead`), restricted to the agent's host IP if possible, and save the configuration.
4. Set the switch up read-only first (`DEVICE_BACKEND=snmp`, `SNMP_HOST`, `SNMP_COMMUNITY`, `SNMP_UPLINK`, `SNMP_POE=1`) and compare its ports, VLANs, clients and PoE readings in UniFi.
5. Set `ARUBA1930_CONTROL=1` (dry run: `ARUBA1930_APPLY=0`, `ARUBA1930_SAVE=0`). Match every port in UniFi to the switch (or use `CONTROLLER_URL` + `CONTROLLER_PIN`, `docs/seed.md`). Until they match, `FIRST_PUSH=hold` holds the first config.
6. Add a read-write community (`DefaultWrite`), restricted to the agent's single host IP. Set `ARUBA1930_WRITE_COMMUNITY`, `ARUBA1930_PROTECT` (for your critical ports and uplink), `ARUBA1930_MGMT_VLAN`, then `ARUBA1930_APPLY=1`.

SNMPv2c sends the community in clear text, and a read-write one can change anything on the switch. Keep it on a trusted management network.

## What it refuses

A refused config is refused whole, and the log says why:

- any switch that does not report `sysObjectID` `1.3.6.1.4.1.11.2.3.7.11.200` and `1930` in `sysDescr`
- turning off the uplink, changing its untagged VLAN, switching off its PoE, or an uplink (`SNMP_UPLINK`) without a link
- taking a tagged VLAN off the uplink unless `ARUBA1930_MGMT_VLAN` says management is `untagged` or names another VLAN that remains on the uplink
- any change to a port in `ARUBA1930_PROTECT`
- **a link aggregation anywhere on the switch currently blocks every change**, not only changes to the aggregated ports: if any LAG member differs from what UniFi asks for, the whole config is refused and nothing is sent
- changing a port with an `odd` VLAN setup (such as untagged in two VLANs)
- changing the untagged VLAN, admin state or PoE of more than `ARUBA1930_MAX_PORTS` ports at once

Power Cycle refuses during dry run, while the first config is held, on the uplink, on any port in `ARUBA1930_PROTECT`, on a LAG member, on non-PoE SFP+ ports, or on a port whose PoE is already off. Before cutting power it writes an atomic journal (`aruba1930-note.json` in `STATE_DIR`) so an agent restart mid-cycle restores power.

Every change is read back; if a write fails or does not read back as expected, the old settings are written back.

## How the switch behaves (`InstantOn_1930_3.0.0.0 (12)`)

- **VLAN bitmaps are 127 bytes wide**, with trailing bits `0x01fffe` (bytes 124–126) holding `TRK1..TRK16` (`1000..1015`); non-port bits are preserved untouched.
- **Creating a VLAN** requires `dot1qVlanStaticName`, `EgressPorts`, `ForbiddenEgressPorts`, `UntaggedPorts`, and `RowStatus=4` (`createAndGo`) in one SET PDU. A bare `RowStatus=4` fails with SNMP error `12` (`inconsistentValue`). Deleting via `RowStatus=6` works.
- **A port may never be untagged in two VLANs at once** (SNMP error `8`). Changing a port's untagged VLAN widens new egress first, clears old untagged, sets new untagged, moves `dot1qPvid` (`Gauge32`), then narrows old egress.
- **Port descriptions (`ifAlias`)** accept at most 64 bytes (128 fails with SNMP error `8`).
- **Non-LAG ports** report `dot3adAggPortAttachedAggID` equal to their own `ifIndex`, not `0`.
- **PoE watts** are read from the re-rooted RADLAN table `1.3.6.1.4.1.11.2.108.1.1.5` (mW drawn) and `.6` (mW max, `30000` for PoE+ Class 4).
- **Hardware health** is read from the re-rooted `rlEnv` / `ENTITY-SENSOR-MIB` / `HPE-SENSORENTMIB` tables (`1.3.6.1.4.1.11.2.83`, documented in `hpe-env_mib.mib` and `hpe-sensor.mib`): `rlEnvFanDataTemp` (`.5.1.1.2`, falling back to `entPhySensorValue` `.2.1.1.1.4`) reports `general_temperature`; `overheating` triggers when any active Celsius sensor reaches `rlEnvPhySensorMaxValue` (`.3.1.2`, `108 °C` for PP/PHY, `116 °C` for PoE on JL686A); `has_fan` is set when any fan row is not `notPresent(5)` (`fan_level` is omitted because JL686A reports `0` RPM). Because UniFi's inform has no field for failed fans or PSUs, non-normal fan/PSU states are logged as `WARNING:` lines.
- **CPU utilization** is read from `rlCpuUtilDuringLastMinute` (`1.3.6.1.4.1.11.2.1.8.0`) when `rlCpuUtilEnable` (`.6.0`) is `1` and the value is in `0..100` (`101` means not measured and is omitted).
- **Loop protection** maps to `rlLbdPortAdminStatus` (`1.3.6.1.4.1.11.2.127.4.1.1`, `1=enabled`, `2=disabled`) when global `rlLbdEnable` (`.1.0`) is `1`; `rlLbdPortOperStatus` (`.4.1.2`) reports `loopDetected(3)` as a deduplicated `WARNING:` log line.
- **Port speed and duplex** use `swIfTable` (`1.3.6.1.4.1.11.2.43.1.1.{3,15,16}`) on **copper ports only** (SFP+ cages, and any port reading `auto=2, speed=0` regardless of reported link speed, are left untouched so returning to auto never flips them to `auto=1`). Although `hpe-interfaces.mib` describes `swIfSpeedAdminMode` as bits per second, `3.4.3.0 (1)` uses **Mbps** (`10`, `100`, `1000`; `0` = auto) and only accepts speed writes while auto-neg is disabled (`auto=2` → `speed` → `duplex` when forcing; `speed=0` → `duplex=3` → `auto=1` when restoring auto).
- **IGMP snooping** checks `rlIgmpSnoopEnable` (`11.2.55.2.2`) via `_extra()` and reads/writes per-VLAN `rlIgmpMldSnoopVlanEnable` (`11.2.55.5.5.1.3.1.<vlan>`) via targeted SNMP `GET` requests over `snmp.Client`'s unconnected UDP socket (avoiding the 4,094-row table). Lost answers raise `ConnectionError` and respect `READ_TIME`. Querier settings stay under switch control (UniFi sends `igmp_querier_status=false` without `igmp-snooping-advanced`), and a cached `system_cfg` without `igmp_snooping` keys leaves the switch's IGMP state untouched until UniFi sends them.
- **Port isolation** (`rlProtectedPortType`, `1.3.6.1.4.1.11.2.132.1.1.1.1`) returned zero rows on the tested `3.4.3.0 (1)` switch and is not implemented.
- **Saving** copies running-config to startup-config via re-rooted RADLAN `rlCopy` (`1.3.6.1.4.1.11.2.87.2.1.*`, `runningConfig=2` → `startupConfig=3`) synchronously (~3.3 s on JL686A). `ARUBA1930_SAVE=0` is the default so a power-cycle reverts unsaved test changes; with `ARUBA1930_SAVE=1`, saves use a single-try 60 s timeout and only run after a confirmed read-back.
- **Known Local Web Management reboot quirk (`3.0.0.0` and `3.4.3.0`):** On the tested JL686A, ports carrying both tagged VLANs and untagged VLAN `1` (no explicit `pvid 1` in exported config) dropped Untagged VLAN `1` from the live Web UI/forwarding engine after reboot, even though both Startup Config and Running Config text backups still contained `switchport general allowed vlan add 1 untagged`. This reproduced with `dragoman` stopped after saving via the Web UI's own Save button on `3.4.3.0` (it is a switch firmware quirk, not caused by `dragoman` or `rlCopy`). If the uplink drops VLAN `1`, the switch falls back to `192.168.1.1` — set a laptop to `192.168.1.2/24`, open `http://192.168.1.1`, and restore Untagged VLAN `1` on those ports.
- **UDP socket reuse:** `snmp.Client` and `ArubaWriter` each reuse one UDP socket and reset it on timeout or `OSError`, preventing ephemeral-port drops under Docker Desktop macOS NAT. The reader's socket is not connected and takes answers from the switch's address only, so an ICMP error, which anybody can send, does not fail a read; the writer's is connected.

## Recovery (no console port)

Stop the dragoman container first:

- **Unsaved changes (`ARUBA1930_SAVE=0`):** power-cycle the switch to boot back into the last saved startup configuration.
- **Saved mistake, Web UI reachable:** upload your Startup Configuration backup under **Maintenance → Backup & Update Files → Update → Startup Configuration (HTTP)**, reboot, and answer **No** if prompted to save running changes.
- **Complete lockout after save:** disconnect the switch from your LAN, hold the recessed front-panel **Reset** button until port LEDs indicate factory reset, plug a laptop directly into any port with `192.168.1.2/24`, open `http://192.168.1.1`, choose **Configure Locally** (`admin` / blank password), restore your backup as Startup Configuration, reboot without saving, and reconnect to your LAN.

## Proven, and not

On one real HPE Aruba Instant On 1930 **JL686A** (48× 1G Class4 PoE+ + 4× 10G SFP+ 370 W), firmware `InstantOn_1930_3.0.0.0 (12)` and `InstantOn_1930_3.4.3.0 (1)`, with UniFi Network **11.1.65** on a UDM Pro:

- Read-only discovery, 52-port mapping (`1–48` copper PoE+, `49–52` SFP+ non-PoE), 48/48 PoE port matching, real per-port watts, `service_mac`, LLDP neighbors, `FIRST_PUSH=hold` manual matching
- Dry-run and live all-or-nothing refusal (`ARUBA1930_PROTECT` blocking port 1 + port 2 together)
- Live port 2 (1G PoE+): rename and clear, disable and re-enable, native VLAN `1 → 70 → 1`, tagged VLAN add and remove (including live automatic rollback after a dropped UDP reply under the old writer), PoE off and on
- Live port 43: PoE Power Cycle (5 s off, restored, read back)
- Live port 50 (10G SFP+): rename and clear, disable and re-enable, tagged VLAN add and remove
- Out-of-band drift detection and automatic repair on port 2 (`name testdesc, wanted None` → cleared after `REPAIR_EVERY = 600 s`)
- `ARUBA1930_SAVE=1` automatic `rlCopy` save after live UniFi pushes on port 2 (`savetest` saved in 3.28 s, cleared back to `""` and saved in 3.12 s, and `test port` saved in 3.35 s from the management LXC and persisted across reboot)
- Re-discovery, 52/52 port matching, 48/48 PoE matching, and live `rlEnv` hardware health reporting on `InstantOn_1930_3.4.3.0 (1)`
- Live on `3.4.3.0 (1)` (port 2): CPU utilization (`rlCpuUtilDuringLastMinute`), per-port loop protection (`rlLbdPortAdminStatus` via `feature_caps`), forced copper speed/duplex (`100M` full, `100M` half, return to Auto), automatic rollback on `SNMP error 10`, and `rlCopy` save (`3.19 s`)
- Live on `3.4.3.0 (1)`: global and per-VLAN IGMP snooping off/on sync and `rlCopy` save (`2.95 s`)
- Live on `3.4.3.0 (1)`: creating a brand-new VLAN (`2`) via UniFi, adding it as tagged on port `2`, removing it from port `2`, read-back, and `rlCopy` save (`3.0 s`)
- Live on `3.4.3.0 (1)` with 0.27.0-rc.1: after the update the config was held once for the new settings (IGMP snooping, loop protection, port speed) and let through at once, since UniFi matched the switch; after a plain restart nothing was held, and a rename of port `2` from UniFi was applied and saved; port `2` forced to `100M` full and back to Auto, both read back and saved

Tested on the simulated JL686A (`tests/aruba1930_sim.py`) only:

- Automatic deletion (`RowStatus=6`) of a newly created VLAN during rollback (direct `RowStatus=6` deletion was probed on VLAN `3999` on the real switch, not yet via UniFi rollback)
- Power-cycle journal recovery after an agent crash mid-cycle
- `ARUBA1930_MGMT_VLAN` set to a tagged VLAN number
- `ARUBA1930_SAVE=0` reboot revert verification
- `rlEnv` overheating threshold trigger and fan/PSU fault alert deduplication (live temperature and fan presence verified on `3.4.3.0 (1)`)
- `loopDetected(3)` warning trigger deduplication
- The undo of a speed change that stops halfway
- An SFP+ port that reports less than 10G, as with a 1G module, left alone

Not proven: other 1930 models (8G, 24G, JL686B) or firmware versions, LAG member ports, tagged-only ports via UniFi, `10G` SFP+ forced speed, and SNMPv3.

# Adding a backend

A backend is the part of the agent that knows one kind of switch: it reads the switch for the inform and turns the
controller's `system_cfg` into the switch's own configuration. The agent around it (inform, adoption, lifecycle,
capability claims, the heartbeat) is the same for every switch. This page is the checklist for a new one. For an access point see
also `docs/accesspoint.md`.

These exist; each guide says what it has run on.

| `DEVICE_BACKEND` | Switch | Module in `agent/` | Guide |
|---|---|---|---|
| `sim` | a simulated one | `dragoman.py` (`Ports`) | `docs/testing.md` |
| `cisco` | Catalyst | `cisco.py`, `cisco_*.py` | `docs/cisco.md` |
| `routeros` | MikroTik RouterOS 7 | `routeros.py` | `docs/routeros.md` |
| `swos` | MikroTik SwOS Lite | `swos.py` | `docs/swos.md` |
| `swos_full` | MikroTik full SwOS | `swos_full.py`, `swos_full_plan.py` | `docs/swos_full.md` |
| `homeplug` | HomePlug pair, read-only from `plctool -m` snapshots | `homeplug.py` | `docs/homeplug.md` |
| `tplink` | TP-Link Easy Smart | `tplink.py` | `docs/tplink.md` |
| `zyxel` | Zyxel GS1200 | `zyxel.py` | `docs/zyxel.md` |
| `netgear_web` | Netgear GS308Ev4 | `netgear_web.py` | `docs/netgear_web.md` |
| `horaco` | Horaco and the same under other brands | `horaco.py`, `horaco_more.py` | `docs/horaco.md` |
| `rtlplayground` | RTL8372 and RTL8373 on RTLPlayground | `rtlplayground.py`, `rtlplayground_client.py` | `docs/rtlplayground.md` |
| `junos` | Juniper EX and QFX | `junos.py` | `docs/junos.md` |
| `fastiron` | Brocade and Ruckus ICX | `fastiron.py`, `fastiron_health.py`, `fastiron_limits.py`, `fastiron_plan.py` | `docs/fastiron.md` |
| `edgeswitch` | Ubiquiti EdgeSwitch | `edgeswitch.py`, `edgeswitch_plan.py` | `docs/edgeswitch.md` |
| `dellos6` | Dell N-Series on DNOS 6 | `dellos6.py`, `dellos6_plan.py`, `dellos6_l3.py` | `docs/dellos6.md` |
| `linuxbridge` | Linux bridge with physical Ethernet ports, read-only over SSH | `linuxbridge.py` | `docs/linuxbridge.md` |
| `sg200` | Cisco SG200-08P and SG200-08, read-only | `sg200.py`, `sg200_web.py` | `docs/sg200.md` |
| `sg350` | Cisco 350 and 550 series | `sg350.py`, `sg350_plan.py` | `docs/sg350.md` |
| `netgear_nsdp` | Netgear ProSAFE Plus (GS108PEv2, GS116Ev2, JGS516PE; JGS516PE untested) | `netgear_nsdp.py` | `docs/netgear-nsdp.md` |
| `snmp` | others, read-only; a Netgear GS348T can be changed | `snmp.py`, `gs348t.py` | `docs/snmp.md`, `docs/gs348t.md` |
| `edgeos` | Ubiquiti EdgeRouter (a gateway, not a switch; read-only until `EDGEOS_APPLY=1` and a feature flag) | `edgeos.py`, `edgeos_*.py` | `docs/edgeos.md` |
| `engenius` | EnGenius Private Cloud (EPC) APs, read-only | `engenius.py` | `docs/engenius.md` |
| `mobilityexpress` | an access point of a Cisco Mobility Express; only its radios can be changed | `mobilityexpress.py`, `mobilityexpress_radio.py` | `docs/mobilityexpress.md` |

## The interface

A backend subclasses `Backend` in `agent/backend.py`, whose docstrings are the reference; `docs/protocol.md`,
"Backends", has the table of members. `dragoman.main()` makes one backend object and calls it from the inform
loop. Three methods are abstract:

| Member | Called | Returns |
|---|---|---|
| `tick()` | before every inform | nothing; time to refresh what changes |
| `table()` | every inform | the port table: one dict per UniFi port, fields as `Ports.table()` and `docs/protocol.md` (PoE fields are added by the agent from the PoE hooks) |
| `apply(system_cfg)` | each new config, and the saved one at start | `True` when the switch took it; `False` for refused lines, `None` for a push that broke off, `lifecycle.HELD` for a held first push. Only after `True` is the cfgversion reported |

Everything else has a default that claims nothing and does nothing, and logs that it did nothing: `features` and
`limits` (the claims; `capabilities()` computes the inform's bits from them alone), `optional` and `withhold()`
(what `DEVICE_FEATURES_OFF` may take away: list a feature in `optional` only if the backend leaves the switch alone
when its keys do not arrive), `system()`, `lldp()`, `uplink_remote_port`,
`environment()`, `adopted()`, `adopt_guard(login, url)`, `reboot(reply)`, `shell`, `table_stale`, the command hooks
`command()` dispatches to (`locate`, `power_cycle`, `port_recovery`, `clear_counters`, `block_client`),
`blocked_sta()`, and the PoE hooks (`poe_ports`, `poe_budget`, `poe_status`, `set_poe_mode`, `apply_poe`).

`forgotten()` is called when the controller forgets the device: stop keeping the switch on its config.

Raise from `__init__` for a configuration the backend cannot run with; anything `apply()` raises is caught, logged
and reported to the controller as a failed config.

## The shared base

A new backend is shorter on `polled.PolledBackend` (`agent/polled.py`), as all but the Catalyst and the simulated one are. `portcfg.parse()` turns
the `system_cfg` into plain port settings (name, on or off, native and tagged VLANs, edge, BPDU guard), and the
backend reads its switch into the same shape. The base then compares the two, holds the first push, seeds the
controller, repairs drift and handles a switch that stops answering. The backend implements three methods:

| Method | Returns |
|---|---|
| `read_state()` | the port table, `system()`, `lldp()` and `environment()`, read now |
| `read_config()` | the switch's configuration as a `portcfg.Config` |
| `push(want, live)` | `True` once the switch runs `want`, read back over a new connection; it must undo a change that cuts the agent off |

`unsettled()` says that the switch may still undo an earlier change by itself: nothing is compared or reported until then.
`refused(want, live)` gives the reasons why `push()` would not send a config, which a dry run then logs; `rehearse(want, live)` may log
what it would send, also while the first config is held.
Read port names through `portcfg.clean_name()`, or one with a sign the controller's name loses never matches.

`clishell.CliBackend` (`agent/clishell.py`) adds a login over SSH for a switch with a command line: the prompt, paging, `enable`,
and a list of the only commands that may be sent. ICX, EdgeSwitch, Dell and SG350 use it. A switch may be silent for a minute (three while it
saves), and a whole read, or all that one command of a change says, may take ten. The command that shows the LLDP neighbours is the
last of a read: their text is not the switch's, and a line of it that reads as the prompt would pass what follows off as the next
command's answer. `agent/cliwrite.py` adds the changing side for a switch
that runs a command at once and forgets it at a restart until it is saved: a second list of commands, the journal, reading back,
taking back and saving. Such a backend adds a planner: the states of its ports, and the commands from one to another.

A backend that cannot change its switch sets `read_only`: every config is then only compared and logged. `fit(want,
notes)` is for where the switch cannot do everything `portcfg.Port` can say: it returns what the switch gets instead.

## Checklist

1. A module `agent/<name>.py` with the backend class, and feature modules `agent/<name>_*.py` as `cisco_*.py` are:
   pure translators from parsed `system_cfg` to the switch's commands, tested without hardware.
2. A line in `agent/backends.py`, which imports only the backend that is used. If it finds its ports itself, also in `READING` in
   `agent/discover.py` and `SWITCHES` in `agent/configure.py`: then it needs no MAC, and the setup command knows it.
   One whose ports have to be named goes in `LISTED` there, with a way to find them in `agent/frontports.py`.
3. Its settings in `agent/settings.py`: a `Setting` per variable with `scope` the backend's name, required ones
   marked, secrets marked, the backend's name added to the `DEVICE_BACKEND` choice; then `python3 tools/env-table.py`.
   `tests/test_settings.py` fails for a variable the code reads that is not there.
4. `features`: claim a feature only once the switch does it, removal included (setting it back to default in the
   controller must undo it on the switch). A feature the hardware cannot do in hardware is left out and documented,
   never claimed to make a control appear.
5. Drift: if the switch can be changed behind the agent's back, read its configuration back and re-apply the
   controller's (`cisco_drift.py` is the pattern).
6. Identity: pin whatever the switch presents (TLS certificate, SSH host key) on first use, as `pin.py` does.
7. The hardware report: set `self._hardware` to the model and firmware when the switch gives them, never a serial number or a name.
   On the shared base, changes are counted for you.
8. Tests in `tests/test_<name>*.py`, fixtures from the real switch with addresses and serials replaced.
9. `docs/<name>.md`: what is translated to what, proven on which model and firmware, and what is not supported.
10. The image needs nothing new unless the backend needs a Python package: add it to `agent/requirements.in` and
   regenerate `agent/requirements.txt` with its hashes (the header of `requirements.in` says how).

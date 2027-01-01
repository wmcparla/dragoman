# Catalyst 3850 inline power over SSH

**Experimental, next release.** The agent's SSH path has been tested with a simulated WS-C3850-48P-S on
IOS XE 16.12.11, synthetic SNMP tables and a loopback SSH server. Two [hardware trials](#hardware-test)
exercised the cycle path, including a persistent companion with a switch-owned recovery action.
The integrated agent and unattended fault recovery still need hardware testing. The separate
[Catalyst backend](cisco.md) is unchanged.

Start with [read-only SNMP](snmp.md). Set `SNMP_POE=1` to see watts. Stop there for monitoring.
With this option the same agent can change Auto and Off, or cycle power on one permitted copper port at a time.
SNMP stays read-only. All changes use SSH and affect the running configuration only. The power writer sends
no link bounce, VLAN change, reload or save. A later save by an operator will persist the current mode, including Off.
The separate [port profile option](iosxe-ports.md) can manage disjoint ports. `IOSXE_PROTECT` excludes
critical ports from both options. Never add them to a write list.

## Before trying a change

Use a lab switch, a disposable controller and a spare non-Cisco IEEE load. Keep an independent console.
Never select an uplink, management path, critical camera, access point or port powering the agent.
Cisco [warns against disabling power on a Cisco powered device](https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst3850/software/release/16-12/command_reference/b_1612_3850_cr/interface_and_hardware_commands.html).
Only one operator and one agent may change the port. The two steps of a cycle cannot be made atomic.
Losing management or the agent between them can leave a device off.

* Confirm the actual member, front-panel number, ifIndex and PSE row for each permitted port. Map every displayed
  port in order with `SNMP_PORTS`, one positive ifIndex each, without spaces or ranges. A permitted UniFi port N must
  map to `GigabitEthernet<member>/0/N`. The member is the physical Cisco stack number even for a standalone switch.
  The designated uplink is a UniFi port number. The power writer always excludes SFP cages.
* The read view must include IF-MIB names, descriptions, type and administrative state, ENTITY-MIB aliases,
  POWER-ETHERNET-MIB port administration and detection, and Cisco's [extended PSE table](https://raw.githubusercontent.com/cisco/cisco-mibs/main/v2/CISCO-POWER-ETHERNET-EXT-MIB.my)
  for the entity and mode. The write decision requires a single matching chain. A watt reading alone is insufficient.
* Only built-in access ports on 24P, 24F, 48P and 48F models running 16.12 are candidates. The CLI must show a
  simple access configuration, no aggregation or custom power profile, a 30 W maximum and either an empty
  port or an IEEE PD of class 0–4. Unknown output and inconsistent readings stop the operation.
* Protect the management network. SNMPv2c sends the community in clear text. Use a separate restricted SSH identity
  with switch-side command and interface authorisation. The [EEM option](#switch-owned-cycle) needs a level 1
  account. The direct CLI transport requires the account to land at a privileged prompt.
  It needs session paging control, version and interface checks, inline power and per-interface running-config
  reads, config mode, the selected interface, `power inline auto`, `power inline never` and `end`.
  There is no enable dialog. Keep writes off if you cannot enforce that scope independently.

## Preview

Add the following to an existing lab SNMP configuration. These example indexes are made up.
Use the actual port map and a PoE-capable UniFi model. Keep the original device identity.

```ini
DEVICE_BACKEND=snmp
SNMP_POE=1
SNMP_PORTS=10101,10102,10103,10104,10105
SNMP_UPLINK=5
FIRST_PUSH=hold
IOSXE_POE_CONTROL=1
IOSXE_POE_APPLY=0
IOSXE_POE_MEMBER=1
IOSXE_POE_PORTS=3
```

The preview shows proposed mode changes without opening SSH. No cycle is performed. Check the reported port
numbers and switch state independently. Do not combine this option with a classic Catalyst or GS348T writer,
a write community or automatic repinning.

## Separate permissions

For a controlled lab test, use a protected env file for `IOSXE_POE_USER` and `IOSXE_POE_PASSWORD`.
Never put the SSH password in `SWITCH_PASSWORD` because the SNMP backend treats it as a community.
Set `IOSXE_POE_HOST_KEY` to the OpenSSH SHA256 fingerprint verified independently at the console.
The agent checks it before authentication, including the first connection. SSH uses TCP 22 on `SNMP_HOST`.
Choose `IOSXE_POE_ACTIONS` explicitly and set `IOSXE_POE_APPLY=1` only when ready.

Choose a UniFi model that covers every port in `IOSXE_POE_PORTS`. The agent filters port settings
to the model's capacity, while cycle commands arrive separately. A smaller model could hide a shutdown
that should block a cycle. Writes therefore require a known port count, even for pinned cycle-only
control. A recognised `DEVICE_SYSID` takes precedence over `DEVICE_MODEL`. Preview remains available.

| Value | Permitted actions |
|---|---|
| `mode` | Auto and Off only |
| `cycle` | Momentarily remove and restore power on a port delivering power |
| `both` | Both actions |

By default, after a restart or adoption a fresh controller configuration must match the switch. The agent
skips the saved configuration. Align the allowed ports in the controller before requesting a change. The first
matching push records the baseline without changing power. A missing or duplicate mode, a changed mapping,
an unexpected mode on the switch or multiple mode changes block the request. Realign after a refusal. There is
no drift repair. Pinning [one device](#cycle-only-with-one-pinned-device) or
[several devices](#cycle-only-with-several-pinned-devices) allows a controller to omit the mode.

* **Mode.** A change on one allowed port from `switch.port.N.poe=auto` to `shutdown` sends `power inline never`.
  Changing it back sends `power inline auto`. Each operation checks the CLI and then the SNMP mode.
  Auto permits negotiation. It cannot guarantee delivery.
* **Cycle.** The agent requires an individual `power-cycle` command with one port, a unique `_id` and a millisecond
  `time` within 60 seconds of the agent clock. Keep clocks aligned. Short forms without that metadata and stack
  selectors are ignored. The agent records the last 32 IDs and enforces a 60-second cooldown across the switch.
  The normal pause after confirmed Off is five seconds, plus management latency. Recovery requires a
  positive watt reading, even when the port already reports delivery. Check device startup separately.

## Cycle only with one pinned device

Some controllers omit `switch.port.N.poe` even when the port has a Power Cycle button. To allow only that
action for one known device, keep the verified SSH credentials, host key and port map above. Replace the
preview settings with the following overrides **only after** independently checking the mapping and access
restrictions. The numbers and locally administered address are examples.

```ini
FIRST_PUSH=hold
IOSXE_POE_CONTROL=1
IOSXE_POE_APPLY=1
IOSXE_POE_ACTIONS=cycle
IOSXE_POE_PORTS=3
IOSXE_POE_CYCLE_TARGET=409/1.7/02:00:00:00:00:0a
```

`IOSXE_POE_CYCLE_TARGET` is optional. Its fields are the physical entity index, the measured PSE group and
port separated by a dot, and the device's unicast MAC. The PSE numbers can differ from the stack member
and front-panel port. Confirm the entity's IF-MIB alias and the PSE row's entity before enabling this option.
The read view also needs operational link state, Cisco's actual power draw, `dot1dBasePortIfIndex`,
`dot1dTpFdbPort` and `dot1dTpFdbStatus` on the default bridge.

With that pin, the agent can accept a fresh command without waiting for another configuration push. A saved or
incoming configuration can block the request. It can never initiate a power change. An explicit Shutdown,
an unrecognised target profile, a change to the observed profile or a new adoption disarms this option.
The pinned port accepts only `name`, `flowctrl`, `opmode`, `status`, `poe` and `pvid` fields.
Some controller templates also send STP or port security fields. Such templates keep the pin disarmed.
Review the controller and switch settings before restarting the agent. Leave both pin settings unset for
preview or any mode changes.

Both `time` and `server_time_in_utc` must be newer than the start of monitoring, no older than 60 seconds
and at most five seconds ahead of the agent. A fresh SNMP read must identify the exact powered copper port,
with both its link and the designated uplink up, Auto enabled, delivery reported and measured draw above
zero and at most 30 W. Exactly one learned address must be present on that bridge port and match the pin.
An absent, ambiguous or late reading prevents the cut. The MAC check guards against a moved cable.
Keep the management network and switch-side authorisation restricted.

## Cycle only with several pinned devices

Keep the cycle-only settings and checks above. For two lab devices on ports 3 and 4, remove
`IOSXE_POE_CYCLE_TARGET` and replace the port list and target with the two lines below.
This option has been tested with synthetic tables and simulated SSH only.

```ini
IOSXE_POE_PORTS=3,4
IOSXE_POE_CYCLE_TARGETS=3=409/1.7/02:00:00:00:00:0a,4=412/1.2/02:00:00:00:00:0b
```

Each comma-separated entry starts with the UniFi port number and an equals sign. Give every allowed
port exactly one pin. Order is immaterial. Duplicate ports, entities, PSE rows or MACs, extra or missing
ports, spaces, ranges and setting both target options prevent startup.

One command selects one port. Before a cut, the agent checks that port's physical mapping, measured
power and sole learned client against its own pin. A rejected saved or incoming profile on any pinned
port disarms all pins until review and restart. The switch shares one journal, command history and
60-second cooldown. A pending cycle blocks every other request. Recovery uses the recorded port's
original mapping and client even if the list is reordered. Keep those pins unchanged during recovery.

## Switch-owned cycle

For installations with a separately provisioned Cisco Embedded Event Manager (EEM) policy, add
`IOSXE_POE_EEM=1` to the pinned, cycle-only configuration above. It defaults to off. The agent does
not install the applet or change AAA. Use a dedicated user EXEC account. After host-key verification,
the client requires a `>` prompt and `show privilege` reporting level 1. It requests exactly one fixed
command, `dgmcyclepN`, with the physical panel number in place of N. The only successful response is
the echoed command, a line containing `DG` followed by the panel number and `AUTO` (for example, `DG3AUTO` for port 3),
and the same prompt. No enable secret or generic configuration command is sent.

The switch owner must configure and verify one exact trigger per permitted port. For example, port 4
requires `dgmcyclep4` and `DG4AUTO`. An acknowledgement for another allowed port leaves the cycle
pending for manual review. Match the authenticated user and source, enforce a cooldown and
independently confirm the permitted interface, connected device,
access mode and simple Auto power profile before any change. Never interpolate operator input into
configuration commands. The switch must own both transitions, including the delay and Auto readback.
Test these checks first with a policy that has no power actions. Check independent recovery access.

The EEM transport needs IF-MIB `ifLastChange` and `sysUpTime.0`. It journals the request before sending
it and records the exact switch acknowledgement separately. Within 120 seconds of recording the request,
the agent must verify a new link transition, continuous switch uptime and restored delivery to the same
endpoint. The switch and local elapsed times may differ by up to five seconds. A missing acknowledgement,
counter wrap, switch restart or expired window leaves the request pending for manual inspection. A live
device alone cannot establish that a cycle ran. The EEM transport never retries the command or sends a
separate restore request. Do not switch transports to resolve pending work.

The confirmation window and cooldown are independent. The window starts when the intent is recorded.
The 60-second cooldown starts when recovery is verified. During a long controller wait the agent checks
EEM recovery locally at each 30-second heartbeat. These checks use SNMP reads only and send no extra
informs. A missing receipt or an expired window appears in the local health check. Inspect the journal
and the port before intervening. A stalled or unreachable switch can still prevent timely confirmation.

## Interruption and rollback

Keep the state directory private, writable and persistent. Before a cycle cuts power, the agent records the
target in `iosxe-poe-cycle.json`. The direct CLI transport has 120 seconds from that record to restore
Auto and verify delivery, including time spent restarting. Recovery requires cycle permission on the same
host, key and physical port. A pinned cycle also requires the original endpoint pin and mapping.

The direct transport records a single permission to restore Auto in the `down` phase. If the port is
still Off, the agent saves `checking` before sending Auto. A crash at that point or a lost reply leaves
only SNMP checks, so the device may need manual recovery. The agent also enters `checking` if the port is
already on Auto. A pinned device must draw positive power, both links must be up and the switch must
relearn the original MAC as the port's only client. A slow meter or a device still booting never triggers
another cut. An expired cycle or an older `down` record without a single-use permission requires manual
review. A pending cycle blocks further changes. A missing or unreadable state directory can defeat recovery.

If a cycle stalls, stop competing changes. Verify the original port and power profile from the console.
If intervention is necessary, stop the writer, inspect the running configuration and restore the recorded
mode manually on that port. Confirm power, the connected device and the running configuration before saving
anything. Keep the journal for diagnosis. For read-only operation, unset `IOSXE_POE_CYCLE_TARGET` and
`IOSXE_POE_CYCLE_TARGETS`, disable `IOSXE_POE_EEM`, `IOSXE_POE_APPLY` and `IOSXE_POE_CONTROL`, remove
the SSH credentials and restart only the agent.
Disabling the feature does not undo an existing Off or recover an unfinished cycle.

## Hardware test

UniFi Network 11.1.65 on UniFi OS sent one `power-cycle` command for a spare IEEE class 0 camera on a
WS-C3850-48P running IOS XE 16.12.11. The installed agent remained read-only. A one-shot harness reused
the command checks, CLI parsers, journal and readbacks. An operator confirmed the baseline and elevated
the SSH session interactively. An independent timer restored Auto.

The meter went from 2.17 W to zero. Auto was confirmed 5.34 seconds after the Off command, including
management latency. The switch reported delivery while the meter still read zero on two polls. The first
positive sample came about 19 seconds after Auto. Within 30 seconds the original device accepted a TCP
connection to its RTSP port. No other active interface's last-change counter advanced.

The harness finished in `checking`. Independent observations confirmed recovery.

### Switch-owned cycle on the same hardware

The controller omitted the explicit port PoE mode. A separately deployed local companion consumed the
adopted read-only agent's fresh command. It used the pinned endpoint checks, the level 1 SSH trigger and
the delivery checks from this change, with its own journal and site-specific EEM policy. The switch
validated the caller, source, interface, access profile, single learned endpoint and current power mode.
This deployment used its own 120-second cooldown.
An inert policy passed first. The active policy handled both Off and Auto locally.

One operator click produced one submission. Independent CLI samples showed Off and then Auto 5.14 seconds
apart. The switch acknowledged Auto. The companion verified positive draw, a new link and the same
learned endpoint about 24 seconds later. The endpoint accepted a connection on its RTSP port. The other
powered device kept receiving power and none of the six other active links changed. The controller
subsequently displayed 2.28 W on the target. These are observations from one cycle, not timing guarantees.

This trial did not exercise the integrated agent's complete inform loop, restart during a cycle, general
mode changes or other switch models. A local operator supervised the test. The companion, operational
credentials and switch policy are site-specific and excluded from this change.

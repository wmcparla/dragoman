# Catalyst 3850 inline power over SSH

**Experimental, next release.** Tested with a simulated WS-C3850-48P-S on IOS XE 16.12.11, synthetic SNMP tables
and a loopback SSH server. No physical power change or live controller has been tested. The separate
[Catalyst backend](cisco.md) is unchanged.

Start with [read-only SNMP](snmp.md). Set `SNMP_POE=1` to see watts. Stop there for monitoring.
With this option the same agent can change Auto and Off, or cycle power on one permitted copper port.
SNMP stays read-only. All changes use SSH and affect the running configuration only. No link bounce, VLAN change,
reload or save is sent. A later save by an operator will persist the current mode, including Off.

## Before trying a change

Use a lab switch, a disposable controller and a spare non-Cisco IEEE load. Keep an independent console.
Never select an uplink, management path, critical camera, access point or port powering the agent.
Cisco [warns against disabling power on a Cisco powered device](https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst3850/software/release/16-12/command_reference/b_1612_3850_cr/interface_and_hardware_commands.html).
Only one operator and one agent may change the port. The two steps of a cycle cannot be made atomic.
Losing management or the agent between them can leave a device off.

* Confirm the actual member, front-panel number, ifIndex and PSE row for each permitted port. Map every displayed
  port in order with `SNMP_PORTS`, one positive ifIndex each, without spaces or ranges. A permitted UniFi port N must
  map to `GigabitEthernet<member>/0/N`. The member is the physical Cisco stack number even for a standalone switch.
  The designated uplink is a UniFi port number. Extra SFP ports may be shown but cannot be controlled.
* The read view must include IF-MIB names, descriptions, type and administrative state, ENTITY-MIB aliases,
  POWER-ETHERNET-MIB port administration and detection, and Cisco's [extended PSE table](https://raw.githubusercontent.com/cisco/cisco-mibs/main/v2/CISCO-POWER-ETHERNET-EXT-MIB.my)
  for the entity and mode. The write decision requires a single matching chain. A watt reading alone is insufficient.
* Only built-in access ports on 24P, 24F, 48P and 48F models running 16.12 are candidates. The CLI must show a
  simple access configuration, no aggregation or custom power profile, a 30 W maximum and either an empty
  port or an IEEE PD of class 0–4. Unknown output and inconsistent readings stop the operation.
* Protect the management network. SNMPv2c sends the community in clear text. Use a separate restricted SSH identity
  with switch-side command and interface authorisation. The account must land directly at a privileged prompt.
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

| Value | Permitted actions |
|---|---|
| `mode` | Auto and Off only |
| `cycle` | Momentarily remove and restore power on a port delivering power |
| `both` | Both actions |

After a restart or adoption a fresh controller configuration must match the switch. The agent skips the saved
configuration. Align the allowed ports in the controller before requesting a change. The first matching push
records the baseline without changing power. A missing or duplicate mode, a changed mapping, an unexpected
mode on the switch or multiple mode changes block the request. Realign after a refusal. There is no drift repair.

* **Mode.** A change on one allowed port from `switch.port.N.poe=auto` to `shutdown` sends `power inline never`.
  Changing it back sends `power inline auto`. Each operation checks the CLI and then the SNMP mode.
  Auto permits negotiation. It cannot guarantee delivery.
* **Cycle.** The agent requires an individual `power-cycle` command with one port, a unique `_id` and a millisecond
  `time` within 60 seconds of the agent clock. Keep clocks aligned. Short forms without that metadata and stack
  selectors are ignored. The agent records the last 32 IDs and enforces a 60-second cooldown across the switch.
  The normal pause after confirmed Off is five seconds, plus management latency. Check for renewed delivery
  and device startup separately. A controller accepting a button click does not verify either.

## Interruption and rollback

Keep the state directory private, writable and persistent. Before a cycle cuts power, the agent records the
pinned target in `iosxe-poe-cycle.json`. During recovery it can restore Auto only with cycle permission on
the same host, key and physical port. After Auto is observed it checks delivery without repeating the write.
A pending cycle blocks further changes. A missing or unreadable state directory can defeat recovery.

If a cycle stalls, stop competing changes. Verify the original port and power profile from the console.
If intervention is necessary, stop the writer, inspect the running configuration and restore the recorded
mode manually on that port. Confirm power, the connected device and the running configuration before saving
anything. Keep the journal for diagnosis. For read-only operation, disable both IOS XE switches
(`IOSXE_POE_APPLY=0` and `IOSXE_POE_CONTROL=0`), remove the SSH credentials and restart only the agent.
Disabling the feature does not undo an existing Off or recover an unfinished cycle.

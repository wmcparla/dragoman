# Guarded port profiles for the Catalyst 3850

**Experimental, next release.** The SNMP agent can accept an explicit enable or disable and translate
the VLAN membership that UniFi sends for a port. The operator chooses which profiles are safe on each
physical interface. All write options default to off. The separate [Cisco backend](cisco.md) is unchanged.

Tests use simulated 24/48-port members, an IOS XE 16.12.11 WS-C3850-48P-S SSH peer on loopback and synthetic
controller replies. The tests exercise the inform path, switch prompts and intermediate configurations.
This option has yet to run on physical hardware or a live Network controller. The supervised
[power trials](iosxe-poe.md#hardware-test) covered one camera through separate tools.

## Start with a preview

Use a lab switch, a throwaway controller, an independent console and an unused port. Save the original
interface config and a separate backup outside the agent. Verify the uplink, management paths, links
to the controller and the agent, inter-switch links, APs and powered devices. Exclude them all. Only
one operator should own the interface during a change. Shutting a link can interrupt a powered device.

Add these example settings to an existing [SNMP](snmp.md) lab setup. The ifIndexes are illustrative.
The agent must see the real IF-MIB and show the same port numbers as the panel. Supply the community
in a protected env file. SNMPv2c travels in the clear. Restrict it to the agent's management network.

```ini
DEVICE_BACKEND=snmp
SNMP_PORTS=101,102,103,104,105,106
SNMP_UPLINK=6
FIRST_PUSH=hold
IOSXE_PROTECT=1,4-6
IOSXE_PORT_CONTROL=1
IOSXE_PORT_APPLY=0
IOSXE_PORT_MEMBER=3
IOSXE_PORT_PROFILES=desk:10,lab:10+20+30,guest:40
IOSXE_PORT_RULES=2:desk+lab,3:guest
IOSXE_PORT_ADMIN=3
```

The first index maps to `Gi3/0/1`, then `Gi3/0/2` and so on. A prefix of a copper bank is fine if it
includes the actual uplink. To include optics use the complete [four-cage map](snmp.md#catalyst-3850-with-four-sfp-cages).
Do not include management interfaces. Unexpected identities, missing rows, a dead uplink, active conflicting
aliases or an aggregate member prevent a change. Confirm the switch-side authorization independently.

* Each local label selects one native VLAN followed by zero to sixteen tagged VLANs. Use distinct sets
  and distinct IDs from 1 through 4094, excluding 1002–1005. The tagged order has no significance.
  A profile with no tags is access. A trunk allows exactly its native VLAN and the listed tags.
* Port 2 can move between access VLAN 10 and a trunk with native 10 and tags 20 and 30. Port 3 stays on
  access VLAN 40 and may be disabled or re-enabled. Only ports in `IOSXE_PORT_ADMIN` may change admin state.
  An empty admin list is the default. The uplink and protected ports cannot have rules.
* UniFi resolves a profile into `system_cfg`. The agent matches the effective VLAN set to a local label.
  It never creates controller objects or treats a name as authorization. Every managed port needs
  `switch.port.N.opmode=switch`, exactly one untagged VLAN and consistent PVID if present. Give each active
  VLAN an unambiguous mode of `untagged`, `tagged` or `exclude`. Global modes can describe the baseline.
* To change membership, send an explicit `switch.vlan.I.port.N.mode` for every VLAN whose membership changes.
  For the reverse change to access, explicitly exclude the old tags. An admin change needs a separate
  `switch.port.N.status=disabled` or `enabled`. Missing fields never request undo. A controller that only
  omits default values cannot make those transitions. Check its actual payload in the lab.
* A push may change one port and one operation. Other switch settings must remain stable. Unsupported
  operations include VLAN creation/deletion, naming, DTP auto, arbitrary trunks, voice VLANs, LAG,
  mirroring, routing and editing the contents of a UniFi profile by API.

Preview logs the proposed profiles and checks the controller representation locally. It never opens
a port-control SSH session. Verify the baseline on the switch before enabling writes.

## Enable only the required commands

Use `IOSXE_PORT_USER`, `IOSXE_PORT_PASSWORD` and `IOSXE_PORT_HOST_KEY` from a protected env file.
Independently verify the OpenSSH SHA256 fingerprint first. The host is `SNMP_HOST` on TCP 22.
The dedicated SSH user must reach a privileged prompt without an enable dialog. Restrict commands
and target interfaces on the switch. If this is not possible leave `IOSXE_PORT_APPLY=0`.

The agent uses `terminal length 0`, `show version`, `show interfaces` for the target and its switchport
details, per-interface running config, `show vlan brief` and, for trunks, `show vlan dot1q tag native`.
It needs `configure terminal`, the exact interface, `do show` readbacks and `end`. The write vocabulary
is limited to the approved subset of `shutdown`, `switchport mode access`, `switchport mode trunk`,
`switchport access vlan`, `switchport trunk native vlan`, `switchport trunk allowed vlan` and applicable
`no` forms. See Cisco's [3850 command reference](https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst3850/software/release/16-12/command_reference/b_1612_3850_cr/interface_and_hardware_commands.html)
and [trunk guide](https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst3850/software/release/16-12/configuration_guide/vlan/b_1612_vlan_3850_cg/configuring_vlan_trunks.html).

Set `IOSXE_PORT_APPLY=1` only after preview. The agent must know the UniFi model's port count and
every port in `IOSXE_PORT_RULES` must fit within it. A recognised `DEVICE_SYSID` takes precedence over
`DEVICE_MODEL`. Ports beyond that limit can still be shown over SNMP.

A fresh controller push must match all the permitted ports
on the switch. A saved configuration cannot arm changes. Keep the rule list small. Each push checks each
managed interface via a separate SSH session, then repeats the changed interface checks in its write
session. A final new SSH connection and fresh SNMP admin-state check verify the result. Only supported
24P/F and 48P/F members on IOS XE 16.12 with explicit access or finite static trunk settings qualify.
All requested VLANs must be active. Global native tagging, unknown port policies, dormant conflicting
VLAN settings and unrecognised responses stop the change.

For [power control](iosxe-poe.md) on the same agent, use separate ports, separate SSH credentials,
the same member and host fingerprint and matching apply flags. Both writers share the uplink exclusion,
`IOSXE_PROTECT` and the SNMP view. The power writer alone handles inline power. The combined agent
waits for a matching port baseline even for pinned cycles. Pinned devices need the limited fields described
in the power guide. Additional per-device fields can disarm those pins. Review the actual controller
payload first. A pending cycle blocks all profile writes.

## Failure and undo

The SSH path changes running configuration only. No automatic saves, reloads or drift repair. Trunk
transitions prepare filters before activating a trunk. Changing the native VLAN may briefly remove
forwarding for affected VLANs. A rejected step with a known intermediate config gets one checked
return to the original config if it is still safe. A rollback cannot guarantee connectivity.

After a missing acknowledgement, unexpected prompt, concurrent edit or uncertain readback, inspect the
switch through independent access. The agent does not blindly retry or undo someone else's edit.
Restore the recorded interface config if necessary, check link and VLAN reachability, then align the
controller and switch for a fresh baseline. To revert a successful change, explicitly select the
previous allowed profile or admin state in a separate push. Turning the writer off alone keeps the
current running config. Save separately only after verifying connectivity.

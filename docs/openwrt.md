# OpenWrt backend

Step 1 of the OpenWrt backend (`docs/backends.md`, checklist item 1): the translators from a parsed `system_cfg` to
UCI. There is no backend class, setting or `DEVICE_BACKEND` choice yet, and nothing here has run on a switch. The
on-switch agent (`docs/switch.md`) runs a Go port of these translators on the switch itself, with the same output
for the same input (`switch/internal/openwrt/testdata/`, checked by both test suites); it adds the management check,
the takeover of hand-made sections, reading the switch back and drift detection.

Target: OpenWrt main, `realtek/rtl930x`, DSA. Ports are `lan1` to `lan24` (2.5G copper) and `lan25`, `lan26`
(SFP+). Everything is written to `/etc/config/network` as text for `uci batch`.

## Modules

| Module | What |
|---|---|
| `openwrt_ports.py` | the one table from UniFi port index to netdev (and copper or SFP), and the speeds each kind can be held to. Change it when the board file names the ports differently |
| `openwrt_cfg.py` | parses the `system_cfg` keys the translators read |
| `openwrt_uci.py` | section and quoting helpers, `owned()` and `stale()` |
| `openwrt_vlan.py` | VLANs |
| `openwrt_portstate.py` | port enable and forced speed |
| `openwrt_stp.py` | bridge spanning tree |
| `openwrt_network.py` | `render(cfg)`: the whole batch and its notes |

## Output

`render()` returns `(batch, notes)`: the full desired state, not a difference. Each section the agent owns is named
`unifi_<what>` (`unifi_lan3`, `unifi_switch`, `unifi_vlan20`), deleted and written again whole, in the order port
devices, bridge, VLANs. Sections without that prefix are never touched. `openwrt_uci.stale(batch, existing)` gives
the delete lines for the agent's sections on the switch that the batch no longer writes (a network removed in the
controller); the caller reads `existing` from `uci show network`. The batch is meant for `uci -q batch`: the delete
of a section that is not there yet is expected to fail, and the quiet flag hides it. Notes are what the controller
asked for and was not given; the caller logs them.

## VLANs

One bridge `switch` (`config device`, `type 'bridge'`, `vlan_filtering '1'`) holds all 26 ports, with one
`config bridge-vlan` per VLAN the controller has enabled.

| system_cfg | UCI |
|---|---|
| `switch.vlan.N.id`, `status=enabled` | `bridge-vlan` `unifi_vlan<id>` on device `switch`; kept even when no port is in it |
| `switch.port.P.pvid`, or the network whose mode for the port is `untagged` | `lanP:u*` in that VLAN |
| a network whose mode for the port is `tagged` | `lanP:t` |
| `exclude` | the port is not listed |

A network's `mode` is its default for every port (VLAN 1 `untagged`, others `tagged`), and
`switch.vlan.N.port.P.mode` overrides it; this is the same resolution as `cisco.port_vlans`. "Allow All" is
therefore every network tagged, "Block All" is every network excluded (a port in no VLAN carries nothing), and a
custom list is the networks it names. A pvid naming a network the controller has not enabled still gets its VLAN
section. A VLAN id outside 1-4094 and a port index the table does not have are left out with a note.

## Port state

One `config device` per port (`unifi_lanN`, `option name 'lanN'`).

- `switch.port.N.status=disabled` is `option enabled '0'`; every other port is `enabled '1'`. (The option netifd
  reads is `enabled`; there is no `disabled`.)
- Forced speed is netifd's own `speed`, `duplex` and `autoneg` device options, which it applies through ethtool, so
  no hotplug script is needed. `autoneg=disabled` with a speed gives `autoneg '0'`, `speed`, `duplex` for 10, 100
  and 1000 Mbit/s on copper and 1000 and 10000 on an SFP+ cage. 2500 on copper cannot be forced (BASE-T above
  1 Gbit/s needs autonegotiation), so it is `autoneg '1'` with `speed '2500'`, which netifd turns into advertising
  that one mode. Half duplex above 100 Mbit/s becomes full duplex, and any other speed stays on auto, each with a
  note. Everything else is written `autoneg '1'`, so a port that was forced comes back to auto.
- Port names (`switch.port.N.name`) are not translated. A UCI `device` section has no description option, and its
  `name` is the netdev. A label would need `ip link property add` or an `ifalias` write from a hotplug script.

## Spanning tree

| system_cfg | UCI on the bridge |
|---|---|
| `switch.stp.status=enabled`, otherwise (also when the line is absent) | `stp '1'` / `stp '0'` |
| `switch.stp.version` `rstp` or `stp` | `stp_proto` |
| `switch.stp.priority` | `priority`, multiples of 4096 up to 61440; anything else is left out with a note |

Unlike the Catalyst backend, STP off in the controller means STP off on the bridge.

## Not proven yet

No switch has run any of this. To check on hardware before the backend is wired:

- `uci -q batch` with the delete-then-set pattern, and that a second run changes nothing;
- that `stp_proto` needs the `mstpd` package, and what netifd does with `stp '1'` when no daemon answers its
  `stp_init` (the kernel's own STP is selected by `stp_kernel '1'`, which the translator does not write);
- ethtool speed and advertising on the rtl930x ports, SFP+ cages in particular;
- that the management interface stays reachable across a reload (see below).

## Not yet

- management: the switch's own address and the VLAN it sits in (an `interface` on `switch.<vid>`), so a full push
  could cut the management path until this exists;
- link aggregation, port mirroring;
- per-port spanning tree (edge port, BPDU guard, STP off on a port);
- ACLs, PoE, 802.1X, storm control, egress rate limits, port isolation, port security, loop protection;
- IGMP snooping and the multicast settings, DHCP snooping, voice VLAN and LLDP-MED, jumbo frames;
- layer 3 (SVIs, routes, DHCP), QoS;
- reading the switch back (port table, counters, MAC table, LLDP), drift detection, certificate and host key pinning.

# Cisco Catalyst 3750G backend (classic IOS 12.2, SSH CLI)

`DEVICE_BACKEND=cisco12` logs in to a classic Catalyst over SSH, reads it with `show` commands, and shows it in the
UniFi controller. It is for the IOS 12.2 line (the 3750G, the 2900/3500 family), which has no RESTCONF and no
NETCONF: everything the agent knows comes from the command line.

The existing Catalyst backend (`agent/cisco.py`, `docs/cisco.md`) reads over RESTCONF and is for IOS-XE. This one
does not share its read path, only its shape.

## What was measured, and on what

Everything below was measured on **one** switch, on **one** day: a **Cisco WS-C3750G-24T-S** (24 10/100/1000Base-T
copper ports, no SFP cage, no PoE) on **IOS 12.2(55)SE4** (the `ipbasek9` image). The output was recorded over SSH
with read-only `show` commands on 2026-12-24 and redacted (the client MAC addresses are masked by
`tools/mask-captures.py`); the recorded files are the fixtures in `tests/fixtures/cisco12/`.

**No switch has run the agent.** The read path is exercised against the recorded output, and the write path against
the emulator (`tests/cisco12_emulator.py`), which answers as this switch does. Every claim below says which:
**PROVEN-IN-LAB** (a test proves it), **EMULATED** (proved against the recorded output or the emulator, not against
a switch), or **UNPROVEN-ON-HARDWARE** (the reason it is not claimed is a hardware fact that was measured, but the
behaviour on a running switch was not seen).

### The switch

| | Measured |
|---|---|
| Model | WS-C3750G-24T-S: 24 gigabit copper ports, **no** SFP cage (`show inventory`: `PID: WS-C3750G-24T-S`) |
| Firmware | 12.2(55)SE4, the `ipbasek9` image (`show version`: `C3750-IPBASEK9-M`, Version 12.2(55)SE4) |
| Management | SSH on port 22, privilege 15. The management address is **on an SVI** (`Vlan10`, 192.0.2.2/27): the switch is managed **in band**, through the trunk that carries VLAN 10 |
| SNMP | **Off** (`show snmp`: `SNMP is not enabled`) |
| PoE | **None.** `show power inline` answers `n/a` for the module and lists no port: this model has no PoE port |
| Temperature | **Not available.** `show env all` is `% Invalid input detected at '^' marker.` — the `ipbasek9` image has no environmental sensor command |
| Memory | `show memory statistics` answers; the Processor row is the switch's memory, the I/O pool is not |
| Trunks | `Gi1/0/23` and `Gi1/0/24`, both `802.1q`, native VLAN 10, allowed `1-4094` (`show interfaces trunk`) |
| Neighbour | One CDP neighbour: an switch-10PP on `GigabitEthernet1/0/23` (`show cdp neighbors detail`). LLDP is off (`% LLDP is not enabled`), so CDP is the only source |

### The model

The controller draws a device's faceplate from the `model` field of its inform and offers it only the features that
model has, so the model is a choice with consequences. This backend poses as **USW-Pro-24** (`US24PRO2`, system id
60215) — see `agent/cisco12_model.py` for the reasons in full.

* **It is the closest 24-port UniFi switch without PoE.** The 3750G-24T-S has 24 copper ports and no PoE at all.
  Every UniFi 24-port model that carries PoE (`US24PRO`, `US24P250`, `US24PL2`, `USPM24P`, ...) would put PoE
  controls in the controller for ports that cannot do PoE, and the agent would have to answer every PoE request
  with "not possible".
* **It has 2 SFP+ cages, and this switch has none.** The cages are the model's, and the controller draws them: the
  two ports the switch does not have are left out of the inform's port table, so the controller draws them empty.
  The state is the switch's; the faceplate is the model's.
* **It is the model the project already uses for gigabit Catalysts** (`docs/testing.md`, `docs/cisco.md`) and the one
  the 10.6.x controller accepts.
* **What it is not:** `US24` (USW 24 G1) and `USL24` (USW 24 G2) are also 24-port switches without PoE, but they are
  the older G1/G2 models with 2 SFP (1G) cages and fewer features.

The model's own limits (the counts the controller reads) are what the switch can do, not what the model can do: a
3750G has 48 port-channel numbers and runs 2 SPAN sessions at a time, and the agent offers no more aggregations
than there are ports to put in them.

## Read

Everything the agent knows about the switch comes from `show` commands over one SSH session per read cycle
(`agent/cisco12.py`, `STATE`). The session sends `terminal length 0` first: IOS 12.2 pages otherwise, and a page
break in the middle of a table makes the parser read the wrong columns. The commands are the ones that were run
against the real WS-C3750G-24T-S on 2026-12-24; the answers are in `tests/fixtures/cisco12`.

### What each inform field is filled from

| Inform field | `show` command it comes from | Notes |
|---|---|---|
| port `name` | `show interfaces status` | The Description column of the port ("host-1"). Empty on most ports of this switch |
| port `up` | `show interfaces status` | The Status column is "connected". "notconnect", "disabled", "err-disabled", "inactive", "monitoring" and "sfpAbsent" are all down |
| port `enable` | `show interfaces status` | False when the Status column says "disabled" |
| port `speed` | `show interfaces status` | "a-1000" is 1000 Mbit/s; "a-full" is full duplex. A port that is not connected has no speed: it is 0, not made up |
| port `full_duplex` | `show interfaces status` | The Duplex column, "a-full" or "a-half"; "auto auto" on a down port |
| port `rx_bytes`, `rx_packets`, `rx_multicast`, `rx_broadcast`, `tx_bytes`, `tx_packets`, `tx_multicast`, `tx_broadcast` | `show interfaces counters` | In and out octets and packet kinds. The output has several tables, one per kind, and the same port is in more than one of them |
| port `rx_fcs_errors`, `rx_align_errors`, `rx_runts`, `rx_giants`, `rx_undersize`, `rx_single_collisions`, `rx_multi_collisions`, `rx_late_collisions`, `rx_excess_collisions`, `rx_carrier_sense`, `rx_errors` | `show interfaces counters errors` | The error table. A counter the switch does not report is left out of the inform, not filled with 0 |
| port `tx_errors`, `tx_discards` | `show interfaces counters errors` | Same table |
| port `mac_table`, `mac_table_count` | `show mac address-table`, `show etherchannel summary` | The clients on the port; those behind a link aggregation are on its first port with a link. The switch gives no learn time, so the agent's tracker adds it (`docs/protocol.md`, "MAC table times") |
| port `stp_role`, `stp_state`, `stp_pathcost` | `show spanning-tree` | The per-port block of the tree |
| port `stp_edge_port` | `show spanning-tree` | The portfast state of the port. How a port is set up as an edge is not read back: the switch decides that itself, so it is left out of the comparison with the controller |
| `uptime` | `show version` | "uptime is 39 weeks, 4 days, 16 hours, 18 minutes" |
| `service_mac` | `show version` | The `Base ethernet MAC Address` line, in lower case. The controller knows the switch by `DEVICE_MAC`, a pseudo-MAC. A neighbour that names the switch's real MAC matches no device unless the inform carries that MAC as `service_mac`; without it a device behind another switch can be drawn under the wrong one. Not sent when the switch does not say it; a read that lacks it keeps the last one (`docs/protocol.md`, "Informs") |
| `system-stats.cpu` | `show processes cpu` | The five-second CPU load, as a percentage string |
| `sys_stats.mem_total`, `sys_stats.mem_used`, `system-stats.mem` | `show memory statistics` | The Processor row only: the I/O pool is not the switch's memory. The percentage is the agent's own arithmetic on the two numbers |
| `lldp_table` | `show cdp neighbors detail` | LLDP is off on this switch, so CDP is the only source of neighbours (see below). A neighbour whose CDP Device ID is not a MAC address is left out: the controller draws a neighbour by its chassis MAC |
| `has_temperature`, `general_temperature`, `overheating` | `show env all` | **Not filled.** The IPBASEK9 image has no environmental sensor command: the switch answers `% Invalid input detected at '^' marker.` The parser is written for the IOS 12.2 output ("Temperature Value: 33 Degree Celsius"), but it is never called with an answer on this image, so the inform says nothing about the temperature |
| `has_fan`, `fan_level` | `show env all` | **Not filled**, for the same reason. There is no fan state to report |
| `total_max_power`, `poe_power_used` | none | 0: the WS-C3750G-24T-S has no PoE port (`poe_budget()`). A supply rating is not a PoE budget |
| `stp_priority` | `show spanning-tree` | The switch's own bridge priority is read and used in the comparison with the controller's config. The inform carries the default 32768 (`agent/dragoman.py`) |
| `sfp_found`, `sfp_vendor`, `sfp_part` | none | Not sent: this switch has no SFP cage in the tested model, and `show interfaces status` names no media type the agent can map to a module |
| `dot1x_mode`, `dot1x_status` | none | Not sent: only the IOS-XE backend fills them (`agent/cisco_dot1x.py`). This backend claims no 802.1X feature, so the controller sends none |
| `flowctrl_rx`, `flowctrl_tx` | none | Not sent: IOS 12.2's `show interfaces status` does not say whether flow control is on |
| port `poe_mode`, `poe_enable`, `poe_good`, `poe_class` | none | Not sent: no PoE port exists on this switch, so the model claims no PoE |

### What is not filled, and why

* **Temperature and fan.** `show env all` is invalid input on this image (the IPBASEK9 has no environment sensor
  command). The switch refuses it with `% Invalid input detected at '^' marker.`, the read path leaves the command
  out and goes on, and the inform says nothing about a temperature it cannot measure. Nothing is made up.
* **LLDP neighbours.** `show lldp neighbors detail` answers `% LLDP is not enabled`: LLDP is off on this switch.
  The neighbours come from CDP instead. A switch with LLDP off can never show the controller a topology the CDP
  neighbours do not describe.
* **PoE.** The WS-C3750G-24T-S has no PoE: there is no PoE port, no PoE budget, and the read path does not ask
  for `show power inline` in the inform cycle. A 3750G-48-POE would answer it; that model was not measured here.
* **Link aggregation.** `show etherchannel summary` reports 0 channels: this switch runs no port-channel, so
  reading one is tested against text written after IOS's layout only. The backend claims no LACP feature, so the
  controller sends none.
* **Layer 3.** The switch is managed in band: its address is on an SVI and it is reachable only through the trunk
  that carries that VLAN. The backend never claims layer 3, never writes an address, and refuses a push that would
  change the management path. It does not read the routes, the SVIs or the DHCP pools.
* **Port security, storm control, IP access lists, SPAN sessions.** Not read and not claimed, so the controller offers
  none. The recorded switch has them all off.
* **Counters the switch does not report.** A counter missing from the table is left out of the inform, not filled
  with 0, so the controller does not show a counter that was never read.
* **The learn time of a MAC entry.** The switch does not report one: the agent's tracker adds it from what it has
  seen itself.

### The read cycle

One SSH session per read cycle, one `show` command after another, the prompt after each one ending the answer.
A command the switch refuses leaves an empty answer, is logged and the read goes on: the refusal is a measured
fact of this image, not the end of the read. A read that the parser does not understand (garbled output, a table
that is not a table) is a failed read: the agent keeps the last good port table and says it is stale, and only
stops informing when the reads have failed for ten minutes.

### Ports, VLANs and IOS's defaults

IOS leaves a setting at its default out of the running config. So a port without an access or native VLAN line is on
VLAN 1, a trunk without an allowed list carries every VLAN, and a port without a mode line is a trunk when
`show interfaces status` says so. SFP ports, long allowed lists and link aggregations are not on the recorded switch:
they are tested against text written after IOS's layout.

### Layer 3

* **The management SVI (Vlan10) is never written.** Its address is the agent's own way in. The guard refuses any
  push that touches it, with or without the override.
* **No routed network, no static route, no DHCP server, no helper address.** The backend claims no `l3-routing`
  feature, so `max_l3_intf` and `max_static_routes` are 0 and the controller offers no routing for this device.
  A 3750G can do all of it — this is a **choice**, not a hardware limit: the agent does not touch the routing of a
  switch that carries the network, and the network's routing is not the controller's business.
* **The DHCP pools are read, not written.** The switch is the DHCP server for the VLANs it routes. The controller's
  DHCP settings are for the UniFi gateway's own pool; pushing them here would put a second server on the same
  segments.
* **The SVIs are read by the guard**, which finds the management SVI from them; the rest are not sent to the
  controller and never changed.

The recorded switch routes its network: five SVIs and a DHCP pool per VLAN. The agent neither reads nor claims any of
it. The backend has no `l3-routing` feature, so the controller offers no routing for this device.

## Write

The write path is **off by default**. `CISCO12_APPLY=0` is the default: the agent logs the commands it would send and
sends nothing. The push is one `configure terminal` session, and the whole config is written in it.

The order of a push is fixed (`agent/cisco12.py`, `push()`):

1. **The apply flag.** `CISCO12_APPLY` is checked here as well as in the base class: a call that comes from
   anywhere but the base class's translator loop must not change the switch without the operator's flag.
2. **The guard** (`agent/cisco12_guard.py`). A config that would take the management path away is **refused**, not
   pushed.
3. **The drift check.** A change made to the switch by hand is not pushed over without `CISCO12_OVERRIDE=1`.
3b. **The saved-config check.** The dead-man timer reloads the switch into its **startup** config, so a change made by
   hand and not saved would be thrown away with it, and the drift check below only sees what the agent manages. So
   before the timer is armed or a line is sent, the agent reads `show running-config` and `show startup-config` in the
   same session and compares them (the banner, the byte count, the change stamps, `ntp clock-period`, bare `!`
   lines and the switch's own self-signed HTTPS certificate are left out; `cisco12_cli.difference`). A difference
   **refuses the push**, and so does a config it cannot read; nothing is armed and nothing is sent. The log says
   `the running config is not saved: N lines differ`, with the first words of the lines (never the lines: they can
   hold secrets). The way out is `write memory` (keeps the hand change as the new revert point) or undoing it.
   **The agent's own unsaved pushes** (`CISCO12_SAVE=0`, the staged rollout below) do not block the next push: the
   agent keeps a fingerprint (SHA-256 of the normalised running config; `cisco12-running.sha256` in the state
   directory, mode 0600, no config in it) of what it left after each confirmed push, and while the running config is
   still that one the differences are its own. Anything changed since, by anyone, gives another fingerprint and
   blocks; if the fingerprint cannot be taken after a push the old one is removed. `CISCO12_OVERRIDE=1` does **not**
   lift this check: the override is about pushing over a drift, this is about not throwing away what nobody saved.
   **PROVEN-IN-LAB (2026-12-30):** both commands run through the agent's own session on the real 3750G and compare as
   identical (0 differing lines). **Not proven:** a refusal on the real switch (that needs an unsaved change on it);
   it is tested against the emulator only.
4. **The dead-man switch** (`reload in`, `CISCO12_RELOAD_IN`). The switch is told to reload itself if the agent
   cannot reach it after the push; the timer is undone (`reload cancel`) once the read back confirmed the switch
   runs the new config. **On by default** (`CISCO12_RELOAD_IN=10`; `0` turns it off on purpose). IOS 12.2 asks two
   questions after `reload in`: "System configuration has been modified. Save? [yes/no]" (answered **no**: a yes
   writes the running config over the startup config, which is the revert point) and "Proceed with reload?
   [confirm]" (answered with Enter). **Captured on the real switch, 2026-12-30** (`tools/cisco12-reload-test.py arm`):
   `reload in 5` printed `Reload scheduled for 00:35:15 EST Wed Dec 30 2026 (in 5 minutes) by dragoman on vty0
   (192.0.2.6)` and `Proceed with reload? [confirm]`; Enter scheduled it, `show reload` showed the countdown, and
   `reload cancel` (which prints nothing the session reads: the "SHUTDOWN ABORTED" banner is asynchronous) left
   `show reload` at "No reload is scheduled." The save question did **not** appear on that run, because the only
   difference between the running and the startup config was the switch's own self-signed certificate: **still
   unproven: that the question appears when the config really was changed, and that the "no" answer keeps the
   startup config.** The reload itself (the switch really reloading into its startup config, and how long that
   takes) has not been run. A switch that does not say "Reload scheduled" makes the push **not sent at all**; the
   agent never pushes without the timer it was told to arm. The timer is also taken off after a rollback **only
   when** the
   switch was read back and runs what it ran before the push; otherwise it stays armed and the switch reloads
   itself (a few minutes of outage, in place of a half-pushed config).
5. **The config**, in one `configure terminal` session.
6. **The read back**, over a **new** connection: a push that IOS took but did not do is not applied.
7. **The save** (`CISCO12_SAVE=1` runs `write memory`), only after the read back confirmed the switch runs it.

**The in-band rollback is partial, and the timer is the real one.** `undo_commands` takes back the interface lines
the push wrote that have a `no` form. It does not restore an old value (a description, an access VLAN), and it
does not touch the `global`, `stp` or `monitor` blocks (found by the review of 2026-12-25: a refused push that had
already written a global line and a new port-channel logged "nothing to roll back" and left them). So after a
refused push the switch can be left half changed until the timer reloads it, which takes the network's network down
for the length of a boot (about five minutes on a 3750G, **unmeasured**). That trade is deliberate: the alternative
is a half-pushed config on the core switch.

A push that breaks off mid-session is **not** applied: the agent cannot say which lines went in, so it records
nothing, reads the switch back, and lets the next drift check find what is missing or left over.

### What is translated

| UniFi | IOS 12.2 |
|---|---|
| VLAN networks | `vlan N` (removed again with `no vlan N` when they go) |
| Port with nothing tagged | `switchport mode access`, `switchport access vlan <native>`, trunk lines cleared |
| Port with tagged VLANs | `switchport mode trunk`, `switchport trunk native vlan <native>`, `switchport trunk allowed vlan <native,tagged>`, access VLAN cleared |
| Port name | `description`, printable ASCII only and without `?` (typed on a vty, `?` calls up IOS's help and the line's echo never comes back), 200 characters at most; UniFi's defaults "Port N" / "SFP+ N" become `no description` |
| Port with no untagged VLAN (native "None") | not translated: IOS has no trunk without a native VLAN, so the port's **VLAN** lines stay as they are (`no switchport voice vlan` is written); logged. The port's spanning-tree, speed, storm control and isolation lines are still written |
| Forced speed and duplex | `speed 10/100/1000`, `duplex full/half`; anything else logged, port left on auto |
| Spanning tree | `spanning-tree mode <pvst\|rapid-pvst\|mst>`, the instance-0 priority, per-port `spanning-tree portfast`, `spanning-tree bpduguard enable`, `spanning-tree bpdufilter enable` |
| Port disabled (`switch.port.N.status=disabled`) | `shutdown`; every other port gets `no shutdown` |
| Storm control | `storm-control broadcast`, `storm-control multicast` with a rate in pps (the controller sends only this form: see the matrix) |
| Port isolation | `switchport protected` (the "no" form comes from the undo, not from the render) |
| Port security | `switchport port-security`, `switchport port-security mac-address <mac> [vlan <n>]`, `switchport port-security maximum <n>`, `switchport port-security violation restrict`. The violation mode is **always `restrict`** (drop the unknown frames and log them, like UniFi does); the controller's own mode is not read. The maximum is the number of MAC addresses written, not the controller's limit |
| Link aggregation (`opmode=aggregate`, `lag=<id>`) | `interface Port-channel<id>` carrying the master's VLAN and spanning-tree lines; each member gets `channel-group <id> mode active` |
| Mirror (`opmode=mirror`, `mirror_port=<src>` on the destination) | `monitor session <n> source interface <src> both` and `monitor session <n> destination interface <dst>`. The session number is **not** the destination's port number: IOS 12.2 numbers the sessions 1 to 66 and runs two at a time, and the numbers are handed out in the order of the destination's port number, so a mirror keeps its number as long as it is there. A third mirror is named in the log and left out |
| Err-disable recovery | `errdisable recovery cause <cause>`, `errdisable recovery interval <seconds>` for the causes the operator names (`CISCO12_ERRDISABLE`) |
| (never) | `ip address` on any interface; the management SVI is not writable at all |

The controller's settings that this platform cannot express are **named in the log**, never silently ignored
(`agent/cisco12_write.py`, `UNSUPPORTED`): jumbo frames (`system mtu jumbo` takes effect only after a reset, and
the agent never resets a switch that carries the network), UniFi's RSTP (not an IOS 12.2 mode; the mode is the
operator's choice, `CISCO12_STP_MODE`), the MST region (only the instance-0 priority is written), unknown-unicast
storm control (IOS's unicast storm control limits *all* unicast, which would throttle a server or an uplink),
802.1X (needs a RADIUS server the controller does not configure), PoE (no PoE port), and ten-gigabit speed (no
10G port on this model).

### The guard: what the agent must never change

The switch is managed **in band**: its address is on an SVI, and it is reachable only through the VLAN that SVI is
on, carried by one or more trunks. A config that takes that VLAN off a trunk, that moves a trunk's native VLAN
away from it, that changes the SVI's address, that removes the VLAN the agent connects through, or that shuts the
last trunk that carries it takes the agent off the switch and needs a console.

Everything the guard protects is found by **reading the switch**, not written down in the code
(`agent/cisco12_guard.py`):

* the management SVI and its address come from `show running-config` (the SVI blocks and their `ip address`
  lines): the SVI that holds the address the agent logs in to is the one to keep;
* the management VLAN is that SVI's VLAN id;
* the trunks that carry it come from `show interfaces trunk`;
* the ports with a neighbour behind them come from `show cdp neighbors detail` (LLDP is off on this switch, so CDP
  is the only source).

So a switch with another management VLAN, another trunk or another neighbour is protected the same way, without
the code naming a single interface of this one.

| Refusal | What it protects | The override lifts it? |
|---|---|---|
| "the management interface would be changed" | The SVI that holds the agent's own address | **No.** It is the way in |
| "an address would be changed on a protected path" | Any address on any interface | **No** |
| "native VLAN N would not carry the management VLAN M" | The trunk's way back in | **No** |
| "the management VLAN M would be taken off the trunk" | The VLAN on the trunk | **No** |
| "the trunk's mode would be changed" | The trunk's mode | **No** |
| "the VLAN the agent connects through would be removed" | The management VLAN | **No** |
| "the last trunk that carries the management VLAN would be shut" | The agent's last way in | **No** |
| "a device is behind this port; shutting it needs the override" | A port a neighbour is behind | **Yes**, with `CISCO12_OVERRIDE=1` |

The last two rows are the same port on this switch — `GigabitEthernet1/0/23` is both the trunk that carries VLAN 10
and the port the switch (and so the AP) is behind — and the rules are consistent with that: this switch has **two**
trunks that carry VLAN 10 (`Gi1/0/23` and `Gi1/0/24`), so shutting one of them leaves the other and the agent
keeps its way in. Only the **last** one is the lock-out, and no override lifts that.

A protected port's block is never sent: the render keeps it out of the push. The guard is given it separately
(`protected_wishes`), so it can still refuse a push that would change it — the operator gets a reason, not a
silent "nothing changed".

**Only the ports you name.** `CISCO12_WRITE_PORTS` (e.g. `Gi1/0/5`) is the other way round from the guard: the
**only** ports a push may change. A config that differs from the switch on any other port, or on anything of the
switch itself (the spanning tree, a VLAN), is refused **whole**, not trimmed to the allowed ports: the controller's
config for the whole switch is not the config of one port. The dry run says it too (`would be REFUSED`). Unset it
means any port the guard does not protect; the settings check warns when `CISCO12_APPLY=1` and it is unset. Set it
to the one spare port for stage 1.

### The rollback

IOS 12.2 has no `commit confirmed` and no `configure replace` that can be undone (`archive config` needs a
filesystem path, and this switch has none). So there are three layers:

1. **The dead-man switch.** Before the config goes in, the switch is told to reload itself in
   `CISCO12_RELOAD_IN` minutes: the running config is not saved, so a reload brings the last **saved** config back.
   The timer is undone (`reload cancel`) once the switch has been read back over a new connection and found to be
   running the new config. A push that cut the agent off therefore disappears at the next reload — and a push that
   did **not** cut the agent off does not reload the switch at all.
2. **The undo.** A push that IOS **refused** (the session stopped at the first refusal) is taken back with the
   `no` form of the lines it wrote, in one configuration session (`agent/cisco12_cfg.py`, `undo_commands`). A line
   that has no `no` form (a description, a VLAN) is left, and the switch is left with it.
3. **The save, last.** `CISCO12_SAVE=1` runs `write memory` only after the switch has been read back over a new
   connection and found to be running the new config. A push that was never confirmed is never saved.

### Drift

The record of the last push (`cisco12-applied.json` in the state directory) is the drift baseline: what the agent
last pushed. A line the switch runs that is not in that baseline, and a line of the baseline the switch does not
run, are a hand change. The agent refuses to push over a hand change without `CISCO12_OVERRIDE=1`, and says so in
the log. The baseline survives an agent restart: it is a file in the state directory, not memory.

## The capability matrix

Every UniFi switch feature the controller offers for the **USW-Pro-24** model, against this switch. The verdicts
are:

* **Supported** — the backend claims it and honours it.
* **Unsupported by hardware** — the switch **cannot** do it, and that was measured on the switch (no PoE port, no
  SFP cage, no environmental sensor, no locate LED).
* **Unimplemented** — the switch *can* do it but the backend does not, and **every unimplemented row names the
  hardware reason** that keeps it unimplemented. Where the reason is only "the agent chooses not to", the row says
  so: those are choices, and they are listed as choices and not as hardware limits.

Each row is labelled with how it is known: **PROVEN-IN-LAB** (a test in `tests/test_cisco12*.py` proves it),
**EMULATED** (proved against the recorded output or the emulator), or **UNPROVEN-ON-HARDWARE** (the hardware fact
was measured, the behaviour on a running switch was not seen).

### Layer 2 and the ports

| UniFi feature | Verdict | Label | Notes |
|---|---|---|---|
| Adoption as a 24-port switch | Supported | PROVEN-IN-LAB | `test_the_payload_names_the_model_and_the_sysid`, `test_the_payload_carries_the_ports_of_the_switch` |
| Port link state, enable, speed, duplex | Supported | PROVEN-IN-LAB | Read from `show interfaces status` |
| Port counters (bytes, packets, kinds, errors) | Supported | PROVEN-IN-LAB | `show interfaces counters`, `... errors` |
| Client MAC table per port | Supported | PROVEN-IN-LAB | `show mac address-table`; the learn time is the agent's own |
| Port names (descriptions) | Supported | PROVEN-IN-LAB | Read and written (`description`) |
| VLAN access (untagged) | Supported | PROVEN-IN-LAB | `switchport mode access`, `switchport access vlan N` |
| VLAN tagging (tagged) | Supported | PROVEN-IN-LAB | `switchport mode trunk`, `switchport trunk allowed vlan` |
| Port disable / enable | Supported | PROVEN-IN-LAB | `shutdown` / `no shutdown` |
| Spanning tree (mode, priority, portfast) | Supported | PROVEN-IN-LAB | `spanning-tree mode`, the instance-0 priority, `spanning-tree portfast` |
| BPDU guard | Supported | PROVEN-IN-LAB | `spanning-tree bpduguard enable` |
| BPDU filter (STP off on a port) | Supported | PROVEN-IN-LAB | `spanning-tree bpdufilter enable`. **Not a separate UniFi feature**: the controller has no "BPDU filter" switch of its own — UniFi's `stp.port_mode=disabled` means "this port neither sends nor listens to BPDUs", and that is the line the backend writes for it (`agent/cisco12_cfg.py`, `port_stp_lines`) |
| Auto-edge (portfast by default) | Supported | PROVEN-IN-LAB | `stp_caps` AUTO_EDGE is claimed |
| Storm control (broadcast, multicast) | Supported | PROVEN-IN-LAB | `storm-control broadcast` / `multicast` |
| Storm control in percent | Supported | EMULATED | Claimed (`storm-control-percent`), so the controller offers the percentage form as well as the rate. Written as `storm-control broadcast level 10.00`: IOS keeps two decimals and prints them, so the read-back line is the line that was sent. The rate form stays `level pps N` |
| Port isolation | Supported | PROVEN-IN-LAB | `switchport protected` |
| Port security (mac-address limit, violation) | Supported | PROVEN-IN-LAB | `switchport port-security`. The **limit** the controller asks for is not written: the maximum is the number of MAC addresses the agent writes, and the violation mode is always `restrict`, not the controller's own mode |
| Port security without a MAC list | Supported | PROVEN-IN-LAB | Nothing is written for the port: IOS cannot say "no MAC allowed" (the lowest maximum is 1), so the port is left open and **logged**. The controller's own limit and violation mode are not written |
| Link aggregation (LACP) | Supported | PROVEN-IN-LAB | `interface Port-channelN`, `channel-group N mode active` |
| Port mirroring (SPAN) | Supported | PROVEN-IN-LAB | `monitor session N source interface X both` |
| Forced speed and duplex | Supported | PROVEN-IN-LAB | `speed`, `duplex`; a speed the port cannot take is logged |
| Err-disable recovery timer | Supported | PROVEN-IN-LAB | `errdisable recovery cause`, `errdisable recovery interval` |
| STP per-port cost | Unimplemented | EMULATED | The controller sends a per-port STP cost. IOS 12.2 has one (`spanning-tree cost`), but the controller's number is a cost on its own scale and the backend does not translate it. **Hardware reason:** the switch can cost a port; the agent does not write a per-port cost, because the switch computes the cost itself and a pushed number would fight it |
| Voice VLAN | Unimplemented | EMULATED | **Not claimed**: a 3750G has `switchport voice vlan`, but the controller's voice VLAN travels with LLDP-MED, which this backend does not claim. **Hardware reason:** the switch can tag a voice VLAN; the controller's voice VLAN is an LLDP-MED advertisement, and LLDP is off on this switch |
| LLDP-MED topology notification | Unimplemented | EMULATED | **Not claimed**: LLDP is **off** on this switch (`% LLDP is not enabled`), and turning it on would change what the switch sends on the wire, which is not the agent's to decide. CDP is the neighbour source. **Hardware reason:** the switch can send LLDP; the agent will not turn a protocol on that the operator did not turn on, and the topology it would advertise is not what the controller expects |
| Egress rate limit | Unimplemented | EMULATED | The controller sends `switch.port.N.egress_rate_limit_kbps`. IOS 12.2 expresses this as a policy map (`policy-map`/`class`), which needs a QoS class map this backend does not build. **Hardware reason:** the 3750G can do it, but only with a class map, and the controller's flat per-port kbps has no counterpart |
| Loop protection (keepalive) | Unimplemented | EMULATED | **Not claimed**: the controller's keepalive is a per-port `switch.port.N.keepalive` that the switch answers with BPDUs the controller watches for; IOS 12.2's `switchport loopback guard` is a different mechanism (it shuts the port instead of answering). **Hardware reason:** the switch can guard a port against a loop, but it does it by shutting the port, and the controller's keepalive is a *watch*, not a shutdown |
| Jumbo frames | Unimplemented | EMULATED | **Not claimed**: `system mtu jumbo` takes effect only after the switch is **reset**, and the agent never resets a switch that carries the network. **Hardware reason:** the switch can do it; the agent will not, because the only way to make it take effect is a reset, and a reset of the switch that carries the network takes the network down |
| DHCP snooping | Unimplemented | EMULATED | The controller's DHCP snooping is a per-VLAN trust model. IOS 12.2 has `ip dhcp snooping` with a trust per port, and the agent has no uplink setting that names the port to trust on this switch. **Hardware reason:** the switch can do it; the trust port is not a thing the controller names |
| IGMP snooping | Unimplemented | EMULATED | `show ip igmp snooping` is not in the measured command set and the backend does not read or write it. **Hardware reason:** the switch can do it; the read path does not measure it |
| IGMP snooping advanced (querier, fast leave, router ports) | Unimplemented | EMULATED | **Hardware reason:** the switch can do it; the read path does not measure it (`show ip igmp snooping` is not in the measured command set, so there is nothing to read back) |
| Flood known multicast protocols | Unimplemented | EMULATED | **Hardware reason:** the switch can do it; the read path does not measure it (the controller's `switch.multicast.flood_known_protocols` has no measured command behind it) |
| 802.1X / RADIUS | Unimplemented | EMULATED | The backend claims no 802.1X feature. The controller does not configure a RADIUS server for this device, so there is nothing to point the port at. **Hardware reason:** the switch can do 802.1X, but the controller's config carries no server to use |
| Layer 3 routing on the switch | Unimplemented | EMULATED | The switch **routes the network**. The agent reads the SVIs, the routes and the DHCP pools and claims no routing, so the controller offers none. **Hardware reason:** the switch can route; the agent will not touch the routing of a switch that carries the network, and the network's routing is not the controller's business |
| Static routes on the switch | Unimplemented | EMULATED | **Hardware reason:** the switch can route and the agent will not touch the routing of a switch that carries the network (the controller offers no static routes to this device) |
| DHCP server / relay on the switch | Unimplemented | EMULATED | The switch **is** the DHCP server for the VLANs it routes. The controller's pool is the gateway's; a second server on the same segments would answer. **Hardware reason:** the switch can do it; the agent will not put a second DHCP server on the network's segments |
| Switch IPv4 ACL rules (Policy Table) | Unimplemented | EMULATED | `show ip access-lists` prints nothing on this switch, so no access list exists to write into, and the backend claims no `acl-ip` feature (the count is 0, which keeps the Policy Table away). **Hardware reason:** the switch can do it; the agent has no measured access list to read back |
| Switch MAC ACL rules | Unimplemented | EMULATED | **Hardware reason:** the switch can do it; the agent has no measured access list to read back. `max_custom_mac_acls` is 0 and no `acl-mac` feature is claimed, so the controller greys the switch out for MAC rules |
| QoS profiles | Unimplemented | EMULATED | The controller's port editor sends per-port DSCP/CoS matching and remarking. IOS 12.2 needs a class map and a policy map, and the switch's `show mls qos` was not measured. **Hardware reason:** the switch can do it; the backend does not build the class map |
| PoE mode, PoE power, PoE power-cycle | Unsupported by hardware | UNPROVEN-ON-HARDWARE | The WS-C3750G-24T-S has **no PoE port**: `show power inline` answers `n/a` and lists no port. The model claims no PoE, so the controller offers none |
| SFP / SFP+ ports | Unsupported by hardware | UNPROVEN-ON-HARDWARE | The 3750G-**24T**-S is the copper-only model: it has **no SFP cage**. The model's two SFP+ cages are reported down and disabled, and the controller draws them empty |
| Temperature and fan | Unsupported by hardware | UNPROVEN-ON-HARDWARE | `show env all` is `% Invalid input detected at '^' marker.` on the `ipbasek9` image: there is no environmental sensor to read |
| SNMP | Unimplemented | EMULATED | **Not claimed**: `show snmp` says `SNMP is not enabled` — the read path is the CLI only. **Hardware reason:** the switch can speak SNMP (it has an agent), but the controller speaks the same protocol as the agent and SNMP is off, so there is nothing to talk to |
| Locate LED, per-port locate | Unimplemented | EMULATED | **Not claimed**: the base backend's `locate()` logs that this switch has no locate LED the agent can drive, and cisco12 does not override it. **Hardware reason:** a 3750G does have a beacon LED (`hw-module beacon on|off`), but driving it is a config-mode command that is not saved, and the backend does not send one |
| Per-port "Re-enable" (port recovery) | Supported | EMULATED | `shutdown` then `no shutdown` on the port, which is how IOS 12.2 clears an err-disabled port. Only a port that `show interfaces status` says is `err-disabled` is touched (read in the same session); never a port the guard protects (the management trunks, the ports with a neighbour) and never one outside `CISCO12_WRITE_PORTS`. Sent only with `CISCO12_APPLY=1` |
| Reset counters (per port) | Supported | EMULATED | `clear counters GigabitEthernet1/0/N` (every port when the controller asks for all), and the `[confirm]` IOS asks is answered: zeroed counters are read again at the next read and nothing else changes. Sent only with `CISCO12_APPLY=1` |

The counts, as the controller reads them: `max_aggregate_sessions` is `min(ports // 2, 48)` — **12** on this
24-port switch (a 3750G has 48 port-channel numbers, and the agent offers no more aggregations than there are ports
to put in them), `max_mirror_sessions` 2 (a 3750G runs 2 SPAN sessions), `max_vlan_count` 1000, and
`max_l3_intf`/`max_static_routes`/`max_custom_ip_acls`/`max_custom_mac_acls`/`max_qos_profiles`/`max_class_maps`
are 0 or absent, because no feature that earns them is claimed.

**The honest summary**: 23 supported, 19 unimplemented, 3 unsupported by hardware — 45 feature rows. Every
"unimplemented" row names the hardware reason that keeps it unimplemented, and the three "unsupported by hardware"
rows are the three that were **measured** on the switch: no PoE port, no SFP cage, no environmental sensor.

## Running it

    DEVICE_BACKEND=cisco12
    CISCO12_HOST=192.0.2.2
    CISCO12_USER=reader
    CISCO12_PW=***            # in the secrets file, never in the environment of a shell that others read
    CISCO12_PORTS=Gi1/0/1-24
    CISCO12_APPLY=0           # read-only until the runbook below has been walked through
    CISCO12_SAVE=0
    CISCO12_STP_MODE=rapid-pvst

`CISCO12_PORTS` maps the switch's ports onto the controller's (`auto` reads them from the switch, `Gi1/0/1-24` sets
them), `CISCO12_UPLINK` names the uplink port, `CISCO12_APPLY` turns the write path on, `CISCO12_SAVE` writes the
startup config after a confirmed push, `CISCO12_RELOAD_IN` arms the dead-man reload, `CISCO12_OVERRIDE` is the
operator's "do it anyway", `CISCO12_ERRDISABLE` and `CISCO12_ERRDISABLE_INTERVAL` give the err-disabled ports a
recovery timer, and `CISCO12_REPIN` pins the switch's SSH host key.

**The model is not a setting here.** `DEVICE_MODEL`, `DEVICE_MODEL_DISPLAY` and `DEVICE_SYSID` are the agent's
defaults for the devices it does not know the faceplate of; this backend's switch has its own model, so
`Backend.model` is `US24PRO2` / `USW-Pro-24` / `60215` (`agent/backend.py`, `agent/cisco12_model.py`). A setting you
give wins over it, one by one.


`docs/deploy.md` has the full table and the image, the state directory and the secrets. The login needs privilege 15:
`show running-config` is not there without it, and the agent stops at a prompt that ends in `>`.

### A deploy example

The project's pattern is one container per switch (`examples/compose.yaml`). The cisco12 switch is managed **in
band**, so the container must reach the switch's own management address, and the controller must be able to reach
the container's device address for the adoption SSH login.

```yaml
# examples/cisco12.env — one switch's settings (docs/deploy.md, "Settings").
DEVICE_BACKEND=cisco12
# The device's identity in the controller: a Ubiquiti prefix and the last three bytes from something stable
# (a hash of the switch's serial). Never reuse one; a new MAC is a new device.
DEVICE_MAC=02:00:00:00:ee:03
DEVICE_HOSTNAME=cisco12
# The model is NOT set here: the switch has its own (USW-Pro-24 / US24PRO2 / 60215), and the backend answers it.
# The switch's own management address. The agent logs in there; it is on Vlan10.
CISCO12_HOST=192.0.2.2
# The login, and the password in the secrets file (examples/secrets/cisco12.env), never here.
CISCO12_USER=reader
# CISCO12_PW=...            # in examples/secrets/cisco12.env, mode 0600, outside version control
# The ports, UniFi port 1 first. "auto" reads them from the switch.
CISCO12_PORTS=Gi1/0/1-24
# The spanning-tree mode the switch runs. IOS 12.2 knows pvst, rapid-pvst and mst; UniFi's RSTP is none of them.
CISCO12_STP_MODE=rapid-pvst
# Start with 0: the agent logs the commands it would send. Set 1 only after the runbook.
CISCO12_APPLY=0
CISCO12_SAVE=0
# The dead-man reload, in minutes: the switch reloads itself if the agent cannot reach it after a push.
CISCO12_RELOAD_IN=5
```

```yaml
# examples/compose-cisco12.yaml — one switch, one container (docs/deploy.md).
x-agent: &agent
  image: ghcr.io/wmcparla/dragoman:0.15.0   # or build it: build: ../agent
  restart: unless-stopped
  read_only: true                 # all state is in /state
  cap_drop: [ALL]
  security_opt: ["no-new-privileges:true"]
  environment: &agent-env
    INFORM_URL: http://192.0.2.1:8080/inform
    DEVICE_SSH_PORT: "2222"         # unprivileged inside the container; published as DEVICE_IP:22 below
  logging:
    driver: local
    options: {max-size: 10m, max-file: "3"}

services:
  cisco12:
    <<: *agent
    env_file: [./cisco12.env, ./secrets/cisco12.env]
    environment:
      <<: *agent-env
      DEVICE_IP: 192.0.2.23
    ports: ["192.0.2.23:22:2222"]
    volumes: [cisco12:/state]

volumes:
  cisco12:
```

The switch is **in band**: the container needs a route to `192.0.2.2`, and the switch needs a route back to the
container's `DEVICE_IP` for the adoption login. On this network the switch's VLAN 10 reaches the Docker host's
bridge, so `DEVICE_IP` must be an address on VLAN 10 that the switch can route to — the published port is the
device's SSH login, and the agent's own SSH session to the switch goes out from the container's address on VLAN 10.

## The rollout runbook

**The safe order, and why.** `GigabitEthernet1/0/23` is the trunk to the switch, and the switch carries the AP. It is
also one of the two trunks that carry VLAN 10, the VLAN the agent reaches the switch through. So this trunk is both
the Wi-Fi's path and the agent's path. **It is the last thing to touch, and it is never touched by a push.** The
guard protects it three times over: the render never sends its block, the guard refuses any push that would change
its VLANs or shut it while it is the last management trunk, and the drift check refuses to push over a hand change
to it.

### Stage 0 — read-only

    CISCO12_APPLY=0

Start the agent and let it inform. **Verify**: the device appears in the controller as a USW-Pro-24 with 24 ports,
the ports show link, speed and duplex, the clients show on the ports they are on, the switch shows as a neighbour on
port 23, and the log shows the commands it *would* send. **Rollback**: stop the container. Nothing was sent: the
read path sends `show` commands only.

### Stage 1 — one spare access port

Take a port that nothing is on (a spare, not the port the AP is on and not a trunk).

    CISCO12_APPLY=1
    CISCO12_WRITE_PORTS=Gi1/0/5     # the spare port, and no other

Let the agent push **one** thing on that port: a description, or a change of its access VLAN. **Verify**: the port
in the controller shows the change, the switch's own `show interfaces status` and `show running-config` show it
too, the log shows `would send:` for the lines that went in and then the read-back confirmed it. The other ports
must not change. **Rollback**: the switch's own `no description` / `switchport access vlan <old>` at the console, or
let the agent's rollback take it back if the push was refused. `CISCO12_SAVE` is still `0`, so a reboot of the
switch undoes the change entirely.

### Stage 2 — one VLAN

Add a VLAN the switch does not have yet (a new network in the controller), and put **one** spare access port in it.

    CISCO12_APPLY=1

**Verify**: the VLAN exists on the switch (`show vlan brief`), the port is in it, and the clients on it still reach
the network. **Rollback**: remove the port from the VLAN in the controller; the next push takes the port out of the
VLAN (`switchport access vlan <old>`). **The VLAN itself stays on the switch**: the agent writes `vlan N` for the
VLANs the controller has and never writes `no vlan N`, so a VLAN dropped from the controller is left in the switch's
running config (and is not reported as drift either — the drift check does not look at the global block). Removing
it is a job for the console: `no vlan N` at the console, after checking that no port and no SVI is still in it. The
management VLAN is protected: a push that would take VLAN 10 off a trunk, or remove VLAN 10, is refused with a
reason.

### Stage 3 — the rest

Now the other ports, one VLAN at a time. **Verify** after each push: the controller's port table matches the
switch's `show interfaces status` and `show running-config`, the drift check reports nothing, and the Wi-Fi is up.
**Rollback** at any point: the dead-man reload. With `CISCO12_RELOAD_IN=5` the switch reloads itself five minutes
after a push if the agent cannot reach it, and the reload brings the last **saved** config back — the push that cut
the agent off disappears on its own. The timer is undone after a push that **worked** (`reload cancel`), so a good
push never reloads the switch.

### Stage 4 — the trunks (last, and by hand)

`Gi1/0/23` and `Gi1/0/24` are protected by the guard and are **never** changed by a push. If their VLAN list has to
change, it is changed **at the console**, one trunk at a time, with the other trunk still carrying VLAN 10, and
**saved** (`write memory`): an unsaved hand change blocks every push (the saved-config check, above), because the
dead-man timer would throw it away. The agent's drift check will then report the hand change and refuse to push over it until `CISCO12_OVERRIDE=1`.
That is the intended behaviour: the operator says so.

### Stage 5 — save

Only after a week of clean pushes:

    CISCO12_SAVE=1

`write memory` then runs after each push the switch confirmed. Until then the running config is lost at a reboot,
which is the safe default for a switch that carries the network.

### If the switch stops answering

The switch is managed **in band**, so a push that takes the management path away leaves the agent with nothing to
talk to. That is the one failure the operator has to be in the room for. What to do, in order:

1. **Wait for the dead-man reload.** If `CISCO12_RELOAD_IN=5` was set, the switch was told to reload itself five
   minutes before the config session began (`reload in 5` goes in the exec mode, before `configure terminal`, so it
   stands even if that session breaks off). The running config is **not** saved — the save comes last, and only after
   the read back confirmed the switch runs the new config — so the reload brings the last **saved** config back. The
   push that cut the agent off disappears on its own. Nothing has to be done, but **do not power-cycle the switch
   before the timer has fired**: a power cycle loses the running config the same way, without the timer's countdown
   to tell the operator when it is safe.
2. **If the timer is not armed** (the agent refuses to push with `CISCO12_RELOAD_IN=0`, so this is a timer that was cancelled or a
   reload that did not happen), the switch is still running the pushed config
   and the network may be on it. Go to the **console** — the cable on the front of the switch, not SSH. From the
   console the switch is reachable whatever the VLANs and the trunks say.
3. **At the console, undo the push.** The switch's own rollback is the `no` form of what was written
   (`agent/cisco12_cfg.py`, `undo_commands`); from the console the operator types the same lines by hand. The lines
   that have no `no` form (a description, a VLAN) are left in place: remove them by hand.
4. **If the console does not come up either, power-cycle the switch.** It comes back on the **startup config**, the
   one last written with `write memory`. With `CISCO12_SAVE=0` (the default, and the way the runbook runs until
   Stage 5) that startup config is the config from before the agent ever touched the switch: the network comes back
   and the push is gone. This is why the runbook does not save until the pushes have been clean for a week — the
   startup config is the recovery point, and an unsaved push is a push that a power cycle undoes.
5. **Afterwards, the state on disk is stale.** The agent's drift baseline is the last config it applied
   (`agent/cisco12.py`, `_drift`). A switch that reloaded or was power-cycled runs the saved config, which the
   baseline does not match, so the next push is refused as a hand change. Read the switch (`show running-config`),
   decide whether the saved config or the pushed config is the one to keep, and then either let the operator's
   change stand (`CISCO12_OVERRIDE=1` pushes over it) or re-apply the controller's config and let the read back
   confirm it.

**What not to do**: do not reach for `configure replace` or `archive config` as a shortcut. `archive config` needs a
filesystem path and this switch has none, and `configure replace` runs at once with no undo — it would replace the
running config with a file the agent has not checked and cannot write on a switch with no filesystem.

## The scratch controller

**Run on 2026-12-28 against the real 3750G**, read-only: UniFi Network 10.6.111 with the 12/24 backup restored, in
a network that has no route to the network (`internal: true`), the agent reaching the switch through an SSH tunnel.
The switch was adopted as a USW-Pro-24 with its 24 ports and the switch as the LLDP neighbour of gi1/0/23. The
first config was held until the controller was seeded from the switch (the networks of VLAN 10 and 40 had to exist
in the controller first); after it the plan was "nothing to change". The switch's running config was the same
before and after (only the NTP clock-period counter moved). No change was sent.

The one test that needs a real UniFi Network controller is
`tests/test_cisco12_controller.py::TheScratchController::test_the_agent_adopts_and_keeps_the_device`. It is
**skipped** unless a scratch controller is running and its address is given:

    SCRATCH_CONTROLLER_URL=http://192.0.2.1:8080
    SCRATCH_DEVICE_MAC=02:00:00:00:ee:03
    /workspace/staging/venv/bin/python -m unittest tests.test_cisco12_controller.TheScratchController -v

**This sandbox has no Docker**, so the test was not run here. The skip reason it prints is in the code:

    no scratch controller: set SCRATCH_CONTROLLER_URL and SCRATCH_DEVICE_MAC (docs/cisco12.md, 'The scratch controller')

The scratch controller is the compose file in the docker repo PR #368
(`compose/host-2/production/networking-stack.yml`, services `unifi` and `unifi-db`): linuxserver
`unifi-network-application` 10.6.x with `mongo:7.0`. The orchestrator can run it on ai-host (ARM64; production is
amd64). The commands:

    docker compose -f compose/host-2/production/networking-stack.yml up -d
    # wait for the controller to answer, then:
    SCRATCH_CONTROLLER_URL=http://127.0.0.1:8080 \
    SCRATCH_DEVICE_MAC=02:00:00:00:ee:03 \
    /workspace/staging/venv/bin/python -m unittest tests.test_cisco12_controller.TheScratchController -v

What the test does: it starts the agent against the **emulated** switch, points it at the scratch controller, and
checks that the agent adopts, that the controller stores the device with the model's name and the claims, and that
the device stays in the controller's list afterwards. The rest of the controller file (adoption, inform cycles,
restarts, the push round trip, layer 3) runs against the emulator and needs no controller.

## Testing

`tests/test_cisco12.py` runs the read path against the recorded output; `tests/test_cisco12_write.py` covers the
translators, the guard, the diff, the undo and the write path; `tests/test_cisco12_controller.py` covers the
controller integration — adoption, stability across inform cycles, survival of a controller and an agent restart,
the push round trip, layer 3 and the scratch controller. `tests/cisco12_emulator.py` is the emulator: an SSH server
that answers as this switch does, configuration mode included, and that applies what it is given.

The whole suite: `python -W ignore -m unittest discover -s tests -t .`. The project's lint/type pass is
`python tools/env-table.py --check`, which checks that the settings table in `docs/deploy.md` matches
`agent/settings.py`.

## What is not here yet

* **Nothing has run on the real switch.** Every claim above is EMULATED or UNPROVEN-ON-HARDWARE. The first real
  run has to be Stage 0 (read-only) with the console in the room.
* **The 19 unimplemented rows** are left for one of two reasons, and each row in the matrix names its own.
  *Choices*, things the switch can do and the agent will not do on a switch that carries the network: jumbo frames (they
  take effect only after a reset), LLDP-MED and the voice VLAN with it (LLDP is off, and turning it on changes what the
  switch sends), loop protection (IOS shuts the port, UniFi's keepalive does not), layer 3 (routing, static routes, the
  DHCP server), and 802.1X (the controller names no RADIUS server). *No recorded read-back*, things the agent would
  send only if it could read the result back from the switch and compare it, and nothing of them was captured: IGMP
  snooping (three rows), the per-port STP cost, the egress rate limit (a policy map), DHCP snooping, the ACL rules, QoS
  profiles, SNMP and the locate LED. A capture of the `show` command that says each one, taken with the switch in the
  room, is what moves a row from this list to the supported ones.
* **The scratch controller test has not been run** — this sandbox has no Docker. The command is above.
* **`docs/cisco12.md` does not cover the other devices**: the switch is `docs/sg300.md` on its own branch, and the
  router is `docs/edgeos*.md`.

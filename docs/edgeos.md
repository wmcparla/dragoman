# EdgeOS: an EdgeRouter shown to the controller as a UniFi gateway

> **Read-only by default, and a starting point.** It shows the router in the UniFi controller. It read one
> real EdgeRouter Lite 3-Port (EdgeOS v3.0.1) over SSH on 2026-12-24 with read-only commands, and has since run
> read-only against a real UniFi Network 10.6.111 controller, where the router shows as a gateway. A **write path**
> (next release) exists, behind `EDGEOS_APPLY=1` and a feature flag (static routes only so far), both off by default. **It has been
> run against a real router through the agent, for static routes**: the revert, a dry run, a push, a removal, a main and
> a backup hop, and a route made in a real UniFi controller, on 2027-01-01 (see "The honest state").

`DEVICE_BACKEND=edgeos` reads an Ubiquiti EdgeRouter over SSH and builds the inform payload of a UniFi gateway
(the Gateway Lite, `UXG`). It is a gateway and not a switch: the agent tells the controller about its interfaces,
networks, VLANs, clients, routes and leases, and claims no switch feature at all.

The EdgeRouter is often a network's only router and its WAN edge, so this backend reads unless it is told to write.
The command allow-list is checked in the code that sends the command, not only in the caller, and the tests prove
it. With `EDGEOS_APPLY=0` (the default) a config the controller sends is read, translated and **not sent**: the
report of the push says what it would have done. With `EDGEOS_APPLY=1` and a feature flag, it is sent as one
transaction the router can undo (see "The write path").

The deploy example is in **[docs/deploy.md](deploy.md)** and **[examples/edgerouter.env](../examples/edgerouter.env)**.

## What was measured, and on what

From the captures of 2026-12-24 (`redacted/edgerouter/`, 38 files, read-only `show` commands and read-only
filesystem reads) of one **EdgeRouter Lite 3-Port** running **EdgeOS v3.0.1** (build 5862409), the router the operator
calls "edge-router".

| Fact | Value | Source |
|---|---|---|
| Model | EdgeRouter Lite 3-Port | `show version` -> `HW model: EdgeRouter Lite 3-Port` |
| Firmware | EdgeOS v3.0.1 (build 5862409) | `show version` |
| CPU | 2 x MIPS64, big endian | `show hardware cpu` |
| RAM | 491552 kB total (512 MB) | `show system memory`, `/proc/meminfo` |
| Ports | eth0, eth1, eth2 (3 x copper) | `show interfaces detail` |
| Uptime at capture | 277 days, 16:29 | `show system uptime` |
| WAN | eth0, DHCP client, 1000 Mb/s full duplex, link up | `show interfaces`, `show interfaces ethernet eth0 physical` |
| LAN | eth1, 198.18.1.1/27, 1000 Mb/s full duplex, link up | as above |
| LAN2 | eth2, 192.168.2.1/24, admin down, 10 Mb/s half duplex, link down | `show interfaces`, `show interfaces ethernet eth2 physical` |
| VLANs | 20 (198.18.2.2/25), 30 (198.18.3.2/25), 40 (198.18.4.2/24), all on eth1 | `show interfaces detail`; the capture's `ip -d link` confirms the ids |
| DHCP | pool `LAN` 66 addresses, 16 leased; pool `GuestLAN` 79 addresses, 0 leased | `show dhcp statistics` |
| Routes | one default via the WAN gateway, five connected | `show ip route` |
| Traffic Analysis (DPI) | **disabled**, module version 1.564 | `show ubnt offload` |
| Temperature | **not readable**: no `/sys/class/thermal/thermal_zone*` | `thermal` -> `cat: can't open ...: No such file or directory` |
| `ethtool` | **not installed** | `ethtool` -> `command not found` |

Two of those matter for the model choice and the honesty of the report:

- **DPI is off.** EdgeOS ships the Traffic Analysis module but it is disabled here, and the capture proves
  only that it *can* be disabled, not what it would do if enabled. Either way the EdgeRouter Lite cannot do
  what a UXG does with traffic identification.
- **There is no temperature sensor to read.** The inform's temperature field must be left out rather than
  invented.

## Which UniFi model to present

**UXG (UniFi Gateway Lite).**

Two candidates existed, and the prior art settles it:

| Model | Controller support | Verdict |
|---|---|---|
| `UGW3` (UniFi Security Gateway) | Network 10.6.x is the **last** release line that manages it; Ubiquiti ends support there | rejected |
| `UXG` (UniFi Gateway Lite) | a current UniFi OS gateway, provisioned by 10.6.x in the "udapi" format | chosen |

Sources: Ubiquiti's own end-of-life note for the USG (`help.cloudunifi.com/unifi/usg-end-of-life/`, says
Network 10.6 is the last line that supports the USG), and the prior art's own model table
(`amd989/unifi-gateway`, README, "Choosing the emulated model": `uxg` is the default, `usg` is deprecated
precisely because 10.6 is the last line that supports it).

Choosing `UXG` matters in three ways, all measured from the prior art's code:

1. The controller **provisions a UXG with the UniFi OS "udapi" format**, not the USG's format. The two are
   different config languages on the device, so this decides which format the controller sends a gateway.
2. A UXG inform **must carry `port_table`** (one entry per port with `port_idx` and `name`) *and*
   `udapi_version.versionDetail`. Without the first the controller finds no port information and sends no
   interfaces or DHCP config; without the second it sends no udapi config sections at all. The prior art
   says both in comments next to the code that sets them.
3. A UXG reports its **connected clients in `port_table[].mac_table`**, not only in the USG's
   `network_table[].host_table`. The prior art says so ("UniFi OS gateways report them here: the controller
   reads the USG's network_table host_table for the USG only, and without this shows every client as
   offline").

Port numbering: **the UXG numbers its ports the other way round from the USG** — `eth0` is the LAN and `eth1`
the WAN, where a USG has `eth0` as the WAN. The EdgeRouter's own `eth0` is its WAN and `eth1` its LAN, so the
agent must present the EdgeRouter's `eth0` as the UXG's `eth1` and the EdgeRouter's `eth1` as the UXG's `eth0`.
This is a mapping the agent makes; the numbers are the UXG's, not the EdgeRouter's.

**PROVEN-IN-LAB (production controller, Network 10.6.111, 2026-12-30):** the mapping has to hold in the `if_table` too,
not only in the `port_table`. The controller fills the gateway's `uplink` object and `last_wan_ip` from the `if_table`
entry that the inform's `uplink` (`eth1`) names. With the `if_table` in the router's own names that entry was the
EdgeRouter's LAN, so the controller took `198.18.1.1` for the WAN address and refused a LAN network that contains it
(`api.err.WanIpOverlapped` on `PUT rest/networkconf`, which blocked setting the site's Default network to the real LAN,
`198.18.1.1/27`). With the two ports named the UXG's way, `uplink`, `wan1` and `last_wan_ip` are the router's real WAN,
and the same `PUT` is accepted.

### What the controller expects in the inform

The inform is the same TNBU packet every UniFi device sends (`agent/inform.py`; the packet layout is in
`docs/protocol.md`). For a UXG the payload is JSON with, among others:

| Field | What the controller does with it | Source |
|---|---|---|
| `model`, `model_display`, `version` | the model decides the drawing and the firmware version | prior art `_create_complete_inform` |
| `mac`, `ip`, `netmask`, `hostname` | the device's identity; the controller finds the device by its MAC | prior art; `docs/protocol.md` |
| `port_table` | one entry per port: `port_idx`, `name`, `up`, `speed`, `media`, `is_uplink`, `mac`, counters, `mac_table` | prior art `_build_port_table` |
| `if_table` | per interface: addresses, counters, `rx_bps`/`tx_bps`, `up`, `speed` | prior art `get_if_table` |
| `network_table` | per network: address/CIDR, `stats`, `host_table`, `active_dhcp_lease_count` | prior art `get_network_table` |
| `udapi_version.versionDetail` | the udapi features and schema versions the gateway claims | prior art `UDAPI_VERSION_DETAIL` |
| `routes` | the routing table: `pfx` plus `nh` (next hop) entries | prior art `_build_routes` |
| `system-stats` | `cpu`, `mem`, `uptime` | prior art |
| `uptime_stats` | WAN health: uptime, availability, latency | prior art `_build_uptime_stats` |
| `ipv4_active_leases` | the DHCP leases: `mac`, `ip`, and for a UXG `leaseExpiry` | prior art |
| `speedtest-status` | the speed-test figures | prior art |
| `fw_caps` | the capability bits | prior art (`3`) |

The prior art is a **third-party emulator**, so its values are a guide and not a measurement of a Ubiquiti
gateway. Everything in the table above is marked assumed in the mapping table below unless the EdgeRouter's
own output produces it.

## The mapping table

Source: the EdgeRouter's own read-only commands. **Measured** means the value was read out of the captured
output of this device and the parser for it is tested against that capture. **Assumed** means the field's
meaning comes from the prior art or the protocol notes and this device has not been shown to produce it.

### Identity

| Inform field | EdgeOS source | Status |
|---|---|---|
| `mac` | `show interfaces detail` -> `link/ether` of eth1 (the LAN) | measured |
| `ip` | `show interfaces detail` -> `inet` of eth1 | measured |
| `netmask` | `show interfaces detail` -> the prefix length of eth1's `inet` | measured |
| `hostname` | `show system` (not captured; `show version` carries no hostname) | assumed |
| `model` | fixed: `UXG` | assumed |
| `model_display` | fixed: `Gateway Lite` | assumed |
| `version` | `show version` -> `Version: v3.0.1` | measured (the string) |
| `serial` | `show version` -> `HW S/N: <SERIAL>` | measured (redacted in the capture) |
| `state` | fixed: 2 (adopted) or 1 (pending) | assumed |
| `default` | fixed: False when adopted | assumed |
| `inform_url`, `inform_ip` | the agent's own settings, as for every backend | measured (the agent's own) |

### Ports and interfaces

| Inform field | EdgeOS source | Status |
|---|---|---|
| `port_table[].port_idx` | the agent's own numbering (1..N over the EdgeRouter's physical ports) | measured (the agent's own) |
| `port_table[].name` | the UXG's name for the port (`eth0`=LAN, `eth1`=WAN) | assumed (the prior art's convention) |
| `port_table[].ifname` | the EdgeRouter's interface (`eth0`, `eth1`, `eth2`) | measured |
| `port_table[].up` | `show interfaces detail` -> the `state UP` flag and `LOWER_UP` in the flags | measured |
| `port_table[].speed` | `show interfaces ethernet ethN physical` -> `Speed: 1000Mb/s` | measured |
| `port_table[].full_duplex` | `show interfaces ethernet ethN physical` -> `Duplex: Full` | measured |
| `port_table[].media` | from the speed (`GE` at 1000) | assumed (the prior art's table) |
| `port_table[].is_uplink` | the agent's choice: the port that is the WAN | measured (which port that is) |
| `port_table[].mac` | `show interfaces detail` -> `link/ether` | measured |
| `port_table[].rx_bytes`, `tx_bytes`, `rx_packets`, `tx_packets` | `show interfaces detail` -> the `RX:`/`TX:` blocks | measured |
| `port_table[].rx_errors`, `tx_errors`, `rx_dropped`, `tx_dropped` | `show interfaces detail` -> the `errors`/`dropped` columns | measured |
| `port_table[].rx_multicast` | `show interfaces detail` -> the `mcast` column | measured |
| `port_table[].rx_bytes-r`, `tx_bytes-r` | worked out from the counters between two informs | measured (the agent's own arithmetic) |
| `port_table[].mac_table` | `show arp` (the complete entries) and `show dhcp leases` | measured |
| `if_table[]` | the same counters and addresses as the port table, per interface. The two ports are named the UXG's way (`name` `eth1` is the EdgeRouter's `eth0`, the WAN; `eth0` is its `eth1`, the LAN) and `ifname` is the router's own name; a VLAN interface keeps the router's name. The controller reads the gateway's WAN address from the entry that the inform's `uplink` (`eth1`) names | measured |
| `network_table[]` | `show interfaces detail` + the VLAN id from `/proc/net/dev` (the interface's own name); the capture's `ip -d link` confirms the ids | measured |

### VLANs and networks

| Inform field | EdgeOS source | Status |
|---|---|---|
| the VLAN id of a network | `/proc/net/dev` -> the interface's own name: `eth1.20` is VLAN 20 (the capture's `ip -d link` says the same: `vlan protocol 802.1Q id 40`) | measured |
| a network's address and prefix | `show interfaces detail` -> `inet` of the VLAN interface | measured |
| a network's name | `show interfaces` -> the `Description` column (`Personal`, `Private/IoT`, `Testing`) | measured |
| `active_dhcp_lease_count` | `show dhcp statistics` -> the `# leased` column | measured |
| `network_table[].host_table` | `show arp` and `show dhcp leases` | measured |
| `ipv4_active_leases` | `show dhcp leases` -> IP, MAC, expiration | measured |
| `ipv4_active_leases[].leaseExpiry` | `show dhcp leases` -> `Lease expiration` | measured |
| `ipv4_active_leases[].hostname` | `show dhcp leases` -> `Client Name` | measured |

### System

| Inform field | EdgeOS source | Status |
|---|---|---|
| `system-stats.uptime` | `show system uptime` -> `277 days, 16:29` | measured |
| `system-stats.cpu` | **not available**: no command gives a CPU percentage | assumed (0) |
| `system-stats.mem` | `show system memory` -> used / total | measured |
| the CPU itself (its architecture and how many there are) | `show hardware cpu` -> `Architecture: mips64`, `CPU(s): 2` | measured |
| the load average | `show system uptime` -> `load average: 0.08, 0.03, 0.01` (the inform has no field for it) | measured (read; no field to put it in) |
| `uptime_stats.WAN.uptime` | the same uptime, when the WAN has an address | measured |
| `uptime_stats.WAN.latency_average` | **not available**: EdgeOS has no ICMP latency command in the captures | assumed (0) |
| `uptime_stats.WAN.availability` | **not available** | assumed (0) |
| `routes[]` | `show ip route` | measured |
| the temperature | **not available**: no thermal zone exists on this device | measured (its absence) |
| `speedtest-status` | **not available**: the EdgeRouter has no speed-test command in the captures | assumed |
| `has_dpi` (whether the gateway can identify traffic) | `show ubnt offload` -> `dpi: disabled`, module version `1.564` | measured |
| `udapi_version.versionDetail` | the prior art's table, minus what this device cannot do | assumed |
| `fw_caps` | the prior art's value | assumed |

### Counted

- **Measured: 36 rows. Assumed: 13 rows.** (49 rows in total, counted from the tables above: every row carries
  "measured" or "assumed" in its status column, and none carries both. The count is checked by
  `tools/count-edgeos-mapping.py`, which reads the rows themselves.)

## The read path

`agent/edgeos.py` opens one SSH session with asyncssh, key authentication only, and runs only the read-only
commands on an allow-list; `agent/edgeos_parse.py` turns each command's output into plain data; the backend
builds the UXG inform payload from that data. A few reads of `/proc` and `/sys` are on their own allow-list,
so a file that is not named there cannot be read either. Each read is one exec channel, and a `show` command goes
through `/opt/vyatta/bin/vyatta-op-cmd-wrapper` (a plain `show version` is "command not found" in a non-interactive
shell; the first version of this backend asked an interactive shell to run it, and every read failed on the real
router). `tests/emulator/edgeos.py` replays the captured
transcripts byte-for-byte, so the parsers are tested against the real device's output without the device.

**When the router does not answer.** One command, or one file, may take 30 s (`COMMAND_TIMEOUT`) and a whole read 120 s
(`READ_TIMEOUT`), so a command that hangs cannot stop the informs. A read that fails keeps the last reading for ten
minutes (`polled.STALE_MAX`, as for the switch backends); after that, or at once when there never was a good read, the
agent stops informing, so the controller shows the gateway as disconnected instead of online with a reading from an
hour ago. The first read that works brings it back. A file that is missing (the EdgeRouter Lite has no thermal zone) is
not a failure; a file that times out is.

| In the controller | From |
|---|---|
| The three ports: up, speed, duplex, counters | `show interfaces detail`, `show interfaces ethernet ethN physical` |
| The networks: the WAN, the LAN and the three VLANs | `show interfaces detail` (the VLAN ids come from `/proc/net/dev`) |
| The clients: from the DHCP leases and the ARP table. The ARP entries of the WAN port (`eth0`, and a VLAN interface of it) are left out: that is the provider's gateway, not a client | `show dhcp leases`, `show arp` |
| The routes | `show ip route` |
| The uptime, the memory and the load average | `show system uptime`, `show system memory` |
| The DHCP leases, with their expiration | `show dhcp leases` |
| The CPU: its architecture, how many there are, its model | `show hardware cpu`, `/proc/cpuinfo` |
| Whether the gateway can identify traffic (DPI) | `show ubnt offload` |
| Whether there is a temperature sensor | `/sys/class/thermal/thermal_zone0/temp` |

## What is read, and what the router cannot report

The controller draws a gateway's pages from the model it is given (`UXG`), so they carry the whole UniFi gateway
feature set whether or not the router behind it can do it. This backend reports what it can read, and leaves out
(never invents) what it cannot. Nothing in this section is changed on the router.

**Read** (labels: **PROVEN-IN-LAB** means the agent's tests exercise it against the recorded output of the real
router):

| Gateway feature | Verdict | Label | Why, or what it does |
|---|---|---|---|
| **Interfaces and port state** (up, speed, duplex, counters, errors) | supported | PROVEN-IN-LAB | `show interfaces detail`, `show interfaces ethernet ethN physical`; parsed by `agent/edgeos_parse.py` against the captured transcripts |
| **Networks and VLANs** (address, prefix, the VLAN id, the network's name) | supported | PROVEN-IN-LAB | `show interfaces detail` and `/proc/net/dev`; the VLAN id comes from the interface's own name |
| **Clients and the host table** (per port and per network) | supported | PROVEN-IN-LAB | `show arp` and `show dhcp leases`; reported in `port_table[].mac_table` and `network_table[].host_table`, as a UXG must |
| **DHCP leases** (with their expiration) | supported | PROVEN-IN-LAB | `show dhcp leases` -> `ipv4_active_leases`, with `leaseExpiry` |
| **The routing table** | supported | PROVEN-IN-LAB | `show ip route` |
| **Uptime, memory, the load average** | supported | PROVEN-IN-LAB | `show system uptime`, `show system memory` |
| **The CPU's description** (architecture, how many, the model) | supported | PROVEN-IN-LAB | `show hardware cpu`, `/proc/cpuinfo` |

**The router cannot report these**, so the agent leaves the field out or marks it absent (never a made-up zero):

| Gateway feature | Verdict | Label | Why, or what it does |
|---|---|---|---|
| **The speed test** (`speedtest-status`) | unsupported by hardware/OS | PROVEN-IN-LAB | the EdgeRouter has no speed-test command: no such command in the captures of 2026-12-24 |
| **The temperature reading** | unsupported by hardware/OS | PROVEN-IN-LAB | this device has no thermal sensor: `cat /sys/class/thermal/thermal_zone0/temp` -> no such file. The reading asks anyway and reports the shell's error, so the claim comes from the device and not from a constant |
| **Port PoE** | unsupported by hardware/OS | PROVEN-IN-LAB | the Lite's three ports are copper and have no PoE: `show interfaces` -> three copper ports, no PoE |
| **The CPU percentage** | unsupported by hardware/OS | PROVEN-IN-LAB | EdgeOS has no command that gives one; the field is left at 0 rather than invented. What the device does give is the load average |
| **The WAN latency and availability** | unsupported by hardware/OS | PROVEN-IN-LAB | EdgeOS has no ICMP latency command in the captures; both figures are 0 |

Everything else a controller can configure on a gateway (static routes, DNS forwarding, DHCP scopes, port forwards,
NAT, the firewall, the LAN interfaces and so on) is changed only by the write path below, behind its feature flag.

## The seed: adopt read-only

A newly adopted device has nothing in the controller but defaults, so the controller's first config says
"everything at its defaults". Applied to a router that already carries the network's traffic, that would strip its
VLANs, its addresses and its rules in one push. So the EdgeOS backend **imports the router's own configuration
into the controller's view** (`agent/edgeos_seed.py`) and pushes nothing.

The seed reads `show configuration` and turns it into the controller's own shape: the interfaces and their
addresses, the VLANs and their networks, the WAN, the DHCP scopes and their static mappings, the DNS forwarders,
the static routes, the NAT rules, the port-forwarding rules and the firewall rule sets. Every object in it says
the **router owns it**, not the controller: the seed is the router's own state, imported, and the agent writes
nothing because of it.

Two things follow from that, and both are in the code:

- **A first push is a dry run.** With the write path off (the default) the agent still parses the controller's
  config and renders the changes, and puts them in `last_push` as a **dry run**: what it would do, and nothing
  sent.
- **The seed is read again at every adoption.** A new controller has a view of its own, and the objects in the
  old seed say the *previous* controller's view of the device. So an adoption drops the seed
  (`agent/edgeos.py`, `adopted()`), and it is read afresh from the router.

**The read-only seed is the first stage of the rollout**, and it is the only stage that needs no flag: the
read path runs with every flag off. The stages after it are in **[docs/edgeos-rollout.md](edgeos-rollout.md)**.

## The write path

The write path turns the controller's gateway config into EdgeOS commands and sends them in one transaction the
router itself can undo. This version writes **one thing, the static routes**, behind a flag that is off by default,
and it is a dry run until the master switch is on too. The other things a UniFi gateway config holds (the networks and
their VLANs, the DHCP scopes, DNS, port forwards, NAT, the firewall) are not written, and the report names them
(`unknown`) instead of guessing; each will come as a change of its own, with its own flag.

### The feature flags

Everything the agent could push sits behind its own flag, and **every flag is off by default**
(`agent/edgeos_flags.py`). There is no "all" switch: the operator turns one on at a time, because this router is the
network's only router and a mistake takes the whole network offline.

| Flag | Risk | What it pushes |
|---|---|---|
| `EDGEOS_APPLY=1` | — | The master switch. Without it the agent reads, whatever the feature flags say. |
| `EDGEOS_FEATURE_STATIC_ROUTES=1` | low | `protocols static route <network> next-hop <address>` |
| `EDGEOS_OVERRIDE=1` | — | Writes the controller's value over a hand-made change to an object the agent owns. Without it the push is **held** and the report says so. A route that was changed by hand and that the controller has dropped is not deleted even with it: it stays on the router, and stays in the record as the agent wrote it. |

A feature that is off is not rendered and not even claimed: the report names the features that were off, so a config
the agent only partly understood is visible rather than silent. With the flags off, `apply()` still parses the
controller's config and renders the changes, and puts them in `last_push` as a **dry run**: what it would do, and
nothing sent.

### The write table

What the controller's config becomes, and where it goes. The syntax is EdgeOS's documented one, and a real
EdgeRouter Lite took it (see "The honest state").

| Controller | EdgeOS | Feature flag |
|---|---|---|
| The static routes (`routes/static`) | `protocols static route 198.19.0.0/24 next-hop 198.18.1.2 distance 5`. A route is a network and one next hop: a main and a backup hop are two routes, and dropping one deletes only that hop. A route that leaves by an interface is refused (UniFi's interface names are not the router's), and so is one with no next hop. An IPv6 route is listed as skipped (EdgeOS keeps those under `route6`) and does not hold the IPv4 ones | `EDGEOS_FEATURE_STATIC_ROUTES` |

### Quoting

The commands are lines of a shell script that runs as the router's configuration user, and some of the values in them
come from the controller. Every value is therefore quoted with `shlex.quote` (`_q` in `agent/edgeos_translate.py` puts
single quotes round it; `delete` commands quote the object's name too), and the apply step refuses any line that is
more than one command (see "The write allow-list"). `QuotingTest` in `tests/test_edgeos_write.py` runs generated lines
through a real shell with `cw` replaced by a function that prints its arguments.

### Which objects are the agent's

The controller does not own the router's configuration. The agent owns what it wrote itself, and nothing else
(`agent/edgeos_own.py`, `agent/edgeos_record.py`). A static route has no description to put a tag in, so the record of
what the agent wrote (below) says which routes are its own. For objects that have a description and a number (the
firewall rules, NAT rules and port forwards a later change will write), the marks are the agent's number range (5000
up) and the `dragoman:` tag in the description; both are needed.

**A push is made only against a router that was read.** If the configuration cannot be read or parsed, nothing can
be compared with it: the drift check and the management guard (which holds the management network's DHCP scope and
the address the agent's session runs over) would all find nothing and let the push through. So with `EDGEOS_APPLY=1`
the push is **held** (`last_push["unreadable"]`, and the log says why) when the configuration was not read, or when it
does not show the management network (`eth1`). The dry run still reports what it would do, and says the checks
against the router were not made.

### The revert flow, and its three checks

**What the router's revert really is (read off a real EdgeOS 3.0.1 router on 2026-12-29, `PROVEN-ON-HARDWARE` for
the source, `UNPROVEN` for the timing).** `vyatta-cfg-cmd-wrapper` has no `commit-confirm` and no `confirm`: it
knows `begin end discard set delete deactivate activate show comment commit save load rule-rename move`, and
answers anything else with `Invalid command`. The CLI's `commit-confirm` is `/opt/vyatta/sbin/vyatta-config-mgmt.pl
--action commit-confirm --minutes N`, and its source says:

1. it **copies the saved boot config** (`/config/config.boot`) aside as the rollback config;
2. it schedules an `at` job (`atd` runs on the router) for N minutes ahead that **writes that copy back as the boot
   config and reboots the router**;
3. it records the job in `/var/run/confirm.job`; `--action confirm` removes the job (`atrm`) and the file.

So the revert is **a reboot into the saved configuration**, not an in-place undo: the WAN is down for the length of
a boot, and anything that was changed and not saved before the push is lost with the pushed change. The agent is built
around that:

- **It does not start over an unsaved difference.** A precheck (read-only) compares `/config/config.boot` with the
  running configuration, comment lines and blank lines left out, and refuses the push when they differ: save the
  running configuration first (`save`, in configure mode, on the console). It also refuses while
  `/var/run/confirm.job` exists. The running side is read with `cli-shell-api showConfig --show-active-only
  --show-show-defaults`, not `show configuration`: that prints the SSH keys and the password hashes as asterisks
  and leaves out `protocol-version v2`, so it can never equal the file (found 2026-12-30: the first precheck
  refused a router that had just been saved). With the `cli-shell-api` form the two are identical line for line.
  On the real router the two differed at the time of writing, so **the first push needs one manual `save`**.
- **It arms before it commits**, so there is no moment in which the change is live and nothing would undo it, and it
  checks that the job file exists afterwards (the script answers "Another confirm is pending" with a status of 0 when it
  did not arm). A refused commit takes the timer off again.
- **It confirms only a revert that is still scheduled.** `--action confirm` answers "No confirm pending" with a status of
  0 when the job has already run; the confirm script checks the job file before and after.

The change is made in one transaction (`agent/edgeos_apply.py`, run as `sg vyattacfg -c "bash -s"` with the script on
stdin):

    cw begin
    cw set protocols static route '198.19.0.0/24' next-hop '198.18.1.2'   # each one guarded: || { cw end; exit 2; }
    ...
    echo y | script -qec "sudo -n /opt/vyatta/sbin/vyatta-config-mgmt.pl --action commit-confirm --minutes 5" /dev/null
                                                                         # arm (as root, under a tty), check it is armed
    cw commit                                                            # refused: disarm, exit 4
    cw end

The agent then checks that the router still works. **All three checks must pass** before anything is
confirmed:

| Check | What it does | What it proves |
|---|---|---|
| **The management session** | a new SSH session to the router, over the management address, with the agent's own key, and `show version` | the management access still works: this is the check that matters most, because it is the one a lock-out breaks |
| **The WAN gateway ping** | the router pings the gateway its default route points at (`ping -c 3 -W 2 <gateway>`) | the router's own way out still works |
| **The DNS lookup** | the router asks its own resolver for a name that is not local (`host -W 5 a.root-servers.net 127.0.0.1`, an answer of `has address` is a pass; `EDGEOS_VERIFY_DNS_NAME` names another) | the DNS forwarding still works, and the router's own resolver still answers. `localhost` would not do: the router answers it from its hosts file, so the check would pass with the forwarding broken |

**The same checks run before anything is armed.** A router whose gateway does not answer a ping, or whose resolver
does not answer, would fail them after the change too: the change would never be confirmed, the router would reboot
into its saved configuration, and a retry would do it again. If a check fails before the change, the push is refused
(`ApplyRefused`: nothing armed, nothing sent) and the report names the check.

A check that fails is recorded and the next one is still tried, so the report says **which** of them
failed. The verification is tried up to three times, two seconds apart, and it has to fit inside the
revert window.

If any check fails, the agent sends **nothing more**: no confirm. The router's own timer reboots it into the saved
configuration, and the push is reported as not confirmed. The push stays written down (`edgeos-pending.json`) until the
router has had its revert window and a margin: until then the router may still show the pushed change, so nothing is
sent and nothing is recorded, and after it the router shows which it has (see "A push whose answer was lost").

**The same commands are not sent again after that.** The agent keeps a digest of the commands of a push the router
reverted in `edgeos-reverted.json` in its state directory (mode 0600, the last 20). While the controller sends a config
that renders to the same commands, the push is **held** (`last_push["reverted"]`, and the log says why) and no
session is opened: the controller's retries would otherwise reboot the router again every few minutes. A config that
renders to other commands is tried. When the cause is found and fixed, delete the file to let the same commands go
again (after the router has settled the push: the agent records the digest again as long as the push is written
down). A push refused before the commit (the precheck, the checks before the change, a refused transaction) is not
reverted, because nothing was committed, and is retried after the usual pause.

**Found on the real router on 2026-12-29, all of which would have stopped every push:**

- `Session.run` called a method the SSH process does not have, so every push ended at "the transaction could not be
  started". The tests used fake sessions that never reached it; `SessionTest` now runs the real class.
- The wrapper has no `commit-confirm` or `confirm` (above).
- `nslookup` is not installed on EdgeOS (`host` is), and the operational wrapper answers `ping` with `Invalid command`
  (the Linux `ping -c` works). Both checks could never have passed.

**Found on the real router on 2026-12-30, each of which would also have stopped every push** (the arming is now
proven end to end by `tools/edgeos-revert-test.py arm`: armed, job file written, confirmed, job file gone, `atq`
empty):

- **The precheck could never pass.** `show configuration` prints the SSH keys and the password hashes as asterisks and
  leaves out the default node `protocol-version v2`, so it never equals the saved file. The running side is read with
  `cli-shell-api showConfig --show-active-only --show-show-defaults`, which on this router equals the saved file line
  for line.
- **The "Proceed?" question is asked through the terminal, not stdin.** On an exec channel the script dies with
  "Cannot write to terminal: No such device or address". The arm runs under `script -qec`, with `echo y |` as the answer.
- **The script has to run as root**, as the CLI's own `commit-confirm` runs it. As the agent's login it scheduled the `at` job
  and then died writing `/var/run/confirm.job` (`/var/run` is root's) and the root-owned
  `/config/archive/config.boot-rollback`: a reboot was left scheduled that `--action confirm` could not find (it was
  removed by hand with `atrm`, 90 seconds before it was due). The arm, the confirm and the disarm now run under
  `sudo -n`, and an arm that fails or leaves no job file removes the `at` jobs that are new since it started
  (`strays`). **The login the agent uses needs passwordless sudo**: the agent's login on this router has `NOPASSWD: ALL`; the
  narrowest grant that works is `vyatta-config-mgmt.pl`, `atq` and `atrm`. The scheduled revert is itself a root job
  (`sudo sg vyattacfg ...`), so this also covers the revert.

**Earlier review findings that still hold.**

- The script's exit status is its last command's: every step that can fail is guarded, so a refused step followed by
  `cw end`, which succeeds, is not read as a success. `ScriptRunTest` runs the generated scripts in a local shell
  against fake router tools and checks the exit statuses and the order.
- The WAN check is read from the ping summary (`3 packets transmitted, 3 received`), not from the word "success".
- The gateway is read from the default route in `show ip route`; when it cannot be read the log says the WAN ping is not
  part of the verification.
- The verification has a clock. No further attempt is made, and no confirm is sent, when less than 45 seconds of the
  revert window is left.

**Proven on hardware:** the arming and the confirm (2026-12-30), and the revert itself (2027-01-01): a change that was
committed and not confirmed was undone by the router, which rebooted into its saved configuration about two minutes
after the commit. The agent's own log of the outage, read from the production container during that test, shows its
reads of the router failing from 05:01:54 UTC and working again at 05:04:43 UTC ("after 186 s"): **the WAN router is
unreachable for about three minutes when a revert fires.** `tools/edgeos-revert-test.py arm` and `fire`
(`docs/edgeos-rollout.md`, stage 1b) test this with a harmless change and a 2-minute timer.

**The save is left to the operator.** The agent confirms the change and does not save it: an unsaved change does not
survive a reboot, and the next push is refused until the running configuration is saved (above). The push's report
carries the exact line to run by hand.

### The lock-out guard

Four things on this router may never change, because changing them takes the management access away
and a lock-out cannot be fixed from outside (the WAN is assumed unreachable). The guard refuses them
**before** anything is rendered, so a refused change never reaches the router at all. The guard is
not a check the caller may forget: the translator calls it on every change
(`agent/edgeos_guard.py`).

| Guarded | Why | The refusal names |
|---|---|---|
| **The WAN's addressing on `eth0`** | the router gets its address from the ISP over DHCP and the address is not written down anywhere | the field the change touches |
| **The management access**: `eth1`'s own address, the SSH service, the `system login` users | the agent's own SSH session runs over `eth1`, and the agent's login *is* a `system login` user, so a change to either can lock the agent out of the router it is trying to fix | the path and the field |
| **The DHCP scope of the management VLAN** | the devices on the management network, and the agent's own address, are served by that scope | the scope and the field |
| **The default route** (`0.0.0.0/0`) | it is the router's only way out, and from outside a broken default route looks the same as a broken WAN | the destination |

The VLAN interfaces that sit on the management interface (`eth1.20` and the rest) are **not** the
management path: the agent's session runs on the untagged interface, so a VLAN's address is an
ordinary network the agent may manage.

The guard **learns the management address off the router's own configuration** before it judges a config
(`agent/edgeos.py`, `_learn_management()`): without that address it cannot tell a config that moves the
management network from one that keeps it. And the management check runs **before** the feature flags
(`agent/edgeos_translate.py`): a lock-out is not a feature the operator may leave off, so the refusal is
visible even with every flag off.

A refused feature is reported as a refusal with its reason, in `last_push["refused"]`, and the push
carries on with the features that were not refused.

### The least-privilege login trade-off

EdgeOS has two roles and no more: **admin** can do everything, **operator** can read the operational
state but not the configuration. The agent needs both halves — the read path needs `show configuration`
(the seed and the drift check read it), and the write path needs the configuration transaction — so
**the agent logs in as admin** (`agent/edgeos_access.py`).

What it does not hold is the authority to change anything the operator did not ask for, and that is
enforced in the agent's code rather than by the router's role:

  * the **read allow-list** (`show ...` and a named list of files in `/proc` and `/sys`), checked in the
    code that sends the command;
  * the **write allow-list**: the parts of the configuration the agent may touch at all (today
    `protocols static route`), checked on the lines that are sent;
  * the **ownership rule** and the **lock-out guard**, both applied to every change before it is
    rendered;
  * **key authentication only**: the agent never sends a password;
  * the **group**: the transaction runs with `sg vyattacfg`, so the files it writes belong to the
    `vyattacfg` group and not to the agent's own user.

**The trade-off, in one line.** The agent holds an admin login, because EdgeOS has no role that can
read the configuration and change it, and a half-privileged agent could do neither the drift check
nor the write path.

**UNPROVEN-ON-HARDWARE**: whether the router's own `access-group` blocks can narrow the agent's user
further. The captures of 2026-12-24 do not hold the router's `access-group` configuration, so the
exact set of commands an admin user can be limited to is not known.

### What the agent last wrote, and what that is for

The agent keeps two small files in its state directory (mode 0600; `agent/edgeos_record.py`), next to the pushes the
router reverted (`edgeos-reverted.json`):

| File | What it holds | Written | Used for |
|---|---|---|---|
| `edgeos-written.json` | the static routes the agent wrote, **as the router has them** (read back after a confirmed push) | after every confirmed push, and when the router already runs what the controller asks and there was no record | telling a change in the controller from a change by hand, deleting what the controller dropped, and owning static routes |
| `edgeos-pending.json` | the digest of a push that was sent and whose end the agent has not heard | **before** the transaction is sent; removed when the outcome is known | not sending the same push again after a lost connection or a restart |
| `edgeos-unapplied.json` | the controller's config that was given while the write path was off | on a dry run; removed when it is applied or replaced | applying it when the write path is turned on |

Delete a file and the agent behaves as it would with none: it trusts nothing in it and holds where it cannot tell
(below). They are state, not configuration: keep the state directory on a volume.

### Drift, replacement and removal

For each object the agent owns (today the static routes) the router has one of four things (`agent/edgeos_plan.py`):

| The router has | The push does |
|---|---|
| nothing | writes the object |
| what the controller asks for | nothing, and nothing is sent for it (a push with nothing left to send arms no revert) |
| what the agent last wrote, and the controller has changed it | **replaces** it: `delete` and `set` in one commit, so a condition the controller dropped is gone too |
| something else | **drift**: somebody changed it by hand, or the agent has no record of what it wrote. The push is held, with the reason, until the operator decides (`EDGEOS_OVERRIDE=1` writes the controller's value over it) |

An object of the agent's that the controller **no longer has is deleted** (a route removed in UniFi is removed on the
router), if the router still has what the agent wrote. One that was changed by hand is not deleted: it is drift. The
`delete` and the `set` of a replacement are one commit, so there is no moment with the object half done.

Nothing is deleted from a feature that was refused (its translation is empty, which says nothing about what the
controller wants), from a feature that is off, or from a section the controller's config does not have at all.

**Which static routes are the agent's.** A route has no description to put the tag in, so the record is what says: a
route is the agent's when the record has it. A route the router has and the record does not is the router's own: it is
not written over, replaced or deleted (the push says so, with the route), and the default route is never touched
(the lock-out guard refuses it, and it is not in the record). So the agent never adopts a route that was on the
router before it; to hand one over, delete it on the router and let the agent write it.

**Without a record** (the state directory was lost, or this is the first push after an upgrade) the agent cannot tell a
change in the controller from a change by hand, so any object that differs from what the controller asks holds the
push, and nothing is deleted that has no tag. A router that already runs what the controller asks is recorded as it is.

### A push whose answer was lost

The push is written down (`edgeos-pending.json`) before it is sent. A script that ends with a status of its own (a
refused `set`, an arm that failed, a refused commit) says it stopped before the commit, and the push is forgotten.
A connection that is lost or times out while the script runs, a status the script does not give, or a confirm that may
not have arrived, is **not** "nothing was committed": the push stays written down, `apply()` returns "broke off", and
no push is sent until the router has settled (the revert window, five minutes, and a margin). Then the router shows
which it was: if it runs what the controller asks, the push was applied; if not, it went back to its saved
configuration and the same commands are held, as after any reverted push (an agent that restarts in between finds the
file and does the same).

### A config given while the write path was off

With the write path off, `apply()` reports that nothing was sent and returns "applied" (there was nothing to apply),
and the controller does not send the config again. So the config is kept (`edgeos-unapplied.json`), and when the write
path is turned on the backend applies it by itself on its next tick, then again after a pause that doubles (5 to 60
minutes) if the push did not go through. A config the controller sends while the write path is on replaces it. A new adoption (or a controller that forgets the
device) drops it: it is the old controller's view, and its routes are not sent to the router after the new adoption.

### What `apply()` returns

`True` when the router runs what the controller asks for, or when the write path is off (nothing to do); `False` when a
feature that is on was refused (the rest is still pushed), when the push was held (drift, the router unreadable, a
push not yet settled, a reverted push), when the router refused it, or when it was not confirmed; and `None` when it
broke off and its outcome is not known. A refusal of a feature that is **off** (the management network check runs for
every config) is reported but does not make the push fail. `last_push` has the report: `changes`, `deletes`,
`unchanged`, `drift`, `refused` and `skipped`.

### The write allow-list

The allow-list in `agent/edgeos_access.py` is enforced on what is sent, at the one place that sends it
(`Applier.apply`): every line must be one command for the shell (no `;`, `|`, `$(`, backquote or newline outside
quotes) and a `set` or `delete` of a part of the configuration on the list: the static routes. Anything else (the login,
the WAN's address, a rule set's default action, the SSH service, every other part of the configuration) is refused and
nothing is sent, not even the precheck. A change that writes more adds its paths to the list.

## Running it

    DEVICE_BACKEND=edgeos
    DEVICE_MAC=<a UniFi OUI MAC derived from the router's serial>
    EDGEOS_HOST=198.18.1.1
    EDGEOS_USER=<an ssh key user on the router>
    EDGEOS_KEY=/state/edgeos_key

The key is a path to a private SSH key. **Key authentication only**: this backend never sends a password. The host
key is pinned on first use; `EDGEOS_REPIN=1` replaces the pinned key with whatever the router presents next, once,
and should be unset afterwards.

`EDGEOS_HOSTNAME` is the name the controller is told (the EdgeOS hostname is not in the captures, so it is set
rather than read), and `EDGEOS_FIRMWARE` the firmware version the controller is told.

The agent needs the router's SSH port reachable from where the agent runs. Nothing else: it reads, and it writes
only when the write path is armed.

**Every write flag is off by default**: `EDGEOS_APPLY=0`, `EDGEOS_OVERRIDE=0` and all eight `EDGEOS_FEATURE_*=0`.
The full settings table is in **[docs/deploy.md](deploy.md)** (generated from `agent/settings.py`), and a
ready-to-copy settings file is in **[examples/edgerouter.env](../examples/edgerouter.env)**. The staged order in
which to turn a feature on, with a verify command and a rollback for each, is in
**[docs/edgeos-rollout.md](edgeos-rollout.md)**.

## Prior art, and what was not copied

`amd989/unifi-gateway` (MIT) is the prior art for the emulation half. It was read, and credited in NOTICE. Its
inform payload layout is the reference for the field names above. Its code was not copied: this backend reads
EdgeOS's own output and builds the payload in the project's own style, and it adds the EdgeRouter's things that the
prior art has no answer for (VLAN networks from the interface names, DHCP leases from `show dhcp leases`, the load
average, and an honest "not available" where the prior art would have guessed).

## The honest state

**PROVEN-IN-LAB** (the agent's own tests, against the captured output of a real EdgeRouter Lite):

- the parsers and the inform payload, against the recorded output of the device (`tests/test_edgeos.py`, with the
  recorded transcripts in `tests/emulator/edgeos.py`);
- the command allow-list: every write is refused before it leaves the agent;
- the device stays adopted over the inform cycles, over a controller restart and over an agent restart
  (`tests/test_edgeos_controller.py`, `tests/replay.py`).

**Seen on real hardware:** the agent read the router over SSH and the router shows in a real UniFi Network 10.6.111
controller as a gateway (2026-12-30).

**UNPROVEN-ON-HARDWARE:**

- the controller's reaction to a UXG inform from a non-Ubiquiti device beyond what was seen, and the shape of the
  udapi document a real 10.6.x controller sends: the document used in the tests is the captured one, from a real
  UniFi OS gateway (`tests/fixtures/controller/udapi-net-cfg.json`);
- whether the controller shows three VLANs on one port the way it is expected to;
- the router's own VPN, routing-protocol and WAN-failover capability: absent from the captures, so unmeasured.

**PROVEN-IN-LAB, the write path** (against a recorded transcript and a fake SSH session; what ran on the router is in the next part): the translator
renders the EdgeOS command sets; the ownership model tells the agent's objects from the router's; the guard refuses
each of the four lock-out changes; the apply step builds the commit-confirm transaction, runs the three checks,
confirms only when they pass and leaves the save to the operator; the generated command sets parse back with the
router's own parser; the controller's udapi document is read into the shape the translator takes; a config that was
applied is not pushed again (`tests/test_edgeos_write.py`, `tests/test_edgeos_push.py`, `tests/test_edgeos_config.py`).

**PROVEN-ON-HARDWARE, the write path, static routes only (2027-01-01, an EdgeRouter Lite on EdgeOS v3.0.1, through the
agent's own code and then through the production container):**

- the revert: an unconfirmed commit was undone by the router's own reboot into its saved configuration (above);
- the dry run: the config the controller sent (`routes/static`, an empty list) against the real router with the feature
  on and `EDGEOS_APPLY` off gave no change, no deletion, no drift and nothing refused;
- a push of one route: armed, committed, the three checks passed, confirmed; the route was in the running configuration
  and in `show ip route`; the agent's record had it; no revert job was left. Removed by the agent when the controller
  dropped it;
- the same from the production container (a read-only root filesystem, uid 1000, its own key and host-key pins), and
  from a route made in a real UniFi Network 10.6.111 controller's own settings (`rest/routing`), which the running
  agent received as a `setparam` and pushed within a minute;
- a main and a backup hop of one network written in one commit; the backup dropped (only its hop went, the main
  stayed); the main's distance changed (a delete of the hop and a set of it in one commit); the last hop dropped (the
  route is deleted whole: EdgeOS refuses `delete ... next-hop H` when it leaves the route with no hop); two hops dropped
  together (one delete);
- the precheck: a push is refused while the router's saved configuration differs from its running one, with the
  deletion planned, and goes after the operator has saved;
- a transaction run with `sg vyattacfg` is accepted by a router whose configuration files belong to that group.

The save after a push is the operator's. `vyatta-save-config.pl` asks for a password of a user who is not root; where
that user may `sudo` without one, `sudo /opt/vyatta/sbin/vyatta-save-config.pl` does it over SSH, and the file's group
(`vyattacfg`) and mode (664) are put back afterwards. The agent never saves.

**UNPROVEN-ON-HARDWARE, the write path:** a connection lost in the middle of a real commit (the journal and the settle
are proven against a fake session); a route changed by hand on the router, and `EDGEOS_OVERRIDE`; that the router
accepts the commands of the features that are not written yet (they are not in this version); the router's
configuration history (`rollback N`, `/config/archive/`).

**NOT DONE:** the VyOS container check of the command sets' syntax (it needs Docker); the scratch-controller run of
`tests/test_edgeos_controller.py` (it needs Docker and a throwaway controller); the stages of
**[docs/edgeos-rollout.md](edgeos-rollout.md)** for the features that are not written yet.

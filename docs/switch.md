# On-switch agent (OpenWrt)

`dragoman-switch` runs on the switch itself, an OpenWrt switch, and presents it to a UniFi Network controller as a
UniFi switch: it informs, is adopted, reports its ports, and turns the controller's `system_cfg` into the switch's
own `/etc/config/network`. It is a separate program from the Python agent (`agent/`), written in Go so that one
static binary fits on the switch, and its source is `switch/`, its own Go module.

Target: OpenWrt main on `realtek/rtl930x` with DSA, 24 copper ports `lan1`-`lan24` (2.5G) and two SFP+ cages
`lan25`, `lan26`, built for the RTL9302D (MIPS 34Kc, big-endian, no FPU). It runs on an RTL9302D 24 x 2.5G switch
adopted by a UDM Pro (UniFi Network 11.2) since 2026-12-23; "Proven on hardware" and "Not proven", below, say what
has and has not been checked there.

## How it differs from the Python agent

| | Python agent (`agent/`) | On-switch agent (`switch/`) |
|---|---|---|
| Runs | in a container beside the controller | on the switch, started by procd |
| Talks to the switch | over SSH and RESTCONF (Catalyst) | locally: `uci`, `/proc`, `/sys` |
| Inform protocol | its own (`agent/inform.py`, `lifecycle.py`) | unifi-emu's `inform.Session` (MIT, `NOTICE`) |
| Translators | `agent/openwrt_*.py` | a port of them, `switch/internal/openwrt`, with the same output (both test against `switch/internal/openwrt/testdata/*.batch`), plus port isolation, IGMP snooping and MTU, which the Python ones lack |
| Adoption | over SSH (it runs an SSH server) or over inform | over inform only |
| Features | as `docs/cisco.md` | VLANs, port enable, forced speed, bridge STP, LLDP, port isolation, IGMP snooping, jumbo frames, broadcast storm control, port mirroring, egress rate limits, blocked clients, DHCP snooping, loop protection, voice VLAN over LLDP-MED, port names, Reset Stats |

## Installing

`switch/openwrt/README.md`: build the binary, add it and the two files in `switch/openwrt/etc/` to an OpenWrt
image (or copy them onto a running switch), fill in `/etc/config/dragoman`, enable the service. It logs to the
system log (`logread -e dragoman`).

## Settings

`/etc/config/dragoman`, section `config dragoman`. The agent checks the file at start and exits with code 78, one line
per problem; `dragoman-switch -check` checks it without starting.

| Option | Default | What |
|---|---|---|
| `inform_url` | required | `http://<controller IP>:8080/inform`. An IP address, not a name: the controller refuses a host name in the inform URL a device reports. Plain `http` only (informs are plain HTTP with an encrypted payload; the binary carries no TLS) |
| `mac` | required | the MAC the switch presents: its identity in the controller. A new MAC is a new device |
| `model`, `model_display` | `US24PRO`, `USW-Pro-24-PoE` | the UniFi model reported; it decides the faceplate the controller draws |
| `sysid` | not sent | the model's system id, decimal or `0x` hex |
| `version` | `8.0.8.17876` | the firmware version reported |
| `hostname` | the switch's host name | |
| `ip` | the switch's own address toward the controller | the address reported (see "Adoption") |
| `uplink` | `lan24` | the port toward the controller: reported as the uplink, and checked before every apply |
| `apply` | `0` | `0`: dry run, log the `uci batch` and change nothing. `1`: apply, with rollback |
| `rollback` | `90` | seconds (30-3600) an applied config has to let the agent reach the controller again |
| `allow_reboot` | `0` | `1` lets the controller's Restart reboot the switch |
| `lldp_transmit` | `1` | `0` stops the switch sending LLDP frames; neighbours are still heard and reported |
| `state_dir` | `/etc/dragoman` | where the state is kept (on flash: see "State") |

## Adoption

Inform only. The switch informs with the default key and the controller answers HTTP 404 and lists it as pending.
On Adopt, the controller's next answer is a `setparam` with the new key in `mgmt_cfg`; the agent takes it (only while
it still holds the default key: unifi-emu's rule, as `docs/protocol.md`, "Lifecycle") and informs with it from then
on. Forget in the controller sends `setdefault`: the agent goes back to the default key and pending, and leaves the
switch's network config as it is.

The controller adopts over SSH instead when the address a device reports is the one its informs come from
(`docs/protocol.md`, "Adoption"), and this agent has no SSH server to answer it: the switch's own SSH login refuses
the controller's factory login, and the controller marks the device as failed to adopt. Not tried with this agent.
If it happens, set `ip` to an address that is not the switch's (the lab controller adopted devices reporting an
unused address on its own subnet over inform), delete the device in the controller and adopt again. The controller
then shows that address for the switch.

## Config apply

Each `system_cfg` push is rendered by the translators (`docs/openwrt.md` has what is translated to what) into the
full desired state of the agent's sections, all named `unifi_*`, and compared with `uci show network`. The batch
holds only what differs: the sections to take over, the agent's sections the config no longer has, and each changed
section deleted and written whole. A section that is not there yet is not deleted first (`uci batch` would stop at
the error). If nothing differs the config is reported applied at once.

The controller's cfgversion is reported only once a config is applied (unifi-emu's `DeferCfgVersion` and
`MarkApplied`). Until then the controller shows the device as provisioning and sends the config again with every
answer; the agent acts on it once.

**Dry run** (`apply '0'`): each new config's batch is logged once, nothing is changed, and the cfgversion is not
reported, so the controller keeps showing the device as provisioning. If the switch already has the config, it is
reported applied. A config that would be refused with `apply '1'` is logged as such. After a restart the pending
config is logged again (or applied, if `apply` is now `1`).

**Apply** (`apply '1'`), in order:

1. Refuse the config if the management path would not survive it: `network.lan` must sit on `switch.<vid>`, the
   config must have VLAN `<vid>`, the uplink port must be in it (untagged or tagged) and must stay enabled. The agent
   never writes `network.lan` or any section outside its own and the takeover list.
2. Copy `/etc/config/network` into `state_dir/rollback.json`.
3. `uci batch` with the batch on stdin, then `uci commit network`. If either fails: `uci revert network` (and the
   copy written back after a failed commit), and the config is refused.
4. `/etc/init.d/network reload`, run in a session of its own (`setsid`) so it cannot take the agent with it; the agent
   waits for the script up to 60 s.
5. Probation: informs every 5 s. The first inform sent at least 10 s after the reload that the controller answers
   (HTTP 200, empty or with an answer sealed with the device's key, or 404) confirms the config: the copy is deleted
   and the cfgversion reported. If no such answer comes within `rollback` seconds, the copy is written back to
   `/etc/config/network`, `uci revert network` and the reload are run, and the config is logged as rolled back.

A refused or rolled-back config is not tried again until the controller sends another one or the agent restarts.
If the agent stops while a config is on probation (crash, power cut, a reload that killed it), it finds
`rollback.json` at the next start and gives the config a new `rollback` period from there.

**Drift.** Before each inform the agent compares the switch's network config with the config it last applied. If
its sections were changed behind its back, it logs which, and re-applies the config (the same steps, with
rollback), at most once every 10 minutes. Only with `apply '1'`.

### Takeover

On the first real apply the agent deletes the hand-made sections that would clash with its own, and only these:

| Section | Replaced by |
|---|---|
| `network.switch` (the bridge) | `unifi_switch` |
| `network.lan_vlan`, `network.trusted_vlan` (bridge VLANs on `switch`) | `unifi_vlan<id>` |
| `network.port_lan1` ... `network.port_lan26` (port devices) | `unifi_lan1` ... `unifi_lan26` |

A section clashes when it is a `device` with the name of one the agent writes (`switch`, `lan1`-`lan26`) or a
`bridge-vlan` on `switch`. One that clashes and is not in this list (`switch/internal/openwrt/plan.go`, `Takeover`)
makes the apply refuse, naming it; nothing is deleted. Sections that do not clash are never touched.

The `macaddr` of a replaced section is carried into the agent's section, and kept from there on later applies, so the
bridge and ports keep their MAC. `stp` is not carried: the controller's `switch.stp.status` decides it (STP off when
the controller has it off).

## What is reported

Read on every inform from `/proc` and `/sys`, without starting a process (one `uci -q show network` per inform), and
the MAC tables from netlink once a minute:

- per port: link (`carrier`), administratively up (`flags`: netifd takes a port down for `enabled '0'`), speed and
  duplex, the counters from `/proc/net/dev` (the rtl930x driver fills them from the switch's hardware counters:
  on the test switch `lan1` counted 32 MB received while the CPU port saw 44 KB), and the bridge's STP state
  (`brport/state`). `autoneg` is what the network config says for the port (`autoneg '0'` is off), not read back.
  Copper ports are `media 2P5GE`, `speed_caps 1048687`; SFP+ `SFP+`, `1048928`.
- each port's MAC table, from one `RTM_GETNEIGH` dump of family `AF_BRIDGE` (what `bridge fdb show` prints; the
  image has no `bridge` tool, so `dragoman-switch -fdb` prints it). That dump holds the switch chip's own table,
  through the DSA driver, with every address the chip learned, and the bridge's table, with the addresses the CPU
  saw. Each entry has its VLAN; `age` is the time since the last frame from the address when the bridge saw one,
  else 0; `uptime` is since the agent first saw the address on that port and VLAN (since its own start at most). The
  bridge's own addresses are left out. The dump is read once a minute, not on every inform: the realtek driver walks
  the chip's whole table once per port, about 2 s of kernel time on the RTL9302D.
- the LLDP neighbours heard on each port (LLDP, below), as `lldp_table`.
- the temperature of the kernel's first thermal zone (the RTL9302D's own sensor) as `has_temperature` and
  `general_temperature`, and `overheating` from 10 degrees C below that zone's critical trip point (105 on the
  RTL9302D, where the kernel shuts the system down); the agent claims `sys_error_caps` OVERHEATING (2).
- per SFP+ cage `sfp_found`, and for a module its vendor, part number, revision, serial and the first standard its ID
  page claims (`sfp_compliance`, such as `10GBASE-SR`; a direct-attach cable is `DAC`, as a USW Pro reports its
  own), read once a minute through the ethtool module EEPROM ioctl, what `ethtool -m` reads. A module's diagnostics
  (temperature, light levels) are not read, nor `sfp_rxfault`/`sfp_txfault`: the cages have no fault or loss pins.
- uptime, load, memory and CPU from `/proc`, the kernel release.

Not reported, because the switch has none or the agent cannot read them: PoE, fans, SFP diagnostics, port names.

## LLDP

The agent runs LLDP itself (`switch/internal/lldp`), with no daemon: one raw socket for EtherType 0x88cc on all
ports. The realtek DSA driver traps LLDP frames to the CPU on every port, so they reach it; the chip does not
forward them between ports.

- Heard: chassis ID, port ID, port description, system name and TTL of each neighbour, kept until its TTL runs out,
  a TTL-0 frame says it left, or the port loses its link; at most 8 per port. Reported as `lldp_table` entries with
  `chassis_id` (upper-case MAC), `local_port_idx`, `local_port_name`, `port_id`, `port_descr` and `is_wired`, the
  fields the Python agent sends; a neighbour whose chassis ID is not a MAC is left out. The controller draws the
  topology from them: an entry whose `chassis_id` is a known device's MAC places this switch under that device.
- Sent (with `lldp_transmit '1'`), every 30 s on each port with a link, TTL 120: what a UniFi switch sends, read from
  one (USW Flex 2.5G 5, 7.4.12): chassis ID (the configured `mac`), port ID and description `Port N`, system name
  (`hostname`), system description `<version>, <model>`, and the bridge capability. The two IEEE 802.3 TLVs a UniFi
  switch adds are not sent. On a clean stop it sends TTL 0 on each port.
- LLDP-MED (`feature_caps` LLDP_MED, 16), on ports with `switch.port.N.lldpmed.opmode=enabled`: once a neighbour on the
  port speaks LLDP-MED (a phone), our frames there carry the MED capabilities and, if the port has a voice VLAN
  (`switch.vlan.V.port.N.voice=enabled`) that it carries tagged, the voice policy: that VLAN, priority 5, DSCP 46. A new
  phone gets the frame at once instead of at the next 30 s round. `topology_notify` is ignored (an SNMP notification).

## What is claimed

Only what the translators do, removal included (`switch/internal/agent/payload.go`): `switch_caps.feature_caps` STP
and `vlan_caps` access and tagging (6). Port enable/disable and forced speed need no bit. `fw_caps` is unifi-emu's
placeholder bit, which nothing reads; no SSH, no firmware update, no debug terminal. LLDP needs no claim. Port
isolation (`feature_caps` PORT_ISOLATION, 4): `switch.port.N.isolation=enabled` becomes `isolate '1'` on the port's
device section, the bridge's isolated port, which reaches only ports that are not isolated (as UniFi's), enforced
by the realtek driver in the chip. The controller sends the key only for an isolated port; without it nothing is
written, and netifd clears the flag. No PoE, link aggregation, port security, 802.1X, ACLs or
layer 3.

IGMP snooping (`feature_caps` IGMP_SNOOPING, 256; the basic claim): see IGMP snooping, below. Jumbo frames
(`feature_caps` JUMBO, 524288): see MTU, below. Storm control (`feature_caps` STORM_CONTROL, 8, rates in packets per
second), egress rate limits (EGRESS_RATE_LIMIT, 32) and one mirror session (`max_mirror_sessions` 1): see Storm
control, mirroring and egress rate limits, below.

## Storm control, mirroring and egress rate limits

Neither is netifd config: the agent puts tc filters on the ports (`openwrt.TCRules`), each `skip_sw`, so a rule
exists only if the switch chip took it. It owns each port's `clsact` qdisc: on the ports whose rules change it deletes
the qdisc (and its filters) and adds the rules again; on its first pass after starting it clears every port. A port with
a rule the chip refused is tried again every 10 minutes. The
rules follow a config when it is applied (also when the network config itself is unchanged), are put back as they
were on a rollback, and are checked with the drift check. The image needs `tc-tiny`, `kmod-sched-core`,
`kmod-sched-flower` and `kmod-sched-act-police`.

- Mirroring: `switch.port.D.opmode=mirror` with `.mirror_port=S` is a `matchall` filter with a `mirred egress mirror
  dev D` action on both of S's hooks, so what S receives and sends is copied to D; D carries no VLAN while it mirrors.
  One session is claimed (the RTL930x has four mirror groups).
- Egress rate limit: `switch.port.N.egress_rate_limit_kbps=K` is a match-all `flower` filter with a `police rate
  Kkbit` action on N's egress hook, the chip's per-port egress bandwidth control (16 kbit/s steps; the burst is not
  used on egress). Claimed as EGRESS_RATE_LIMIT (32). The chip holds back the sender with pause frames as well as
  dropping: a PC sending at line rate through a 50 Mbit/s limit slowed to 49 Mbit/s.
- Storm control: `switch.port.N.stormctrl.status=enabled` with `.bcast=R` is a `flower dst_mac ff:ff:ff:ff:ff:ff`
  filter with a `police pkts_rate R pkts_burst B` action (B = R, at most 65535) on N's ingress, which the driver
  turns into the chip's per-port broadcast limiter. The driver offers no multicast or unknown-unicast limiter on the
  RTL930x: `.mcast` and `.ucast` are noted, not translated. Percentages (`type=level`) are not claimed. The chip
  cannot police broadcast on a port whose received frames it mirrors: the mirror wins, with a note.

## Blocked clients, DHCP snooping and loop protection

More `skip_sw` tc filters (`openwrt.GuardRules`), on the ingress of every port but the uplink: a drop there could cut the
switch off its controller. They use the packages named above.

- Blocked clients: a `flower src_mac <MAC>` drop per client and port, from the controller's list (`blocked_sta`, and the
  `block-sta` / `unblock-sta` commands, which arrive with the answer to the next inform, up to half a minute later). No claim is needed. The list is the whole site's, so at most
  32 are taken, with a note: each costs a rule on every port, of the chip's 2048.
- DHCP snooping (DHCP_SNOOPING, 128; `switch.dhcp_snoop.status=enabled`, UniFi's default): a drop of IPv4 UDP from port 67,
  what a DHCP server sends. Only a server behind the uplink is heard: with one on any other port, turn DHCP
  snooping off in the controller first. IPv6 and the controller's DHCP guarding (`switch.dhcp_guard.*`) are not covered.
- Loop protection (KEEPALIVE_LOOP_PROTECTION, 1048576; `switch.port.N.keepalive=enabled`; `switch/internal/loopguard`): a
  probe (EtherType 0x9000, to `cf:00:00:00:00:00`) leaves each such port with a link every 5 s, and a filter traps it to the
  CPU when one comes in. A port that gets back its own probe of this run is shut and reported as `error_disabled` with
  reason 1. It opens again on the controller's Re-enable, after 5 minutes, when loop protection is turned off, and
  when the agent stops. A probe that comes back on another port is a loop through two ports, which spanning tree
  handles. The uplink is never probed (a note), and a dry run probes nothing.

The chip refuses a filter that could match a broadcast on a port whose broadcasts it limits. On a port with storm control
the drops above therefore match only frames to a single station, with a note: broadcast and multicast frames of a blocked
client, and broadcast DHCP answers, still pass there.

## Not translated yet: link aggregation and flow control

Link aggregation (`switch.port.N.opmode=aggregate`, `.lag=K`; the controller sends it only with `feature_caps` LACP)
is not claimed. What is known from an RTL9302D, written by hand: a netifd `bonding` device (`policy '802.3ad'`) on
two ports as a bridge port is offloaded (the driver puts both ports in a hardware LAG), but moving ports from the
bridge into the bond takes `network restart`; a `reload` leaves the bond without members. The driver traps BPDUs,
LLDP and EAPOL to the CPU but configures no trap for LACP's slow-protocol address, so whether LACPDUs reach the
bonding driver is unknown. Before claiming it: an LACP partner on two links, a restart instead of a reload when bond
membership changes, the management check and the MAC tables seeing through the bond.

Flow control: the controller refused to turn it on for a device of this kind (`api.err.FlowControlChangeNotAllowed`
on the device's `flowctrl_enabled`), and no capability bit for it is known; its `system_cfg` key is unknown.

## Port names and Reset Stats

A port's name (`switch.port.N.name`, "Port N" when unnamed) becomes its netdev's alias (`ifalias`, shown by
`ip link`): UCI has no place for it. The agent sets the aliases with each applied config.

The controller's Reset Stats arrive as `{"cmd": "clear-counters", "port": N}` and `{"cmd": "clear-all-counters"}`.
Linux cannot clear the chip's counters, so the agent keeps the counters at the reset as a baseline per port
(`state_dir/counters.json`, so a restart of the agent keeps it) and reports the counters less it. A counter below its
baseline means the switch restarted: the baseline is dropped.

## MTU

UniFi's site setting Jumbo Frames arrives as `switch.jumboframes=enabled` or `disabled`, with `switch.mtu=9216`
either way. Enabled, every port's device section gets `mtu` = `switch.mtu`; disabled, `mtu '1500'`, so turning it
off puts the ports back; without the keys nothing is written. The realtek driver takes up to 12258 on a user port of
an RTL930x (a 12288-byte frame less the headers and the switch tag); a larger value is cut to that, with a note. The
kernel raises the CPU port's link (`eth0`) to the ports' MTU plus the 4-byte tag, and the bridge follows the ports;
the switch's own address (`switch.<vid>`) keeps 1500, so its own traffic is unchanged.

## IGMP snooping

The bridge snoops, and the realtek driver writes each group it learns into the chip's L2 table, so the chip sends a
known group only to its member ports. That needs a kernel whose driver registers the MDB callbacks for RTL93xx
(OpenWrt main from 8cf07bd664, 2026-12-22). Before it, the driver refused every group and the chip flooded all
multicast whatever the bridge knew; the agent cannot tell the two kernels apart, so check before relying on it:
with snooping on, `cat /sys/kernel/debug/realtek_otto_fdb/fdb` lists `L2_MULTICAST` entries.

From the controller's per-VLAN keys (`switch.vlan.N.igmp_*`, docs/protocol.md "Multicast"):

| Key | OpenWrt |
|---|---|
| any VLAN with `igmp_snooping=true` | the bridge: `igmp_snooping '1'`, `multicast_vlan_snooping '1'` (snooping per VLAN), `multicast_querier '0'`; every VLAN section gets `mcast_snooping` and `mcast_querier` (a VLAN without them would snoop by default) |
| the keys, but no snooping VLAN | `igmp_snooping '0'` |
| no keys (a controller that does not see the claim) | nothing written |
| `igmp_querier_status=true` | that VLAN's `mcast_querier '1'`; the bridge queries from 0.0.0.0 |
| `igmp_maxresponse`, `igmp_groupmembership` | `query_response_interval` and `query_interval` = (membership - response) / 2, robustness 2, in 1/100 s; one set for the bridge, the first snooping VLAN's (a note if another VLAN's differ) |

Noted, not translated: `igmp_supression=true` (the bridge forwards every report to router ports), `igmp_fastleave`
and `igmp_querier` (sent only with IGMP_SNOOPING_ADVANCED, not claimed), `igmp_mcrtrexpiretime` (the bridge's own
timer), and `switch.multicast.forward_unk_mcast_router_ports=true`: the bridge floods unknown multicast in a
snooping VLAN, as unknown-multicast flooding is per port, not per VLAN. Multicast router ports are not passed to the
driver, so the chip does not send known groups to them.

Without a querier on the network, hosts report a group only when they join: the chip then sends that group only to
members that reported since the switch learned it (until 260 s pass without a report), and a member that joined
earlier misses it. Run a querier on each snooping network (UniFi's IGMP setting, querier on this switch or another).

With snooping on, an IGMP or MLD frame is trapped to the CPU before the L2 lookup, so the bridge keeps hearing reports
for groups already in the chip.

## Commands

| From the controller | What happens |
|---|---|
| Restart (`reboot`) | `reboot` if `allow_reboot '1'`; otherwise logged and nothing done |
| Firmware upgrade | unifi-emu's pretended upgrade: nothing is downloaded or installed; the reported version becomes the one asked for (kept in `state.json`) and the reported uptime starts again. Not watched against a controller yet: whether this clears a pending or nightly upgrade |
| Forget (`setdefault`) | back to the default key, pending; the network config is left alone |
| Locate | logged as not supported; `locating` stays false |
| Block, Unblock (`block-sta`, `unblock-sta`) | the client's drop rules are added or removed (Blocked clients) |
| Re-enable (`port-recovery`) | a port shut by loop protection is opened |
| Power cycle, others | logged as not supported |

## State

`state_dir/state.json` (mode 0600) is unifi-emu's `SessionState`: the inform key, the inform URL, the reported
cfgversion, the applied and the pending config, the pretended firmware version. It is written through a temporary
file and a rename, and only when it changes (a key, a new config, an apply), not on every inform. A file that cannot
be read stops the agent rather than starting it unadopted; deleting it forgets the adoption. If `inform_url` in the
settings differs from the URL in the state, the state's wins (the controller may have moved the device) and the start
log says so.

`state_dir/rollback.json` exists only while a config is on probation.

## Inform

`POST` to the inform URL with `Content-Type: application/x-binary`, as AES-GCM with zlib (unifi-emu's
`EncodeGCM`), every interval the controller asks for (28 s until it says otherwise, 10 s while pending). A new
connection each time, 10 s to connect and 30 s for the whole exchange, no redirects followed. The payload is the
Session's: identity and lifecycle keys from unifi-emu (its `state` is 4 once adopted where real switches send 2; the
lab controller accepted 4, `docs/protocol.md`, "Adoption"), with the switch's readings over its fixed tables.

Answers are read with the key the inform was sent with and must be AES-GCM (`docs/protocol.md`, "Lifecycle"); an
answer over 2 MB or one that would decompress past 8 MB is refused. On an adopted key, an answer whose
`server_time_in_utc` is not newer than the last one taken is ignored as a replay; that mark is kept in memory only,
so a restart forgets it. After an inform that fails, the next waits 10 s, doubling to a minute.

The HTTP exchange is written out in `switch/internal/agent/transport.go` rather than taken from Go's `net/http`,
whose TLS and HTTP/2 code would add about 3 MB to the binary.

## Building and testing

From `switch/`, with Go 1.27:

    go vet ./... && go test ./...
    CGO_ENABLED=0 GOOS=linux GOARCH=mips GOMIPS=softfloat go build -trimpath -ldflags="-s -w" -o dragoman-switch ./cmd/dragoman-switch

The stripped binary is about 5 MB. CI runs the same (`.github/workflows/ci.yml`, job `switch`). The tests need no
switch: the agent's tests run it against a fake controller (unifi-emu's packet code on the other side) and a model of
`uci` (`switch/internal/ucisim`), the translators' tests are `tests/test_openwrt.py` ported case for case.

## Proven on hardware

On the RTL9302D switch above, OpenWrt main, adopted by a UDM Pro on UniFi Network 11.2, 2026-12-23:

- Adoption over inform: with `ip` set to an unused address on the management subnet the controller listed the switch
  as discovered via inform and adopted it without SSH. Deleting `ip` afterwards (the real address reported) changed
  nothing. Adopting with the real address was not tried (the controller is expected to try SSH, which fails).
- Dry run with the controller's default config, then the switch's ports set in the controller to match it: the
  batch was the takeover plus the same VLANs under the agent's names. With `apply '1'` the takeover (29 sections)
  went through `uci batch` as written, `network.lan` kept working, and the controller answered 36 s after the
  reload (the kernel STP's listening and learning took most of it), inside the 90 s rollback.
- LLDP, between the switch and the UniFi switch above it: each heard the other within a cycle. The controller then
  listed the upstream switch in this switch's `lldp_table` on its uplink port, gave it the uplink record (upstream
  device and port), and listed this switch in the upstream switch's table under its configured MAC. The TTL-0
  frames went out on stop (seen on the wire), but the UniFi switch kept the entry until the TTL ran out.
- Port isolation, ports 1 (a PC) and 24 (the uplink) isolated in the controller: the PC could not reach its gateway
  while both were isolated, and could again once only port 1 was; the switch's management stayed reachable
  throughout (the CPU port is not isolated). Turning isolation off removed the flag. A change to the uplink port's
  section re-adds it to the bridge, so its spanning tree waits again: about 40 s without management; a change to
  another port's section took about 9 s on that port alone.
- IGMP snooping with the patched driver (8cf07bd664): a group pinned to an empty port by a permanent MDB entry,
  2000 packets sent to it from another port: 2000 went out the uplink before, none after (only background traffic).
  The same group pinned to the uplink carried all 2000. A group a host joined was written to the chip on its port
  (the bridge's entry flagged offloaded), and deleting an entry took it out of the chip. A change to one VLAN's
  `mcast_snooping` took effect on `network reload`.
- MTU 9216 written on every port by hand (as the agent writes it) and reloaded: the ports and the bridge went to
  9216, `eth0` to 9220, the management interface stayed at 1500; removing the option put all back to 1500. Jumbo
  frames through the chip are not tested end to end (no two jumbo-capable hosts on the test switch).
- Blocked clients and DHCP snooping: a drop on UDP from a test port took 50 of 50 packets and none from the next port, and
  a drop on a PC's MAC took its frames. A client blocked in the controller had its rule in hardware on all 25 ports about a
  second after the agent heard of it, and lost it on Unblock; the uplink never had one. With the claims, the controller
  pushed the DHCP snooping and loop protection settings with its next config, applied with no lost management. The drop
  that leaves out broadcasts was taken beside a storm limit, in either order; the plain one was refused. No DHCP server
  was put behind a snooped port.
- Restart from the controller (`allow_reboot '1'`): the switch was back after 63 s with its rules in place.
- Temperature and SFP+: the controller showed 49 degrees C, and for a 3 m passive DAC in one cage its vendor, part,
  revision, serial and its compliance, the other cage empty.
- Storm control and mirroring, set in the controller: broadcast limited to 10 a second on a PC's port let 42 of 1000
  broadcasts through to the uplink (1011 without the limit); that port as the mirror destination of the uplink left
  its VLAN and sent about as many frames as the uplink carried (127 against 121 in 10 s); both rules in hardware,
  and gone again when the port was set back.
- Egress rate limit, port names and Reset Stats, through the controller: 50 Mbit/s on the uplink brought it from
  905 to 46 Mbit/s, the ports' aliases followed their names, and Reset Stats of the uplink brought its reported bytes
  from 274 MB to a few hundred kB.
- Drift repair: after an image install left the network config different from the applied config (the agent's MTU
  lines missing, and once IGMP options it no longer writes), the agent re-applied its own and the controller
  confirmed it.
- The rollback: the uplink port set in the controller to the management VLAN tagged and another one native, which
  the management check allows (the uplink is still in the management VLAN) while the upstream switch sends that
  VLAN untagged. The agent applied it, its informs failed, and 98 s after the reload (the 90 s rollback plus the
  5 s probation cadence) it wrote back the network config from before and reloaded; the controller answered 3 s
  later. The management address was unreachable for 98 s in all. Setting the port back in the controller then
  arrived as a new config the switch already had, reported applied without a reload.
- A later change (one port's native VLAN, and back) was applied and confirmed 11 s after the push with no lost
  pings to the management address: netifd changes the bridge VLANs without rebuilding the bridge.
- Spanning tree: with `stp_proto 'rstp'` netifd hands the bridge to ustpd (OpenWrt's RSTP daemon, package `ustp`)
  when it runs, and turns on the kernel's STP when it does not. A network restart took the management address away
  for 48 s under the kernel's STP and 17 s under ustpd (the rest is the bridge coming back and the 2.5G links
  renegotiating). ustpd detects edge ports by itself; it has no setting for the controller's per-port edge and BPDU
  guard, so those are not translated (`stp_caps` 0).
- MAC tables: the bridge's own table (`brforward`, the first way tried) holds only addresses the CPU saw, so most
  ports looked empty. The netlink dump adds the chip's table and listed every address on the test switch, each with
  its VLAN, matching the driver's debugfs `fdb`. The request must carry a whole `struct ndmsg`: Go's
  `syscall.NetlinkRIB` sends a one-byte header, which the kernel rejects with an error only `NLMSG_DONE` carries.
  The bridge marks its own entries with no flag (not `NTF_MASTER`), and its `ndm_used` is the last time the address
  was a destination: the age is `ndm_updated`.
- A settings change needs `/etc/init.d/dragoman restart`: `reload_config` did not restart the agent.
- At adoption the controller sent request 18, logged as not supported.

## Not proven

- Loop protection against a real loop on the switch: its trap is in the chip and passes frames to the CPU, and shutting,
  reporting and opening a port were tested on a Linux host with a looped port, but no port of the switch was looped.
- LLDP-MED with a phone.
- Forced speed through netifd on these ports, the SFP+ cages in particular, and what `autoneg '1'` does on a cage.
- Jumbo frames through the chip end to end (only the ports' MTU was checked).
- What the controller does with the pretended upgrade.

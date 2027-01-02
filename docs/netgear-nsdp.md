# Netgear ProSAFE Plus NSDP backend

> **Showing works on a GS108PEv2 and a GS116Ev2. Changing is a starting point.** It speaks Netgear's NSDP over UDP to ProSAFE Plus models: **GS108PEv2**
> (8 ports, 32 VLANs, XOR v1 password), **GS116Ev2** (16 ports, 100 VLANs, auth v2), and **JGS516PE**
> (expected to be firmware-identical to GS116Ev2, but untested on that model). Start in dry run
> (`NETGEAR_NSDP_APPLY=0`) and read the log before letting it change anything.

`DEVICE_BACKEND=netgear_nsdp` puts a Netgear ProSAFE Plus switch behind the controller. It has no API, SNMP or
command line on the GS108PEv2; NSDP is its management protocol on these models. Other models get a read-only
fallback: identity and port state are shown, but `read_config()` and writes are refused.

On a **GS110EMX** (firmware 1.0.2.8), cycling a copper port through 100 Mbit/s, 1, 2.5, 5 and 10 Gbit/s
gave link status records (0x0c00) with speed codes 4, 5, 7, 8 and 6 respectively. The 2.5 and 5 Gbit/s
records were captured on physical hardware and replayed against the decoder. No controller was involved
in this test. The GS110EMX uses the read-only fallback.

**Model compatibility:** GS116Ev2 is the hardware-tested 16-port model. Netgear distributes one
`JGS516PE_GS116Ev2` firmware image, and JGS516PE is the PoE sibling sharing that image and the same NSDP
profile (16 ports, 100 VLANs, auth-v2, Plus Utility gate, FDB TLV). The backend accepts the NSDP model string
`JGS516PE` with the same profile, but **support for JGS516PE is untested on JGS516PE hardware** and should be
validated there before relying on it.

## Models and profiles

| Model | Ports | Max VLANs | NSDP password | Plus Utility gate | Port admin (`0x9400`) | LAG state (`0x8800`) | FDB TLV `0x0015` |
|---|---:|---:|---|---|---|---|---|
| GS108PEv2 | 8 | 32 | XOR v1 (`0x0014 = 0x01`) | no | no | no | never queried |
| GS116Ev2 | 16 | 100 | auth-v2 (`0x0014 = 0x11`) | yes | yes | yes | optional patched firmware |
| JGS516PE | 16 | 100 | auth-v2 (same firmware) | yes | yes | yes | optional patched firmware; **untested hardware** |

The NSDP model string (`0x0001`) must match one of these profiles. Unknown models get
the read-only fallback. The GS108PEv2 has no web UI, API, SNMP or command line;
the NSDP protocol is the only management surface used on these switches.

## NSDP protocol notes

- Transport: UDP from the switch on port `63322`; the host binds source port
  `63321`. The tested models answer only requests whose UDP source port is
  `63321` (hardware-tested), so one agent per host/network namespace can run.
- Header: 32 bytes big-endian, version `1`, `op` `1` read request / `2` read
  reply / `3` write request / `4` write reply, `u16` result code, `u16` blamed
  TLV, host/switch MACs, `u16` sequence, signature `NSDP`. Sequence numbers must
  increase; repeated sequence numbers are ignored by the switch.
- TLVs: `u16 type`, `u16 length`, `value`; terminator `ffff 0000`. Reads used by
  the backend include `0x0001` model, `0x0004` MAC, `0x000c`-`0x000f` image
  versions/active image, `0x0014` auth flags, `0x0017` auth-v2 salt, `0x0c00`
  link/speed, `0x1000` counters, `0x2000` VLAN mode, `0x2800` VLAN membership,
  `0x3000` PVIDs, `0x6000` port count, `0x6400` max VLANs, `0x6800` IGMP,
  `0x7400` supported-TLV bitmap, `0x8800` LAGs, `0x9400` port admin, `0xf800`
  Plus Utility state.
- GS108PEv2 type-only quirk: empty values for tags `0x0009`, `0x000a`,
  `0x0010`, `0x0011`, `0x0012`, `0x0800`, `0x3c00`, `0x4000`, `0x4400`,
  `0x4800`, `0x8000`, `0x8400`, `0x8800`, `0x8c00` are emitted as a bare
  2-byte tag with no length field. `parse_tlvs()` handles this when the profile
  sets `type_only_empty_tags`. GS116Ev2/JGS516PE use ordinary zero-length TLVs.
- Read batches must contain only tags supported by the detected model: one
  unsupported tag fails the whole request with `0x0300`. The `0x7400` bitmap is
  diagnostic and is never used as a write-security gate.
- Passwords: GS108PEv2 uses legacy XOR v1 (`0x000a`, key `NtgrSmartSwitchRock`);
  GS116Ev2/JGS516PE use auth-v2: read a fresh 4-byte salt (`0x0017`), then put
  the 8-byte token (`0x001a`) first in every write request. The firmware caches
  the expected token of the most recent `0x0017` read. Three wrong tokens start
  a lockout timer.
- Important result codes: `0x0300` TLV not supported; `0x0400`/`0x0500`
  length/value error; `0x0600` write without leading `0x001a`; `0x0700`
  password mismatch (GS108PEv2); `0x0d00` wrong auth-v2 token; `0x0e00` auth
  lockout; `0x0f00` Plus Utility disabled / non-discovery reads blocked.
- Every write is confirmed by a fresh readback, including the exact VLAN set
  (so an obsolete empty VLAN the switch failed to delete is not reported as
  success), and rolled back to the previous raw state on mismatch. There is no
  save step: writes persist immediately.
- Reading the write path is deliberately limited: the backend only writes
  `0x2800` (VLAN membership/create), `0x2c00` (delete VLAN), `0x3000` (PVID)
  and `0x9400` (port admin on GS116Ev2/JGS516PE). It never sends VLAN mode,
  reboot, factory reset, firmware upgrade, password, IP/DHCP, speed/duplex or
  arbitrary register writes.

## Optional firmware patch for MAC-table support

Stock firmware does not expose the FDB/MAC table on any network surface.
The separate repository
[zerog2k/gs116ev2-fdb-patch](https://github.com/zerog2k/gs116ev2-fdb-patch)
contains optional firmware-patching tooling for the shared
`JGS516PE_GS116Ev2` V2.6.0.50 image. It adds a read-only NSDP TLV `0x0015`
that pages out raw FDB entries as compact records (`iftype`, `ifid`, `vid`,
`mac[6]`), authenticated with a fresh auth-v2 token per page. Its
`2.6.0.50p2` patched image is MIT-licensed tooling; it does **not** include or
redistribute Netgear firmware and requires the user to download the official
Netgear image locally. The backend queries `0x0015` only on GS116Ev2/JGS516PE;
on stock firmware the switch answers TLV unsupported (`0x0300`) once per agent
run, the backend remembers it and does not ask again, leaving `mac_table` empty
without failing the inform. Once a table has been read in a run, the same answer
is a failed read and the backend asks again at the next reading. All pages of one FDB read share 30 seconds; a table
that takes longer counts as a failed read. If a supported FDB read later fails
(for example an authentication failure), the last good table is kept for up to
180 seconds of failed reads and then cleared with a log line. JGS516PE is expected to
be firmware-identical but is **untested on JGS516PE hardware**.

## Preparing the switch

All three models must be in **802.1Q Advanced VLAN mode (mode 4, TLV `0x2000`)** before dragoman will read or
change VLANs. The backend requires mode 4, refuses other modes (`0` disabled, `1`/`2` port-based, `3` 802.1Q
Basic), and never writes the VLAN mode because changing it resets all VLAN membership on these switches.

- **GS108PEv2:** the stock mode is `0` (VLAN disabled), and it has no web UI. Set its VLAN mode to **802.1Q
  Advanced** (mode 4) with the Windows ProSAFE Plus Utility (or another NSDP tool) before starting the agent.
  The GS108PEv2 has no Plus Utility setting/gate; NSDP reads always work.
- **GS116Ev2 / JGS516PE:** in the switch's web UI set **Switch Management Mode** to **“Web browser and Plus Utility”**
  (not “Web browser only”). The backend checks this and refuses with an enable-Plus-Utility error when NSDP
  management is disabled. Also set its VLAN mode to **802.1Q Advanced** (mode 4). You do not need to keep the
  Windows ProSAFE Plus Utility running — the switch setting alone enables NSDP management — and must not run
  the Windows utility on the same host/namespace as the agent because it binds UDP 63321. The backend never
  changes the management mode or Plus Utility setting. JGS516PE is expected to behave the same way but has not
  been tested on hardware.

Then configure the agent, as in `examples/netgear_nsdp.env`, with `NETGEAR_NSDP_PW` in a secrets file.
`NETGEAR_NSDP_PW` must be ASCII and at most 19 characters (the firmware's 20-byte password field). If you
configure the synthetic LLDP neighbour, set `NETGEAR_NSDP_UPLINK_CHASSIS_MAC` and `NETGEAR_NSDP_UPLINK_PORT_ID`
together; setting only one is a configuration error.

- Use `NETGEAR_NSDP_CLIENT_PORT` (default 63321) and `NETGEAR_NSDP_PORT` (default 63322). The agent binds local
  UDP 63321 and sends to the switch's UDP 63322. Do not set `SO_REUSEADDR`: one agent per host/network namespace
  binds that port, and a second one fails at bind instead of stealing replies. **Both GS108PEv2 and GS116Ev2 answer only requests whose UDP source port is 63321**
  (hardware gate 5): a read from UDP 63331, even with the discovered switch MAC,
  got no reply on either 63331 or 63321; JGS516PE is expected to behave the same
  but is untested. `NETGEAR_NSDP_CLIENT_PORT` stays configurable,
  but leave it 63321 for these models. Do not run the Windows ProSAFE Plus Utility on the same host/namespace as
  the agent.

## Safety and the management network

**NSDP is plaintext UDP with unauthenticated reads, no encryption, integrity or session protection, and the
switch does not isolate NSDP by VLAN** (confirmed on hardware): a host on any port can discover the switch and
read its TLVs. The optional patched-GS116Ev2 FDB TLV `0x0015` is the exception: it validates an auth-v2 token
per page. Unauthenticated reads expose model, MAC, serial, IP config, firmware, VLAN topology, PVIDs, six
counters per port and more.

Nothing proves who sent a reply either. A host that can send UDP to the agent with the switch's address as source
can make a reading fail or show wrong values while it keeps sending. What one such reply can do for good is
limited: only the answer to a request that carried the password or a token (a write, or a page of the patched FDB
read) can block writes until the agent restarts, and the agent takes the switch's MAC, which goes into every token,
once from its identity read. A forged salt has the same effect as a forged refusal, because the switch then refuses
the token made from it. A forged "not supported" ends the FDB read until the agent restarts only before a first
table was read.

Run the switch management traffic and the dragoman agent on a **dedicated management VLAN**, and treat that VLAN
as protection for the agent's own traffic rather than as an NSDP access-control boundary:

- Connect only trusted management hosts to the management VLAN (the dragoman agent and admin workstation), and
  physically protect its ports; keep untrusted/guest/Wi-Fi clients off it.
- The management VLAN is a trust boundary for the agent's **credential-bearing write traffic** and for other
  management services (the GS116Ev2 web UI and controller/adoption SSH). It does **not** stop a host on another
  port or VLAN from reading the switch over NSDP, or writing if it has the password; treat every switch port as
  part of the NSDP management plane.
- Do not route NSDP between VLANs. At L3 gateways/firewalls, block UDP 63322 to the switches from every host
  except the dragoman agent.
- Change the factory password (`password`) to a strong, unique, non-reused one. The credential is only weakly
  obfuscated on the wire: GS108PEv2 XORs it with a fixed public key, so one captured write reveals it; GS116Ev2
  sends an 8-byte auth-v2 token derived from the password, switch MAC and a fresh 4-byte salt. Each token byte is
  an XOR of password, MAC and salt bytes, so one captured salt with its token is as good as the password: it gives
  the token for any later salt, until the password changes. That was worked out from the token scheme and run
  against the test suite's simulated switch, not against hardware. The agent sends a token with every write, once
  at each start for the FDB read, and on patched firmware with every page of the FDB read, about every 30 seconds.
  Three wrong tokens trigger a lockout.
- The GS116Ev2/JGS516PE firmware accepts a lone DHCP-mode write (`0x000b`) without auth; any L2-reachable client can move
  the switch's address that way. The backend never sends it. Enable Plus Utility only while NSDP management is
  needed, keep TFTP disabled, and protect physical/serial console access, which bypasses NSDP security.
- Anyone who can inspect the container environment or the secrets env file can read `NETGEAR_NSDP_PW`; protect
  the Docker socket and keep the secrets file mode `0600`.

The backend refuses any config that would:

- write when the uplink (`NETGEAR_NSDP_UPLINK`) has no link, or before its link state has been read; the link state is re-read before every push;
- disable the uplink (`NETGEAR_NSDP_UPLINK`) or change its untagged VLAN;
- make the uplink lose a tagged VLAN it currently carries (removed from the VLAN or made untagged), since that may
  be the management VLAN; if the agent does not need it, take it off that port on the switch yourself;
- change an uplink that UniFi cannot express: its PVID is a VLAN it carries tagged or not at all, or it is untagged in a
  second VLAN. Change that on the switch first;
- change a port in `NETGEAR_NSDP_PROTECT`;
- give a port no untagged VLAN (`native=None`);
- leave VLAN 1 with no member ports, or empty/delete VLAN 1 (the backend never does either);
- delete a VLAN used by IGMP snooping;
- exceed the switch's live VLAN limit (`0x6400`: 32 on GS108PEv2, 100 on GS116Ev2);
- write while an authentication failure (`0x0700`, `0x0d00` or `0x0e00`) has blocked writes since a previous
  push: fix `NETGEAR_NSDP_PW` and restart the agent;
- write when the switch reports an unsupported password scheme (for example auth-v1/hash4 `0x08`): reads still
  work, writes stay disabled;
- write on a GS116Ev2 with an active LAG group (the agent does not manage LAG; disable it on the switch first).

Never written by the backend: VLAN mode (`0x2000`), reboot, factory reset, firmware upgrade, password, IP, DHCP,
port speed/duplex, or any TLV besides the write allowlist below. Unsupported write groups can be silently ignored
by the firmware, so every write is confirmed by a fresh readback and rolled back to the pre-change raw state on
mismatch.

### What it changes

| UniFi | NSDP |
|---|---|
| native VLAN | PVID (`0x3000`, `[port][vid]`), with untagged membership in `0x2800` |
| tagged VLANs | tagged membership in `0x2800` (`[vid][member bitmap][tagged bitmap]`, MSB-first) |
| VLANs that exist | created on `0x2800`; a controller VLAN no port references is created empty (`0x2800 [vid][0][0]`), then emptied and deleted with `0x2c00` when no longer wanted; VLAN 1 is never emptied or deleted |
| port disabled (GS116Ev2 only) | port admin `0x9400` (`[port][speed][flow]`): `0` disables, enabling keeps a non-zero speed code or uses Auto (`1`), and the flow byte is preserved; GS108PEv2 has no NSDP write path, so `fit()` leaves ports enabled with a note |

Membership is widened before PVIDs move, then narrowed, then obsolete VLANs are deleted. Each request is one
op=3 NSDP write with the credential TLV first (`0x000a` XOR v1 on GS108PEv2; `0x001a` auth-v2 token from a fresh
`0x0017` salt before every write on GS116Ev2) and, if possible, one config TLV. There is no save step: writes are
expected to persist immediately (verified by reboot tests on both GS116Ev2 and GS108PEv2). Port names, spanning tree, edge/BPDU
guard, LACP, IGMP snooping management, QoS, mirroring, loop protection, PoE, port speed/duplex/flow control, MAC
table, LLDP and uptime are not translated. Router ports without an untagged VLAN and unusual switch states (for
example extra untagged memberships) are reported in each port's `odd` note.

`fit()` also forces `enabled=True` on models with no port-admin write (GS108PEv2 and unknown models), strips port
names, and neutralizes edge/BPDU guard/STP/LAG/loop/priority/IGMP fields.

### Container networking

All three ways to run the agent container work; choose by topology:

- **macvlan or ipvlan on the management VLAN** (recommended for several containers): each container gets its
  own management-VLAN IP and can bind UDP 63321 in its own namespace, with unicast and broadcast NSDP. The
  parent interface must be on the management VLAN (e.g. a VLAN subinterface on a trunked NIC). macvlan does not
  work on Wi-Fi, host↔macvlan traffic is isolated without a shim, and macvlan bypasses the host firewall. Use
  the usual `sysctls: net.ipv4.ip_unprivileged_port_start: "0"` when the agent listens on port 22 inside the
  container. ipvlan L2 carries broadcast; ipvlan L3 does not.
- **bridge network with a published UDP port:** works for unicast requests to an explicit `NETGEAR_NSDP_HOST`
  only while the switch sees UDP source port 63321 (see above). A container bound to 63321 sends from 63321;
  publish the same port to it (`-p <host-ip>:63321:63321/udp`). Publishing a different host port onto 63321 is
  not expected to work, and several containers on one host cannot each use a distinct client port on these
  models because the switch answers only source port 63321. Broadcast discovery stays inside the Docker bridge
  and does not reach the LAN, so set `NETGEAR_NSDP_HOST` explicitly. Keep the device SSH port (`DEVICE_SSH_PORT`)
  published as in `docs/deploy.md` for adoption; this bridge path was not exercised in Docker on the lab
  switches—the hardware finding is the source-port requirement above.
- **`network_mode: host` (Linux only):** simplest for NSDP: the container shares the host's management-VLAN
  interface and can send broadcast discovery with no extra capabilities. Only one container on the host can bind
  UDP 63321, and port 22 is the host's own (the docs advise against host mode for that reason); use it only if
  the container can own port 22 or the host sshd is moved.

NSDP needs no `NET_ADMIN` or privileged container; it is an ordinary UDP socket. Protect the secrets env file
(mode 0600) and the Docker socket: anyone who can `docker inspect` sees `NETGEAR_NSDP_PW`.

## Prior art and references

No third-party source code is copied into dragoman; NSDP prior-art projects were read for protocol
documentation and comparison. The backend was built from live read-only captures of GS108PEv2 V1.00.12 and
GS116Ev2 V2.6.0.50 and from static analysis of their firmware and ProSAFE Plus Utility 2.7.8; those private
capture and analysis artifacts are not distributed in this repository.

### Vendor firmware, utility and documentation

- NETGEAR GS108PEv2 firmware V1.00.12:
  - https://kb.netgear.com/23768/GS108PEv2-Firmware-Version-1-00-12
  - https://kb.netgear.com/20015/GS108PEv2-Firmware-Version-1-00-06
  - https://kb.netgear.com/23573/GS108PEv2-Firmware-Version-1-00-11
- NETGEAR GS116Ev2/JGS516PE firmware V2.6.0.50:
  https://kb.netgear.com/000066399/JGS516PE-GS116Ev2-Firmware-Version-2-6-0-50
- NETGEAR ProSAFE Plus Utility 2.7.8 (`NsdpManager.exe`, `NetGear.swf`, `UAPI.wsdl`,
  `ErrorCodeDesc.xml`, `en.ini`)
- NETGEAR ProSAFE Plus Configuration Utility User Manual:
  https://www.downloads.netgear.com/files/GDC/PCU/ProSAFE_Plus_Utility_UM_EN.pdf
- ProSAFE Gigabit Plus Switches datasheets:
  - https://www.netgear.com/fr/images/switches-prosafe-plus65-79560.pdf
  - https://images-eu.ssl-images-amazon.com/images/I/51YqCfG8E2S.pdf
  - https://www.netgear.jp/download/datasheet/GS108PE_DS_30Sept1018-10878.pdf
  - https://www.2compute.net/product-info3/netg/pdf/2/gs108pe-300eus.pdf
  - https://www.netgear.com/images/datasheet/switches/gigabit_ethernet_smart_managed_plus_switches_ds.pdf
- GS108PE(v2) installation guides:
  - https://www.downloads.netgear.com/files/GDC/GS108PEV2/GS108PE_IG_PR_29Apr13.pdf
  - https://www.downloads.netgear.com/files/GDC/GS108PEV1/GS108PE_IGprt_21Sept2012.pdf
  - https://www.manualslib.com/manual/1397974/Netgear-Gs108pe.html
- NETGEAR KB pages:
  - https://kb.netgear.com/22196/GS105E-Firmware-Version-1-02-02
  - https://kb.netgear.com/22197/GS108E-Firmware-Version-1-00-10
  - https://kb.netgear.com/23769/GS108Ev2-Firmware-Version-1-00-12
  - https://kb.netgear.com/000037849/
  - https://kb.netgear.com/000038443/Security-Advisory-for-Insecure-SOAP-Access-in-ProSAFE-Plus-Configuration-Utility-PSV-2017-1997
- NETGEAR community threads:
  - https://community.netgear.com/discussions/business-smart-plus-click-switches/gs108pev2-no-web-gui--ip-scanner-cant-see-netgear-config-utility-ok-is-this-norm/1063799
  - https://community.netgear.com/discussions/business-smart-plus-click-switches/webinterface-gs108pe-v2/2226908
  - https://community.netgear.com/discussions/business-smart-plus-click-switches/spanning-tree-protocole-gs108pe/2183583
- Sibling firmware samples compared in prior-art work: GS108Ev3/GS108PEv3 V2.06.24EN,
  GS105Ev2 V1.6.0.25, GS105E v1 V1.02.04.

### Protocol, security research and technical references

- Wikipedia, Netgear Switch Discovery Protocol:
  https://en.wikipedia.org/wiki/Netgear_Switch_Discovery_Protocol
- NCC Group, "Multiple vulnerabilities in NETGEAR ProSAFE Plus JGS516PE/GS116Ev2 switches"
  (CVE-2020-35231, CVE-2020-35221, CVE-2020-35220 and related):
  https://www.nccgroup.com/research/technical-advisory-multiple-vulnerabilities-in-netgear-prosafe-plus-jgs516pe-gs116ev2-switches/
- NETGEAR security advisory, "Multiple Vulnerabilities on Some ProSAFE Plus Switches":
  https://kb.netgear.com/000062993/Security-Advisory-for-Multiple-Vulnerabilities-on-Some-ProSAFE-Plus-Switches
- Gynvael Coldwind, "Demon's Cries" (CVE-2021-40866, NSDP `sccd` on newer switches):
  https://gynvael.coldwind.pl/?lang=en&id=740
- n621.de, "VLANs (and more shenanigans) on the Netgear GS108 'dumb' switch":
  https://blog.n621.de/2019/04/vlans-on-the-netgear-gs108-switch
- TechInfoDepot:
  - https://techinfodepot.shoutwiki.com/wiki/Netgear_GS108_v4
  - https://techinfodepot.shoutwiki.com/wiki/Netgear_JGS516PE
  - https://techinfodepot.shoutwiki.com/wiki/Netgear_GS108Tv2
- mandie.net, "Deploying deskphones for Lync: you want this switch?":
  https://mandie.net/2014/09/09/deploying-deskphones-for-lync-you-want-this-switch/
- Full Disclosure, "Netgear GS105Ev2 multiple vulnerabilities" (Benedikt Westermann, 2016):
  https://seclists.org/fulldisclosure/2016/Jan/77
- Netgear CVE references mentioned in prior art: CVE-2017-18862, CVE-2019-20699.

### Open-source NSDP prior art

- assimilat/nsdp-manager — https://github.com/assimilat/nsdp-manager (`docs/PROTOCOL.md`,
  `docs/FIRMWARE.md`, `docs/LACP.md`, `internal/nsdp/auth.go`, `tags.go`, `types.go`, `sim.go`)
- 462eng/nsdptool — https://github.com/462eng/nsdptool (`src/nsdp.h`, `src/main.c`)
- dewi-ny-je/ProSafeLinux-modernised — https://github.com/dewi-ny-je/ProSafeLinux-modernised
  (upstream: https://github.com/tabacha/ProSafeLinux)
- b1tninja/gs105ev2 — https://github.com/b1tninja/gs105ev2 (`docs/NSDP-PROTOCOL.md`, `src/nsdp.py`)
- CursedHardware/go-nsdp — https://github.com/CursedHardware/go-nsdp (`docs/protocol-design.md`,
  `tags.go`, `types.go`, `constants.go`)
- yaamai/go-nsdp — https://github.com/yaamai/go-nsdp
- Netquor/netgear — https://github.com/Netquor/netgear (`go/docs/nsdp.md`,
  `research/plus-ui/plus-utility-notes.md`)
- mithro/python-netgear-switch-library — https://github.com/mithro/python-netgear-switch-library
- Alkorin/ngadmin — https://github.com/Alkorin/ngadmin
- nccgroup/nsdp-discover — https://github.com/nccgroup/nsdp-discover
- Wireshark NSDP dissectors:
  - https://github.com/kamiraux/wireshark-nsdp
  - https://github.com/kvishnivetsky/wireshark-dissector-nsdp
  - ProSafeLinux `wireshark/nsdp.lua`
- AlbanBedel/libnsdp — https://github.com/AlbanBedel/libnsdp
- bengal/nsdpc — https://github.com/bengal/nsdpc
- jue89/node-netgear-nsdp — https://github.com/jue89/node-netgear-nsdp
- hdecarne-github/nsdp-telegraf-plugin — https://github.com/hdecarne-github/nsdp-telegraf-plugin
  (upstreamed as Telegraf `inputs.nsdp`, ≥ v1.34.0)
- foxey/py-netgear-plus — https://github.com/foxey/py-netgear-plus
- ckarrie/ha-netgear-plus; jfrancis42/netgear-tool — https://github.com/jfrancis42/netgear-tool;
  brianegge/homeassistant-netgear-poe — https://github.com/brianegge/homeassistant-netgear-poe
- cprima-homelab/netgear-switch-inventory — https://github.com/cprima-homelab/netgear-switch-inventory
- PotatoMania/prosafe-vlan-manager — https://github.com/PotatoMania/prosafe-vlan-manager
- LinNetx (SourceForge) — historical NSDP utility cited by prior art.

### Companion firmware-patching repository

The optional GS116Ev2/JGS516PE FDB TLV `0x0015` firmware patch, its build/verification tooling and
recovery notes are in [zerog2k/gs116ev2-fdb-patch](https://github.com/zerog2k/gs116ev2-fdb-patch).
That repository does not redistribute Netgear firmware; it downloads the official image locally and
patches it. The patch is optional and this backend keeps working on stock firmware with an empty
`mac_table`.

## Proven, and not

Hardware validation on 2026-12-25, with both lab switches (GS108PEv2 and GS116Ev2) already in 802.1Q Advanced mode 4:

- **GS108PEv2 (V1.00.12):** identity/profile/limits (32 VLANs, auth XOR v1), port table and counters, batched
  `[0x0c00, 0x1000]`, and the mode-0 `read_config()` refusal all read live. After 802.1Q Advanced was enabled,
  read_config produced 4-byte `0x2800` records. The backend's real `push()` added VLAN 123 with port 1 untagged,
  moved its PVID, narrowed VLAN 1, read back and confirmed; restoring removed it (empty `0x2800`, then `0x2c00`)
  and matched the backed-up state. A mid-push write timeout injected in the agent made confirmation fail and
  the backend roll the switch back to the exact previous state (return `False`). Empty VLAN creation via
  `0x2800 [vid][0][0]` and deletion via `0x2c00` both worked. XOR v1 writes were accepted; a write with no
  credential and a wrong password both returned `0x0700` (auth enforced), and a correct write worked afterwards.
  An empty VLAN survived a reboot (`0x0013` from the test script only).
- **GS116Ev2 (V2.6.0.50, Plus Utility enabled; JGS516PE expected identical but untested):** identity/profile/limits (100 VLANs, auth v2), port table and
  counters, batched reads, read_config (6 VLAN records, 16 PVIDs, all LAG groups disabled, `0x9400` all Auto),
  and the odd extra-untagged-membership note all read live. Auth-v2 writes were accepted; one wrong token
  returned `0x0d00`, and a correct token succeeded immediately afterwards. Empty VLAN creation, membership,
  PVID move, narrowing, emptying, deletion and exact state restore worked through the same client writes.
  `0x9400` disable/enable of spare port 2 read back as `(0,0)` then `(1,0)` with the flow byte preserved (port 2
  had no link before or after, so no physical link change was observed). An empty VLAN survived a reboot.
- **Both:** no live save step is needed; writes persist through a reboot. Every test state was restored to its
  backup afterwards.

Not proven or not supported:

- **Source-port gate 5 failed:** only UDP source port 63321 is answered on both tested models; multi-container bridge
  mode with distinct client ports cannot work (see container networking above).
- **CRC counter position:** `0x1000` is mapped to `rx_errors = c[5]` (NCC/prior art), but no CRC errors could be
  induced on the lab switches to compare `c[5]` against `c[2]` and HTTP; all live error counters were 0.
- **GS116Ev2 backend `push()` live (2026-12-27):** ran on spare port 7 while ports 1, 4, 5, 6, 9, 13 and 16
  were linked. The backend created VLAN 123, put port 7 untagged in it, moved port 7's PVID to 123, read back
  and confirmed (`push result: True`), then restored the original config (`restore result: True`); the final
  VLANs, PVIDs, admin tuples, LAGs and IGMP VLAN matched the pre-test snapshot exactly. Fake-responder tests also
  cover rollback and forced-speed restoration.
- **GS108PEv2** cannot disable ports over NSDP (no write path); `fit()` forces enabled with a note.
- **MAC addresses, clients, LLDP neighbours and uptime in UniFi:** stock GS108PEv2, GS116Ev2 and JGS516PE firmware
  expose no MAC/FDB table, LLDP or uptime over NSDP, and the GS116Ev2/JGS516PE HTTP pages do not expose the MAC table
  either. With the optional firmware patch described above, GS116Ev2/JGS516PE exposes the raw FDB through TLV
  `0x0015`; the backend pages it, attaches iftype 1 entries to port `ifid` (1-based, as protocol v1 returns it) as
  `{"mac", "vlan", "static": False, "age": 0}`, skips ifid 0 and out-of-range ids, and skips trunk entries rather
  than guessing a member port. Stock firmware answers TLV unsupported (`0x0300`) once per agent run, leaving
  `mac_table` empty without failing the inform and without asking again. A last-good MAC table is kept during
  failed reads for up to 180 seconds, then cleared and logged once. GS108PEv2 rows always have an empty
  `mac_table`. LLDP neighbour data is only the optional synthetic uplink
  entry described below; link/speed, byte counters and traffic rates still work.
- **Topology view:** UniFi places a switch in its topology from the inform's `lldp_table`: an entry whose
  `chassis_id` is a known device's MAC puts this switch under that device on the remote `port_id`. The GS116Ev2/JGS516PE
  have no LLDP data over NSDP, so by default `lldp_table` is empty and the switch appears unattached. To report a
  synthetic uplink neighbour, set `NETGEAR_NSDP_UPLINK_CHASSIS_MAC` to the upstream device's MAC and
  `NETGEAR_NSDP_UPLINK_PORT_ID` to its port id (for a UniFi switch, e.g. `Port 2`); they must be set together. The
  backend then reports one wired LLDP entry on `NETGEAR_NSDP_UPLINK` while that port has a link; if neither
  setting is set, no topology entry is reported.
- **Firmware-update badge:** because the agent impersonates a UniFi model, the controller may offer a firmware
  update when its reported `DEVICE_VERSION` (default `8.0.8.17876`) is older than the controller's catalog for
  that model, even though dragoman does not claim firmware updates and never writes Netgear firmware. Set
  `DEVICE_VERSION` to the offered version to hide the badge, or start the update in UniFi: the agent then reports
  that version (see `docs/protocol.md`). Neither changes the Netgear switch firmware.
- Not translated or claimed: port names, spanning tree, edge/BPDU guard, LACP, IGMP snooping management, QoS,
  mirroring, loop protection, PoE, port speed/duplex/flow control, resetting counters, restarting the switch,
  MAC table (except the optional patched-GS116Ev2/JGS516PE TLV `0x0015` read), LLDP and uptime. Unknown models stay
  read-only (identity and port state only).

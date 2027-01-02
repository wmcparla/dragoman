# Deploying the agent

One container per switch. Each container is one UniFi device to the controller: its own `DEVICE_MAC`, its own state
volume, its own address for the adoption SSH login. The image is built from `agent/`; CI publishes it to the
repository's GitHub container registry for every `v*` tag (`.github/workflows/ci.yml`), for amd64 and arm64:

    docker pull ghcr.io/wmcparla/dragoman:0.30.0      # a release; tags 0.30.0 and 0.30 (the latest 0.30.x)
    docker build -t dragoman agent/                  # or build it yourself

`examples/one-switch.yaml` runs one container for one switch ("Setting up by hand", below). `examples/compose.yaml` runs two Catalysts for a controller elsewhere on the network: `switch-a.env` and
`switch-b.env` hold each one's settings, `secrets/` its login (`secrets/switch-a.env.example` shows the form). Copy
the folder, fill in the files, `docker compose up -d`, check the log for the commands the agent would send (it starts
with `CISCO_APPLY=0`), then adopt each device in the controller. For another switch, start from its settings file in the same
folder: `mikrotik.env`, `mikrotik-swos.env`, `mikrotik-swos-full.env`, `tplink.env`, `zyxel.env`, `horaco.env`, `rtlplayground.env`, `juniper.env`,
`icx.env`, `edgeswitch.env`, `dellos6.env`, `sg350.env`, `sg300.env`, `snmp.env`, `netgear_nsdp.env`, `edgerouter.env`, `netgear_web.env` or `mobilityexpress.env`. With `sg200.env`, [make and mount its login file](sg200.md) instead of putting a password in an env file.

## Setting up by hand

[The setup command](setup.md) does this for most switches. By hand:

One container manages one switch. **First follow your switch's [guide](../README.md#does-it-work-with-my-switch)** to prepare the switch
and take a backup. This example is for MikroTik RouterOS.

1. Get the example files:

   ```sh
   git clone https://github.com/wmcparla/dragoman.git
   cp -r dragoman/examples my-switch && cd my-switch
   cp mikrotik.env switch.env
   ```

   For another switch, copy its file instead of `mikrotik.env`. Your guide names it.

2. Edit the files:
   - `switch.env`: the switch's address, login name, ports and uplink. Change the last three bytes of `DEVICE_MAC`: it must be
     unique on your network, and stay the same afterwards.
     On most switches you can delete `DEVICE_MAC`, the port list and the three `DEVICE_MODEL`, `DEVICE_MODEL_DISPLAY` and `DEVICE_SYSID`
     lines instead: the agent [finds them out](setup.md#what-dragoman-finds-itself).
   - `secrets/switch.env`: a new file with the password, `ROUTEROS_PW=...`. Your guide names the variable.
   - `one-switch.yaml`: your controller's IP address in `INFORM_URL`.

3. Start it, and read the log:

   ```sh
   chmod 600 secrets/switch.env
   docker compose -f one-switch.yaml up -d
   docker compose -f one-switch.yaml logs -f
   ```

4. Adopt the new switch in UniFi, and set its ports there to match how the switch is configured now.
5. When the log shows only changes you expect, set `ROUTEROS_APPLY=1` in `switch.env` and run the `up -d` command again. The
   show-only switches have no such setting.

## The image

| | |
|---|---|
| Base | `python:3.13-slim` (Debian trixie), pinned by digest; Python packages pinned with hashes (`agent/requirements.txt`), wheels only, pip removed |
| User | uid/gid 1000, never root |
| Filesystem | everything the agent writes is under `STATE_DIR` (default `/state`): the root filesystem can be read-only (`read_only: true`) and the container needs no capabilities (`cap_drop: [ALL]`) |
| Platforms | `linux/amd64`, `linux/arm64` |
| Labels | `org.opencontainers.image.version`, `.revision` and `.source`, from the build arguments `VERSION`, `REVISION` and `SOURCE` (CI sets them from the tag, the commit and the repository) |
| Start | `supervise.py`. Without `WEB_PORT` it becomes the agent (`dragoman.py`), as if that had been started. With it, it serves [the web page](web.md) and runs the agent as a child: the log is still the container's, a stop is passed on, and the container does not end when the agent does |
| Stop | the agent exits at once on SIGTERM (0.3 s in a test), so `docker stop` does not wait out its timeout; only in the first moments after a start, before Python has set that up, is it killed after the timeout |

## State

`STATE_DIR` holds the device's adoption (its authkey: whoever reads it can talk to the controller as the device), the
controller's current config (`system_cfg.txt`, whole: it holds the device login hash and any RADIUS secret, and the
agent applies it again at start; for an access point only the WLANs' names and ids and that hash, `docs/accesspoint.md`), the record of the last push (`cisco-applied.json`, which holds the RADIUS key
too), the message log, the switch's pinned certificate and host key, the SSH server's host keys and the heartbeat.
Every file is mode 0600 and the agent creates the directory 0700. Back it up as a secret. A `state.json` that
cannot be read stops the agent with a message saying so, rather than starting it unadopted; deleting the file
forgets the adoption. It does not grow: the message log (`messages.jsonl`, secrets
redacted) moves to `messages.jsonl.1` at 4 MB, and past configs are kept only with `DEVICE_CFG_HISTORY=N` (the newest N,
under `cfg/`, secrets redacted; copies beyond N, and whole copies an older agent kept, are deleted or redacted at
start). Mount a volume there that uid 1000 can write. A named volume gets that from the image; a bind
mount needs it set once:

    install -d -o 1000 -g 1000 -m 0700 /srv/dragoman/switch-a

The volume is the device: keep it across upgrades. A new, empty one is a factory-reset device that the controller
must adopt again (and a new `DEVICE_MAC` is a new device even with the old volume).

## Networking

Two connections matter:

| | Direction | What |
|---|---|---|
| Informs | agent → controller, TCP 8080 | `INFORM_URL`. Every few seconds, for as long as the agent runs |
| Adoption SSH | controller → agent, TCP 22 | on Adopt, the controller may log in to the address the device reports and run `set-adopt`. The same login takes the site's device credentials afterwards (`docs/protocol.md`, "Device SSH") |

The address the device reports is `DEVICE_IP` when set, otherwise the container's own source address toward the
controller. When the controller sees informs come from the address the device reports, it adopts over SSH to that
address, port 22; when they come from another address (NAT), it skips SSH and adopts over inform (`docs/protocol.md`,
"Adoption"). Either works; three setups follow from it.

**The controller in the same compose stack** (a self-hosted Network application). Put both on one Docker network and
set `INFORM_URL=http://<controller service>:8080/inform`. The controller reaches the container's own address
directly, so the agent must listen on 22 itself: set the sysctl below. Nothing is published.

**A controller elsewhere, the container on a bridge network** (a UniFi OS console, or another host). Informs leave
through the Docker host's NAT. Set `DEVICE_IP` to an address of the Docker host that the controller can reach, and
publish that address's port 22 to the agent's SSH port. Each switch needs its own port 22, and the host's own sshd
usually holds 22 on its main address, so give the host one extra address per switch:

```yaml
    environment:
      DEVICE_IP: 192.0.2.21
      DEVICE_SSH_PORT: "2222"      # an unprivileged port inside the container: no sysctl needed
    ports:
      - "192.0.2.21:22:2222"
```

Since informs then come from the host's main address, the controller adopts over inform. The published port is still
the device's SSH login.

**A macvlan or ipvlan network.** The container gets its own address on the LAN, like a real switch: no `DEVICE_IP`,
nothing published, the agent listens on 22 with the sysctl.

Wherever the agent listens on 22 itself, the container needs

```yaml
    sysctls:
      net.ipv4.ip_unprivileged_port_start: "0"
```

(a per-container setting). Avoid `network_mode: host`: the sysctl cannot be set per container there, and port 22 is
the host's own.

A real-hardware backend also needs a route to the switch's management address (`CISCO_HOST`: HTTPS for RESTCONF and
SSH for the CLI; `ROUTEROS_HOST`: HTTPS; `SWOS_HOST`, `TPLINK_HOST`, `ZYXEL_HOST`, `NETGEAR_WEB_HOST`, `HORACO_HOST` and `RTLP_HOST`: HTTP; `JUNOS_HOST`, `FASTIRON_HOST`, `EDGESWITCH_HOST` and `DELLOS6_HOST`: SSH;
`SNMP_HOST`: UDP 161) and, with `CONTROLLER_URL`, HTTPS to the controller's API. Manage a Catalyst out of band, through
its management port (GigabitEthernet0/0 in Mgmt-vrf, as `cisco/base-config.txt` sets it): nothing the agent writes is
on that path. Managed in band (through an SVI), the agent does not offer routing on it and keeps SSH and HTTPS to
the management address open in its ACL. Set `CISCO_UPLINK` as well: only then is a config that could cut the agent off at
that port not sent (`docs/cisco.md`, "Management").

## Secrets

Passwords and keys go in an env file of their own, mode 0600 and outside version control, named in `env_file:` next
to the settings file. Never put them in `compose.yaml`, the image or a build argument.

| Setting | What |
|---|---|
| `CISCO_PW`, `CISCO12_PW`, `ROUTEROS_PW`, `SWOS_PW`, `TPLINK_PW`, `ZYXEL_PW`, `NETGEAR_WEB_PW`, `HORACO_PW`, `RTLP_PW`, `JUNOS_PW`, `FASTIRON_PW`, `EDGESWITCH_PW`, `DELLOS6_PW` | the switch's login |
| `FASTIRON_ENABLE_PW`, `EDGESWITCH_ENABLE_PW`, `DELLOS6_ENABLE_PW` | an ICX's, an EdgeSwitch's or a Dell's `enable` password, if it asks for one |
| `SG300_PW` | the 300 series' login (the SSH session asks for the user name and the password inside it) |
| `SG300_ENABLE_PW` | the 300 series' privileged password, when the login it takes is not already privileged |
| `SNMP_COMMUNITY` | the switch's read-only SNMP community |
| `CONTROLLER_API_KEY` or `CONTROLLER_PASS` | the controller's API key or admin password (only with `CONTROLLER_URL`) |

The EdgeRouter backend has **no password**: `EDGEOS_KEY` is the path of an SSH private key, and the agent sends
a password never (`docs/edgeos.md`). The key is a file in the container, so it is mounted read-only rather than
put in an env file.

Anyone who can run `docker inspect` on the host sees a container's environment, so access to the Docker socket is
access to these. In [`switch.env` in the state folder](#settings-in-a-file) they are not in the environment `docker inspect` shows. The agent never logs them, and the settings check never prints a secret's value, not even a wrong
one.

## Settings in a file

The agent reads `switch.env` in its state folder (`STATE_DIR`, so `/state/switch.env`) at every start. After an edit, restart the
container; it does not have to be created again. The file is optional, and settings can stay on the container as before.

- The format is that of `docker run --env-file`: `NAME=value` lines, and `#` in front of a comment. Quotes are part of the value, unlike in a
  file named under Compose's `env_file:`.
- A setting that is also on the container counts from there, unless it is blank there. The log names each one that differs.
- `STATE_DIR` cannot be in the file. Names that are no setting of the agent are ignored, with a warning.
- The container's user must be able to read it (uid 1000, or the one you run it as), and nobody else should: mode 0600.
- A password in this file is not in `docker inspect`. The file is in the state folder, so a backup of that folder has it.

**General names.** `SWITCH_TYPE`, `SWITCH_HOST`, `SWITCH_USER`, `SWITCH_PASSWORD` and `SWITCH_UPLINK` stand for the chosen switch's own settings, for a
form that is the same for every switch. `SWITCH_TYPE=tplink` with `SWITCH_HOST` is `DEVICE_BACKEND=tplink` with `TPLINK_HOST`. A blank one counts
as not set. `SWITCH_TYPE=file` says that `DEVICE_BACKEND` is in the file. One that differs from the switch's own setting is an error, and so is one the switch does not have (a Zyxel GS1200 has
no user name). They work for `cisco`, `routeros`, `swos`, `swos_full`, `tplink`, `zyxel`, `netgear_nsdp`, `netgear_web`, `horaco`, `rtlplayground`,
`junos`, `fastiron`, `edgeswitch`, `dellos6`, `sg350` and `snmp`; the others log in another way and need their own settings.

## Settings

The agent checks every setting before it starts: a wrong value, a missing required one, a variable that looks like a
setting but is not one (a typo such as CISCO_APLY), or a state directory it cannot write. Each problem is one line on stderr and
the container exits with code 78 (`EX_CONFIG`), so `docker compose up` shows them and a restart policy does not hide
a typo as a running container that ignores it:

    settings: error: CISCO_APPLY='yes': must be 0 or 1
    settings: error: CISCO_PORTS: required with DEVICE_BACKEND=cisco
    settings: 2 error(s); the agent did not start (docs/deploy.md, "Settings")

A setting for another backend only draws a warning. Flags are `0` or `1`, nothing else. A variable set to the empty
string is an error, except where the agent reads empty as unset: the settings whose default is unset (`DEVICE_IP=`),
`CONTROLLER_SITE` and `DEVICE_FEATURES` (empty: it claims nothing).

This table is generated from `agent/settings.py` (`python3 tools/env-table.py`); `tests/test_settings.py` fails when
the two differ or when the code reads a variable that is not in it.

<!-- env-table:start -->
| Variable | Default | Backend | Meaning |
|---|---|---|---|
| `INFORM_URL` | `http://controller:8080/inform` | all | The controller's inform URL, `http://<controller>:8080/inform`. |
| `STATE_DIR` | `/state` | all | Where the agent keeps its key, the controller's config texts, its message log, the heartbeat and the switch's pinned identity. Mount a volume here; it must be writable by the container's user (uid 1000). |
| `DEVICE_BACKEND` | `sim` | all | `sim` (a simulated switch with made-up traffic), `cisco` (a Catalyst on IOS-XE, `docs/cisco.md`), `cisco12` (a Catalyst on classic IOS 12.2 over SSH, `docs/cisco12.md`), `routeros` (a MikroTik, `docs/routeros.md`), `swos` (a MikroTik on SwOS Lite, `docs/swos.md`), `swos_full` (a MikroTik on full SwOS, `docs/swos_full.md`), `homeplug` (a read-only powerline pair, `docs/homeplug.md`), `tplink` (a TP-Link Easy Smart, `docs/tplink.md`), `zyxel` (a Zyxel GS1200, `docs/zyxel.md`), `netgear_web` (a Netgear GS308Ev4, `docs/netgear_web.md`), `horaco` (a Horaco or the same switch under another brand, `docs/horaco.md`), `rtlplayground` (an RTL8372 or RTL8373 switch on RTLPlayground, `docs/rtlplayground.md`), `junos` (a Juniper EX or QFX, `docs/junos.md`), `fastiron` (a Brocade or Ruckus ICX, `docs/fastiron.md`), `edgeswitch` (a Ubiquiti EdgeSwitch, `docs/edgeswitch.md`), `dellos6` (a Dell N-Series, `docs/dellos6.md`), `sg200` (an eight-port Cisco SG200, read-only, `docs/sg200.md`), `sg350` (a Cisco of the 350 and 550 series, `docs/sg350.md`), `sg300` (a Cisco 300 series on firmware 1.x over SSH, read-only, `docs/sg300.md`), `linuxbridge` (a Linux bridge, read-only, `docs/linuxbridge.md`), `snmp` (TP-Link Omada, Netgear and others, read-only but for the GS348T and older Catalysts, `docs/snmp.md`), `netgear_nsdp` (a Netgear ProSAFE Plus over NSDP, `docs/netgear-nsdp.md`) or `mobilityexpress` (an access point of a Cisco Mobility Express, `docs/mobilityexpress.md`), `edgeos` (an EdgeRouter, presented to the controller as a UniFi gateway; read-only until `EDGEOS_APPLY` and a feature flag, `docs/edgeos.md`). |
| `SWITCH_TYPE` | unset | most | Instead of `DEVICE_BACKEND`, with the four below: general names for the chosen switch's own settings ("Settings in a file", above). |
| `SWITCH_HOST` | unset | most | For its `..._HOST`. |
| `SWITCH_USER` | unset | most | For its `..._USER`. |
| `SWITCH_PASSWORD` | unset | most | For its `..._PW`, or `SNMP_COMMUNITY`. |
| `SWITCH_UPLINK` | unset | most | For its `..._UPLINK`. |
| `DEVICE_MAC` | made by the agent, or required | all | The device's identity. Use a Ubiquiti OUI (recent Protect releases refuse other prefixes and Network may follow) with the low three bytes derived from something stable, e.g. a hash of the switch's serial. A new MAC is a new device: the controller adopts it again. Two agents with one MAC are one device to the controller, so there is no default. Left out, the agent makes one at its first start and keeps it, on most backends (`docs/setup.md`, "What dragoman finds itself"). |
| `DEVICE_MODEL` | `US24PRO` | all | The UniFi model code it poses as (`docs/testing.md` has tested choices). It also picks the bootloader, board revision and manufacturer reported (`docs/protocol.md`, "Hardware identity"). |
| `DEVICE_MODEL_DISPLAY` | `USW-Pro-24-PoE` | all | The model's display name. |
| `DEVICE_SYSID` | `0` | all | The catalog's `systemIdHexadecimal` for the model, as a decimal number; `0` leaves it out. |
| `DEVICE_VERSION` | `8.0.8.17876` | all | The firmware version it reports. |
| `DEVICE_HOSTNAME` | `lab-sw01` | all | Initial device name, until the controller names it. |
| `DEVICE_IP` | unset | all | The address to report when the controller cannot reach the container's own (bridge networking); publish the adoption SSH port there (`docs/deploy.md`, "Networking"). |
| `DEVICE_SSH_PORT` | `22` | all | The port of the agent's SSH server, which a controller's SSH adoption reaches on port 22 of `DEVICE_IP`. Below 1024 the container needs `net.ipv4.ip_unprivileged_port_start=0`. |
| `DEVICE_FEATURES_OFF` | unset | all | Features the backend honours but must not claim, a comma list of `capabilities.FEATURES` names: the controller then offers and sends nothing for them, and the switch's own setting is left alone. The Catalyst can withhold `lldp-med`, `egress-rate-limit`, `loop-protection`, `dot1x`, `l3-routing`, `acl-ip` and `igmp-snooping` (with `igmp-snooping-advanced`) (`docs/cisco.md`, "Withheld features"); the MikroTik, ICX and EdgeSwitch `igmp-snooping`; a Horaco `lacp`, `isolation`, `storm-control`, `egress-rate-limit` and `igmp-snooping`; a Dell those of `docs/dellos6.md`, "What it sets"; the others nothing. |
| `FIRST_PUSH` | `hold` | all but sim | `hold`: the controller's first config after an adoption is applied only once it matches the switch; `apply`: as it comes (`docs/seed.md`). |
| `DEVICE_FORGET_ON_REJECT` | `0` | all | `0`: a run of empty-body HTTP 400s on the adopted key (a Forget whose setdefault never arrived) is only logged; `1` puts the agent back on the default key, pending. Anyone who can answer the informs can send such 400s and then adopt the agent, so set `1` only on a network you trust (`docs/protocol.md`, "Lifecycle"). |
| `DEVICE_CONSOLE` | `0` | all | `1` turns on the SSH console (the backend's CLI for a login with the site's device credentials). The controller's debug console does not use it (`docs/protocol.md`, "Device SSH"). |
| `DEVICE_ACCEPT_UPGRADE` | `1` | all | A firmware update from UniFi looks done: silent for `DEVICE_UPGRADE_SILENCE` seconds, then the new version (`docs/protocol.md`). Nothing is installed. `0` ignores it: a scheduled update then holds the switch as updating, and some UniFi versions send it no changes. |
| `DEVICE_UPGRADE_SILENCE` | `90` | all | Seconds of silence for an accepted upgrade (the heartbeat goes on meanwhile). |
| `DEVICE_CFG_HISTORY` | `0` | all | How many of the controller's past config texts to keep under `STATE_DIR/cfg/`, secrets redacted, for comparing versions; `0` keeps none (older copies are deleted at start). The current config is always kept, whole, in `system_cfg.txt` (an access point's without the Wi-Fi passwords). |
| `HEARTBEAT_MAX_AGE` | `300` | health check | The health check fails when the agent's loop has not written its heartbeat for this many seconds. |
| `WEB_PORT` | unset | web page | The port of the web page (`docs/web.md`): setup, status, settings, changes. Set it on the container, not in the settings file. Without it there is no page, and no port is opened. |
| `WEB_HOSTS` | unset | web page | Names the web page may be opened by, beside IP addresses and local names, like `dragoman.example.com`; several with commas. For a reverse proxy. Set it on the container. |
| `CONTROLLER_URL` | unset | all but sim | Optional REST access to the controller, to write the switch's own port settings into its device record after an adoption (`docs/seed.md`): `https://<console>` or a self-hosted controller's `https://<host>:8443`. |
| `CONTROLLER_API_KEY` | unset | all but sim | A UniFi OS console's API key; or `CONTROLLER_USER` + `CONTROLLER_PASS`. Keep it in an env file. |
| `CONTROLLER_USER` | unset | all but sim | A self-hosted controller's local admin. |
| `CONTROLLER_PASS` | unset | all but sim | That admin's password. Keep it in an env file. |
| `CONTROLLER_SITE` | `default` | all but sim | The site's short name. |
| `CONTROLLER_CA` | unset | all but sim | A PEM file in the container to verify the controller's certificate with. |
| `CONTROLLER_PIN` | unset | all but sim | Instead of a CA: the SHA-256 fingerprint of the controller's certificate (a UniFi OS console's own self-signed one). |
| `CONTROLLER_INSECURE` | `0` | all but sim | `1` skips the certificate check (a self-signed lab controller). |
| `DEVICE_COPPER_PORTS` | `24` | sim | Copper ports, numbered first. |
| `DEVICE_SFP_PORTS` | `2` | sim | SFP+ cages after them; the last port is the uplink. |
| `DEVICE_COPPER_MEDIA` | `GE` | sim | Copper port media: `GE`, or `2P5GE` for 2.5G. |
| `DEVICE_COPPER_CAPS` | `1048623` | sim | Copper `speed_caps` bitmap (`1048687` for 2.5G, as a USW Flex 2.5G reports). |
| `DEVICE_COPPER_SPEED` | `1000` | sim | Copper link speed in Mbit/s. |
| `DEVICE_CLIENTS` | `0` | sim | This many made-up clients on its connected ports. |
| `DEVICE_FEATURES` | the Catalyst's | sim | What it claims to the controller, a comma list of `capabilities.FEATURES` names (default: what the Catalyst backend honours; empty claims nothing). |
| `DEVICE_POE_PORTS` | all copper ports | sim | PoE on the first this many copper ports (`0` for none). |
| `DEVICE_POE_CAPS` | `35` | sim | Their `poe_caps` bits (35: 802.3af, at and bt type 3; add 4 for passive 24 V, 8 for passthrough). |
| `DEVICE_POE_BUDGET` | `400` | sim | The PoE budget in watts. |
| `DEVICE_POE_CYCLE` | `5` | sim | Seconds a power cycle cuts a port's power. |
| `DEVICE_STACK_UNITS` | `1` | sim | Experimental: `2`-`4` makes it report a stack of that many units, each with the port and PoE settings above (`docs/protocol.md`, "Stacking"; UniFi Network 10.6.109 made a switch stack of two simulated units, no hardware involved). |
| `CISCO_HOST` | required | cisco | The Catalyst's management address. |
| `CISCO_USER` | required | cisco | Its login (privilege 15). |
| `CISCO_PW` | required | cisco | Its password. Keep it in an env file. |
| `CISCO_PORTS` | found on the switch | cisco | Port map, UniFi port 1 first, e.g. `Gi1/0/1-24,Te1/1/3-4`. Left out: the ports the switch says it has (`docs/setup.md`, "What dragoman finds itself"). |
| `CISCO_APPLY` | `0` | cisco | `1` applies the translated config; `0` only logs the commands it would send. |
| `CISCO_SAVE` | `0` | cisco | `1` runs `write memory` after every push IOS took without an error; `0` changes the running config only. |
| `CISCO_UPLINK` | unset | cisco | UniFi port number of the uplink (unset or `0`: the port the agent takes it to be). DHCP snooping trusts only this port (or its port-channel) and stays off without it; 802.1X is not claimed without it (it never closes the uplink). Never power-cycled. |
| `CISCO_REQUIRE_UPLINK` | `1` | cisco | `1` stops the informs while the uplink is down (`CISCO_UPLINK`'s port, or every port without it), so the controller shows the switch disconnected, as a real one with its uplink unplugged; `0` keeps informing (a bench switch managed only out of band). |
| `CISCO_STP_MODE` | `rapid-pvst` | cisco | `mst` runs one tree with UniFi's RSTP switches (`docs/cisco.md`). |
| `CISCO_QOS_SOFTMAX` | unset | cisco | `100`-`1200` sets `qos queue-softmax-multiplier`, `default` resets it, unset leaves it alone; 1200 stops a 3850's microburst drops behind a 10G uplink (`docs/cisco.md`). |
| `CISCO_RADIUS_VRF` | unset | cisco | The VRF the switch sends 802.1X's RADIUS requests from, e.g. `Mgmt-vrf` for a Catalyst managed through Gi0/0 (unset: the global routing table). The servers come from the controller (`docs/cisco.md`, "802.1X"). |
| `CISCO_RADIUS_SOURCE` | unset | cisco | The source interface of those requests, e.g. `GigabitEthernet0/0` (unset: IOS chooses). |
| `CISCO_VERIFY_MIN` | `10` | cisco | Minutes between drift checks of the running config; `0` turns them off. |
| `CISCO_STALE_MAX` | `600` | cisco | Seconds of failed RESTCONF reads after which the agent stops informing (the controller shows the switch disconnected) and the health check fails, until a read works again (`docs/cisco.md`, "Identity pinning"). |
| `CISCO_REPIN` | `0` | cisco | `1` replaces the pinned TLS certificate and SSH host key with what the switch presents next, once per start (after replacing or resetting a switch); unset it afterwards. |
| `CISCO_ALLOW_RELOAD` | `0` | cisco | `1` lets the controller's Restart reload the switch. |
| `CISCO_POWERCYCLE_BOUNCE` | `0` | cisco | `1` turns a PoE power-cycle into a link bounce on a switch without PoE. |
| `CISCO_POWERCYCLE_PAUSE` | `5` | cisco | Seconds the bounced port stays down. |
| `ROUTEROS_HOST` | required | routeros | The switch's management address. |
| `ROUTEROS_PORT` | `443` | routeros | The port of its HTTPS service (`www-ssl`). |
| `ROUTEROS_USER` | required | routeros | Its login (`docs/routeros.md` has the group it needs). |
| `ROUTEROS_PW` | required | routeros | Its password. Keep it in an env file. |
| `ROUTEROS_PORTS` | found on the switch | routeros | Port map, UniFi port 1 first, e.g. `ether1-24,sfp-sfpplus1-2`. Left out: the ports of the bridge, as the switch has them (`docs/routeros.md`, "What it finds itself"). |
| `ROUTEROS_BRIDGE` | `bridge` | routeros | The bridge those ports are in. |
| `ROUTEROS_APPLY` | `0` | routeros | `1` applies the translated config; `0` only logs what differs. |
| `ROUTEROS_READ_ONLY` | `0` | routeros | `1` only shows the switch: nothing is ever sent that could change it, the controller is offered no switch feature, and its config is ignored (`docs/routeros.md`, "Read-only"). |
| `ROUTEROS_READ_EVERY` | `0` | routeros | Seconds between readings of the switch, for one with a slow CPU; `0` reads it before every inform. |
| `ROUTEROS_UPLINK` | unset | routeros | UniFi port number of the uplink (unset or `0`: the port the agent takes it to be). |
| `ROUTEROS_PROTECT` | unset | routeros | UniFi port numbers the agent must never change, e.g. `1,5-7`: a config that would change anything on one is refused whole (`docs/routeros.md`, "Ports it must not change"). |
| `ROUTEROS_ROLLBACK` | `60` | routeros | Seconds after which the switch undoes a change the agent has not confirmed (`docs/routeros.md`, "Applying"). |
| `ROUTEROS_ALLOW_REBOOT` | `0` | routeros | `1` lets the controller's Restart restart the switch (its login needs the `reboot` policy). |
| `ROUTEROS_POE` | `0` | routeros | The switch's PoE budget in watts, which turns PoE on in the controller; `0` leaves PoE alone. Written from MikroTik's manual and never run on a switch (`docs/routeros.md`, "PoE"). |
| `ROUTEROS_REPIN` | `0` | routeros | `1` replaces the pinned TLS certificate with what the switch presents next, once per start; unset it afterwards. |
| `SWOS_HOST` | required | swos, swos_full | The switch's management address. |
| `SWOS_PORT` | `80` | swos, swos_full | The port of its web page (HTTP only). |
| `SWOS_USER` | required | swos, swos_full | Its login, `admin` on SwOS. |
| `SWOS_PW` | required | swos, swos_full | Its password. Keep it in an env file. |
| `SWOS_SFP` | `2` | swos | How many of its ports, the last ones, are SFP+ cages. |
| `SWOS_APPLY` | `0` | swos, swos_full | `1` applies the translated config; `0` only logs what differs. |
| `SWOS_UPLINK` | unset | swos, swos_full | Port number of the uplink, required with `SWOS_APPLY=1`: its untagged VLAN and link are never changed (unset or `0`: the port the agent takes it to be). |
| `SWOS_PROTECT` | unset | swos, swos_full | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/swos.md`, "Where the agent may run"; `docs/swos_full.md`, "Changing the switch"). |
| `SWOS_POE_BUDGET` | `0` | swos_full | The switch's PoE budget in watts, from its data sheet (450 on a CRS328-24P-4S+), which shows PoE in the controller; `0` leaves PoE out. |
| `SWOS_SHOW_VLANS` | `0` | swos_full | `1` tells the controller that the switch has VLANs, so its record can hold the VLANs of each port. A VLAN changed there is only logged, unless `SWOS_APPLY=1`, which always tells it. |
| `PLC_SNAPSHOT` | required | homeplug | Read-only path to a fresh `plctool -m` snapshot. |
| `PLC_FIRST` | required | homeplug | First adapter MAC (logical port 1). |
| `PLC_SECOND` | required | homeplug | Second adapter MAC (logical port 2). |
| `TPLINK_DRIVER` | `standard` | tplink | Select the legacy TL-SG1024DE v2 driver. |
| `TPLINK_LOGIN_FILE` | unset | tplink | Two lines, user then password. Replaces both login variables. |
| `TPLINK_PEER` | unset | tplink | Optional SNMPv3 peer of the legacy switch uplink. |
| `TPLINK_PEER_INDEX` | unset | tplink | Peer interface index. |
| `TPLINK_PEER_NAME` | unset | tplink | Exact peer ifName, checked at each read. |
| `TPLINK_PEER_ALIAS` | unset | tplink | Optional expected peer ifAlias. |
| `TPLINK_LOCAL_SAMPLES` | `0` | tplink | Write latest.json and rotating history.jsonl on the v2 driver. |
| `TPLINK_TRAFFIC_ESTIMATE` | `0` | tplink | Estimate access port octets from peer counters on the v2 driver. |
| `TPLINK_TRAFFIC_WINDOW` | `300` | tplink | Rolling window in seconds. |
| `TPLINK_HOST` | required | tplink | The switch's management address. |
| `TPLINK_PORT` | `80` | tplink | The port of its web page (HTTP only). |
| `TPLINK_USER` | required | tplink | Its login, usually `admin`. |
| `TPLINK_PW` | required | tplink | Its password. It travels in clear text; keep it in an env file. |
| `TPLINK_UPLINK` | required | tplink | Port number of the uplink: its untagged VLAN and link are never changed. |
| `TPLINK_PROTECT` | unset | tplink | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/tplink.md`, "Where the agent may run"). |
| `TPLINK_APPLY` | `0` | tplink | `1` applies the translated config; `0` only logs what differs. |
| `TPLINK_READ_ONLY` | `0` | tplink | `1` only shows the switch: the agent asks for its login and four pages, and refuses to send anything else. The controller is offered no VLANs. |
| `ZYXEL_HOST` | required | zyxel | The switch's management address. |
| `ZYXEL_PORT` | `80` | zyxel | The port of its web page (HTTP only). |
| `ZYXEL_PW` | required | zyxel | Its password. It is only scrambled on the network; keep it in an env file. |
| `ZYXEL_UPLINK` | unset | zyxel | Port number of the uplink: it never leaves a VLAN and its untagged one never changes. Unset or `0`, the agent shows the port it takes it to be, and `ZYXEL_APPLY=1` is refused. |
| `ZYXEL_PROTECT` | unset | zyxel | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/zyxel.md`, "Where the agent may run"). |
| `ZYXEL_APPLY` | `0` | zyxel | `1` applies the translated VLANs; `0` only logs what it would send. |
| `ZYXEL_READ_ONLY` | `0` | zyxel | `1` only shows the switch: the controller is offered no VLANs. |
| `NETGEAR_NSDP_HOST` | required | netgear_nsdp | The switch's management address. |
| `NETGEAR_NSDP_PORT` | `63322` | netgear_nsdp | The switch's NSDP UDP port (63322). |
| `NETGEAR_NSDP_CLIENT_PORT` | `63321` | netgear_nsdp | The local UDP port bound for NSDP requests/replies (63321). One agent per host/port. |
| `NETGEAR_NSDP_PW` | required | netgear_nsdp | The switch's admin password (read-only runs require it too). ASCII, at most 19 characters. It is XOR-obfuscated on the wire; keep it in an env file. |
| `NETGEAR_NSDP_UPLINK` | required | netgear_nsdp | Port number of the uplink: its link and untagged VLAN are never changed. |
| `NETGEAR_NSDP_UPLINK_CHASSIS_MAC` | unset | netgear_nsdp | Optional: MAC address of the device directly connected to NETGEAR_NSDP_UPLINK (for example the upstream UniFi switch). When set, the agent reports a synthetic LLDP neighbour on that port so the controller can place this switch in its topology; the GS116Ev2/JGS516PE have no LLDP. Requires NETGEAR_NSDP_UPLINK_PORT_ID. |
| `NETGEAR_NSDP_UPLINK_PORT_ID` | unset | netgear_nsdp | Optional: the upstream device's port id for the synthetic LLDP neighbour (for a UniFi switch, e.g. `Port 2`). Required when NETGEAR_NSDP_UPLINK_CHASSIS_MAC is set. |
| `NETGEAR_NSDP_PROTECT` | unset | netgear_nsdp | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole. |
| `NETGEAR_NSDP_APPLY` | `0` | netgear_nsdp | `1` applies the translated config; `0` only logs what differs. |
| `NETGEAR_WEB_HOST` | required | netgear_web | The switch's management address. |
| `NETGEAR_WEB_PORT` | `80` | netgear_web | The port of its web page (HTTP only). |
| `NETGEAR_WEB_PW` | required | netgear_web | Its password. A hash of it is sent, over plain HTTP; keep it in an env file. |
| `NETGEAR_WEB_UPLINK` | required | netgear_web | Port number of the uplink. The switch shows nothing the agent could tell it from. |
| `NETGEAR_WEB_SHOW_VLANS` | `0` | netgear_web | `1` tells the controller that the switch has VLANs, so its record can hold the VLANs of each port. A VLAN changed there is only logged. |
| `NETGEAR_WEB_PROTECT` | unset | netgear_web | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole. |
| `NETGEAR_WEB_APPLY` | `0` | netgear_web | `1` applies VLANs, port names and ports switched on or off; `0` only shows the switch. |
| `HORACO_HOST` | required | horaco | The switch's management address. |
| `HORACO_PORT` | `80` | horaco | The port of its web page (HTTP only). |
| `HORACO_USER` | required | horaco | Its login, usually `admin`. |
| `HORACO_PW` | required | horaco | Its password. It travels in clear text; keep it in an env file. |
| `HORACO_UPLINK` | unset | horaco | Port number of the uplink: its untagged VLAN and link are never changed. Unset or `0`, the port the agent takes it to be is shown as the uplink and nothing is ever written. |
| `HORACO_PROTECT` | unset | horaco | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/horaco.md`, "Where the agent may run"). |
| `HORACO_APPLY` | `0` | horaco | `1` applies the translated config, on the switches it was tested on (`docs/horaco.md`); `0` only logs what it would send. |
| `HORACO_READ_ONLY` | `0` | horaco | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `HORACO_SHOW_VLANS` | `0` | horaco | `1` with `HORACO_READ_ONLY=1` tells the controller that the switch has VLANs, so its record can hold the VLANs of each port. A VLAN changed there is only logged. |
| `HORACO_STP` | `0` | horaco | `1` lets the controller set spanning tree: on or off, the bridge priority and edge ports. The switch passes nothing on for half a minute when it starts (`docs/horaco.md`, "Spanning tree"). |
| `HORACO_ALLOW_REBOOT` | `0` | horaco | `1` lets the controller's Restart restart the switch. |
| `RTLP_HOST` | required | rtlplayground | The switch's management address. |
| `RTLP_PORT` | `80` | rtlplayground | The port of its web page (HTTP). |
| `RTLP_PW` | required | rtlplayground | Its web UI password. It travels in clear text; keep it in an env file. |
| `RTLP_UPLINK` | unset | rtlplayground | Port number of the uplink: its untagged VLAN and link are never changed. |
| `RTLP_PROTECT` | unset | rtlplayground | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole. |
| `RTLP_POE` | `1` | rtlplayground | `1` reads and controls PoE via `/poe.json` and `poe port`; `0` ignores PoE. |
| `RTLP_APPLY` | `0` | rtlplayground | `1` applies the translated config via `POST /cmd`; `0` only logs what it would send. |
| `RTLP_READ_ONLY` | `0` | rtlplayground | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `RTLP_LLDP` | unset | rtlplayground | Optional LLDP neighbours the firmware's API does not list, for the topology map: comma-separated `port=chassis_mac[/remote_port]` (e.g. `7=74:83:c2:12:34:56/46`). Reported in `lldp_table` while that port has a link. |
| `JUNOS_HOST` | required | junos | The switch's management address. |
| `JUNOS_PORT` | `22` | junos | The SSH port that answers NETCONF (22, or 830). |
| `JUNOS_USER` | required | junos | Its login (`docs/junos.md` has the class it needs). |
| `JUNOS_PW` | required | junos | Its password. Keep it in an env file. |
| `JUNOS_PORTS` | found on the switch | junos | Port map, UniFi port 1 first, e.g. `ge-0/0/0-23,xe-0/1/0-1`. Left out: the ports the switch says it has (`docs/setup.md`, "What dragoman finds itself"). |
| `JUNOS_APPLY` | `0` | junos | `1` applies the translated config; `0` only logs what differs. |
| `JUNOS_READ_ONLY` | `0` | junos | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `JUNOS_POE` | `0` | junos | `1` shows PoE. UniFi then also offers PoE Off and Power Cycle, which do nothing (`docs/junos.md`, "PoE"). |
| `JUNOS_UPLINK` | unset | junos | UniFi port number of the uplink (unset or `0`: the port the agent takes it to be). |
| `JUNOS_ROLLBACK` | `2` | junos | Minutes after which Junos undoes a commit the agent has not confirmed (`docs/junos.md`, "Applying"). |
| `JUNOS_ALLOW_REBOOT` | `0` | junos | `1` lets the controller's Restart restart the switch. |
| `JUNOS_REPIN` | `0` | junos | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `FASTIRON_HOST` | required | fastiron | The switch's management address. |
| `FASTIRON_PORT` | `22` | fastiron | Its SSH port. |
| `FASTIRON_USER` | required | fastiron | Its login (`docs/fastiron.md`). |
| `FASTIRON_PW` | required | fastiron | Its password. Keep it in an env file. |
| `FASTIRON_ENABLE_PW` | unset | fastiron | The `enable` password, for a login that starts at the user level (`>`). Keep it in an env file. |
| `FASTIRON_PORTS` | `auto` | fastiron | `auto` (every port but the stacking ones, in the switch's order) or ports, UniFi port 1 first, e.g. `1/1/1-48,1/2/1-4`. The agent logs the map it uses. |
| `FASTIRON_UPLINK` | unset | fastiron | UniFi port number of the uplink, required with `FASTIRON_APPLY=1`: its untagged VLAN and link are never changed. Unset or `0`, the port the agent takes it to be is shown as the uplink. |
| `FASTIRON_PROTECT` | unset | fastiron | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/fastiron.md`, "Where the agent may run"). |
| `FASTIRON_APPLY` | `0` | fastiron | `1` applies the translated config, on FastIron 08.0.95; `0` only logs what it would send. |
| `FASTIRON_SAVE` | `1` | fastiron | `0` never saves a change on the switch: turning it off and on undoes everything the agent did. |
| `FASTIRON_READ_ONLY` | `0` | fastiron | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `FASTIRON_POE` | `0` | fastiron | `1` shows PoE (`show inline power`). UniFi then also offers PoE Off and Power Cycle, which do nothing without `FASTIRON_APPLY=1` (`docs/fastiron.md`, "PoE"). |
| `FASTIRON_REPIN` | `0` | fastiron | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `DELLOS6_HOST` | required | dellos6 | The switch's management address. |
| `DELLOS6_PORT` | `22` | dellos6 | Its SSH port. |
| `DELLOS6_USER` | required | dellos6 | Its login (`docs/dellos6.md`). |
| `DELLOS6_PW` | required | dellos6 | Its password. Keep it in an env file. |
| `DELLOS6_ENABLE_PW` | unset | dellos6 | The `enable` password, if the switch asks for one. Keep it in an env file. |
| `DELLOS6_PORTS` | `auto` | dellos6 | `auto` (every port, in the switch's order) or ports, UniFi port 1 first, e.g. `Gi1/0/1-48,Te1/0/1-2`. |
| `DELLOS6_UPLINK` | unset | dellos6 | UniFi port number of the uplink, required with `DELLOS6_APPLY=1`: its link, its untagged VLAN and the VLANs it carries are never taken away. |
| `DELLOS6_PROTECT` | unset | dellos6 | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole. |
| `DELLOS6_APPLY` | `0` | dellos6 | `1` applies the translated config; `0` only logs what it would send. |
| `DELLOS6_SAVE` | `1` | dellos6 | `0` never saves a change on the switch: turning it off and on undoes everything the agent did. |
| `DELLOS6_READ_ONLY` | `0` | dellos6 | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `DELLOS6_POE` | `0` | dellos6 | `1` shows PoE and lets the controller switch it on and off (`docs/dellos6.md`, "PoE"). |
| `DELLOS6_STP` | `0` | dellos6 | `1` lets the controller set spanning tree, edge ports and BPDU guard (`docs/dellos6.md`, "Spanning tree"). |
| `DELLOS6_ALLOW_REBOOT` | `0` | dellos6 | `1` lets the controller's Restart restart the switch. It comes back with the settings it saved last. |
| `DELLOS6_REPIN` | `0` | dellos6 | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `LINUXBRIDGE_HOST` | required | linuxbridge | The bridge host's address or name. |
| `LINUXBRIDGE_PORT` | `22` | linuxbridge | Its SSH port. |
| `LINUXBRIDGE_USER` | required | linuxbridge | The account with a forced snapshot command. |
| `LINUXBRIDGE_KEY_FILE` | `/run/secrets/linuxbridge` | linuxbridge | Dedicated SSH private key. Mount it read-only, mode `0400` or `0600` (`docs/linuxbridge.md`). |
| `LINUXBRIDGE_REPIN` | `0` | linuxbridge | `1` replaces the pinned SSH host key once on the next connection. Unset it afterwards. |
| `LINUXBRIDGE_CHASSIS` | required | linuxbridge | The bridge's own LLDP chassis MAC, checked at every read. Must differ from `DEVICE_MAC`. |
| `LINUXBRIDGE_PORTS` | required | linuxbridge | All physical bridge members in UniFi port order, e.g. `eth0,eth1`. |
| `LINUXBRIDGE_UPLINK` | required | linuxbridge | Uplink port number, counting from 1 in `LINUXBRIDGE_PORTS`. Its clients are omitted. |
| `LINUXBRIDGE_NATIVE_VLAN` | unset | linuxbridge | VLAN to report for every address learned on the base bridge, also from a tagged VLAN that has no VLAN interface there (`docs/linuxbridge.md`). Omit to show only addresses learned on VLAN interfaces. |
| `SG200_HOST` | required | sg200 | The switch's management IPv4 address. HTTP on a trusted network only. |
| `SG200_PORT` | `80` | sg200 | Its HTTP port. |
| `SG200_USER` | required | sg200 | The login used with `tools/sg200-login.py`. |
| `SG200_LOGIN_FILE` | `/run/secrets/sg200.json` | sg200 | The private file from `tools/sg200-login.py`. Mount it read-only (`docs/sg200.md`). |
| `SG200_CHASSIS` | required | sg200 | The MAC on System Summary. Checked at every read, distinct from `DEVICE_MAC`. |
| `SG200_READ_EVERY` | `60` | sg200 | Seconds between reads (30-300). |
| `SG200_POE` | `0` | sg200 | `1` shows PoE on the SG200-08P. The agent cannot change it. |
| `SG200_UPLINK` | required | sg200 | Local uplink port, 1-8. Addresses learned here are left out of the client list. |
| `SG200_UPLINK_MAC` | unset | sg200 | Optional MAC of the neighbouring switch, for the topology map. |
| `SG200_UPLINK_PORT` | unset | sg200 | Port on that neighbour. Set with `SG200_UPLINK_MAC`. |
| `SG200_UPLINK_SOURCE` | unset | sg200 | The address to look for on the uplink if the neighbour sends from a different MAC. |
| `SG200_UPLINK_VLAN` | `1` | sg200 | The VLAN on which to look for that address. |
| `SG350_HOST` | required | sg350 | The switch's management address. |
| `SG350_PORT` | `22` | sg350 | Its SSH port. |
| `SG350_USER` | required | sg350 | Its login (`docs/sg350.md`). |
| `SG350_PW` | required | sg350 | Its password. Keep it in an env file. |
| `SG350_ENABLE_PW` | unset | sg350 | The `enable` password, for a login that starts at the user level (`>`). Keep it in an env file. |
| `SG350_PORTS` | `auto` | sg350 | `auto` (every port, in the switch's order) or ports, UniFi port 1 first, e.g. `gi1-24,te1-4` or `gi1/0/1-24`. The agent logs the map it uses. |
| `SG350_UPLINK` | unset | sg350 | UniFi port number of the uplink, required with `SG350_APPLY=1`: its untagged VLAN and link are never changed. Unset or `0`, the port the agent takes it to be is shown as the uplink. |
| `SG350_PROTECT` | unset | sg350 | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/sg350.md`, "Where the agent may run"). |
| `SG350_APPLY` | `0` | sg350 | `1` applies the translated config, on firmware 2; `0` only logs what it would send. |
| `SG350_SAVE` | `1` | sg350 | `0` never saves a change on the switch: turning it off and on undoes everything the agent did. |
| `SG350_READ_ONLY` | `0` | sg350 | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `SG350_REPIN` | `0` | sg350 | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `EDGESWITCH_HOST` | required | edgeswitch | The switch's management address. |
| `EDGESWITCH_PORT` | `22` | edgeswitch | Its SSH port. |
| `EDGESWITCH_USER` | required | edgeswitch | Its login (`docs/edgeswitch.md`). |
| `EDGESWITCH_PW` | required | edgeswitch | Its password. Keep it in an env file. |
| `EDGESWITCH_ENABLE_PW` | unset | edgeswitch | The `enable` password, if the switch asks for one. Keep it in an env file. |
| `EDGESWITCH_PORTS` | `auto` | edgeswitch | `auto` (every port, in the switch's order) or ports, UniFi port 1 first, e.g. `0/1-16`. The agent logs the map it uses. |
| `EDGESWITCH_UPLINK` | unset | edgeswitch | UniFi port number of the uplink, required with `EDGESWITCH_APPLY=1`: its untagged VLAN and link are never changed. Unset or `0`, the port the agent takes it to be is shown as the uplink. |
| `EDGESWITCH_PROTECT` | unset | edgeswitch | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/edgeswitch.md`, "Where the agent may run"). |
| `EDGESWITCH_APPLY` | `0` | edgeswitch | `1` applies the translated config; `0` only logs what it would send. |
| `EDGESWITCH_SAVE` | `1` | edgeswitch | `0` never saves a change on the switch: turning it off and on undoes everything the agent did. |
| `EDGESWITCH_POE` | `0` | edgeswitch | `1` shows PoE and lets the controller switch it on and off (`docs/edgeswitch.md`, "PoE"). |
| `EDGESWITCH_ALLOW_REBOOT` | `0` | edgeswitch | `1` lets the controller's Restart restart the switch. It comes back with the settings it saved last. |
| `EDGESWITCH_READ_ONLY` | `0` | edgeswitch | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `EDGESWITCH_REPIN` | `0` | edgeswitch | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `EPC_URL` | required | engenius | The EPC controller's base URL, e.g. `https://engenius.example.com`. |
| `EPC_EMAIL` | required | engenius | EPC login email. |
| `EPC_PASSWORD` | required | engenius | EPC login password. |
| `EPC_TIMEZONE` | `UTC` | engenius | Timezone header sent to `/api/v1/user/auth`. |
| `EPC_TLS_PIN` | `0` | engenius | `1` pins a self-signed TLS certificate on first use (`pin.py`) instead of validating against system CAs. Needs an `https://` `EPC_URL`. |
| `EPC_REPIN` | `0` | engenius | `1` replaces the pinned TLS certificate once per start (when `EPC_TLS_PIN=1`); unset it afterwards. |
| `EPC_AP_MAC` | unset | engenius | Target AP MAC address on EPC (recommended when EPC manages multiple APs). |
| `EPC_AP_ID` | unset | engenius | Target AP ID on EPC (alternative to `EPC_AP_MAC`). |
| `EPC_AP_NAME` | unset | engenius | Target AP name on EPC (alternative to `EPC_AP_MAC`). |
| `EPC_ACTIVE_WINDOW` | `300` | engenius | Seconds behind AP `last_seen` for a client to count as connected. |
| `EPC_UPLINK_MAC` | unset | engenius | Optional upstream switch MAC address reported in `lldp_table` for UniFi topology placement. |
| `EPC_UPLINK_PORT` | unset | engenius | Optional upstream switch port number paired with `EPC_UPLINK_MAC`. |
| `SNMP_HOST` | required | snmp | The switch's management address. |
| `SNMP_PORT` | `161` | snmp | Its SNMP port. |
| `SNMP_COMMUNITY` | required | snmp | Its read-only SNMPv2c community. It travels in clear text; keep it in an env file. |
| `SNMP_PORTS` | `auto` | snmp | `auto` (every Ethernet interface but a Catalyst's `Fa0` and VLAN interfaces, in the switch's order) or interface numbers (ifIndex), UniFi port 1 first, e.g. `1-24,49-52`. The agent logs the map it uses. |
| `IOSXE_SFP_PORTS` | unset | snmp | Catalyst 3850 four-cage ifNames in physical order, e.g. `Gi1/1/1,Gi1/1/2,Te1/1/3,Te1/1/4`. List all 24 or 48 copper ifIndexes then four optics in `SNMP_PORTS` (`docs/snmp.md`). |
| `SNMP_UPLINK` | unset | snmp | UniFi port number of the uplink (unset or `0`: the port the agent takes it to be). |
| `SNMP_POE` | `0` | snmp | `1` shows PoE. UniFi then also offers PoE Off and Power Cycle, which work only on a Catalyst with `CATALYST_APPLY=1` or an Aruba Instant On 1930 with `ARUBA1930_APPLY=1` (`docs/snmp.md`, "PoE"). |
| `GS348T_CONTROL` | `0` | snmp | `1` lets the controller change a Netgear GS348T: VLANs, port on or off, port names (`docs/gs348t.md`). |
| `GS348T_APPLY` | `0` | snmp | `0` only logs what would change; `1` changes the switch. Needs `GS348T_CONTROL=1`. |
| `GS348T_WRITE_COMMUNITY` | unset | snmp | Its read-write SNMPv2c community. Required with `GS348T_APPLY=1`; keep it in an env file. |
| `GS348T_PROTECT` | unset | snmp | Ports that must never change, e.g. `3,5-7`: a config that would change one is refused. |
| `GS348T_MAX_PORTS` | `8` | snmp | Refuse a config that changes the untagged VLAN or the state of more ports than this at once. |
| `GS348T_MGMT_VLAN` | unset | snmp | How the agent reaches the switch over the uplink: `untagged`, or the number of the tagged VLAN. Unset: not known, so no tagged VLAN may leave the uplink. A wrong value can cut the switch off (`docs/gs348t.md`). |
| `CATALYST_CONTROL` | `0` | snmp | `1` lets the controller change a Catalyst 2960, 3560 or 3750 with classic IOS: VLANs, port on or off, port names, PoE (`docs/catalyst-snmp.md`). |
| `CATALYST_APPLY` | `0` | snmp | `0` only logs what would change; `1` changes the switch. Needs `CATALYST_CONTROL=1`. |
| `CATALYST_WRITE_COMMUNITY` | unset | snmp | Its read-write SNMPv2c community. Required with `CATALYST_APPLY=1`; keep it in an env file. |
| `CATALYST_SAVE` | `0` | snmp | `1` saves the switch's config after a change, everything it runs included. `0`: a restart of the switch brings back what was saved before. |
| `CATALYST_PROTECT` | unset | snmp | Ports that must never change, e.g. `3,5-7`: a config that would change one is refused. |
| `CATALYST_MAX_PORTS` | `8` | snmp | Refuse a config that changes the untagged VLAN, the kind (access or trunk) or the state of more ports than this at once. |
| `ARUBA1930_CONTROL` | `0` | snmp | `1` lets the controller change an HPE Aruba Instant On 1930: VLANs, port on or off, port names, PoE (`docs/aruba1930.md`). |
| `ARUBA1930_APPLY` | `0` | snmp | `0` only logs what would change; `1` changes the switch. Needs `ARUBA1930_CONTROL=1`. |
| `ARUBA1930_WRITE_COMMUNITY` | unset | snmp | Its read-write SNMPv2c community. Required with `ARUBA1930_APPLY=1`; keep it in an env file. |
| `ARUBA1930_SAVE` | `0` | snmp | `1` saves the switch's config after a change, everything it runs included. `0`: a restart of the switch brings back what was saved before. |
| `ARUBA1930_PROTECT` | unset | snmp | Ports that must never change, e.g. `1,3,5,52`: a config that would change one is refused. |
| `ARUBA1930_MAX_PORTS` | `8` | snmp | Refuse a config that changes the untagged VLAN, the state or the PoE of more ports than this at once. |
| `ARUBA1930_MGMT_VLAN` | unset | snmp | How the agent reaches the switch over the uplink: `untagged`, or the number of the tagged VLAN. Unset: not known, so no tagged VLAN may leave the uplink. A wrong value can cut the switch off. |
| `MOBILITYEXPRESS_HOST` | required | mobilityexpress | The Mobility Express's own address (its web page's), not the access point's. |
| `MOBILITYEXPRESS_PORT` | `22` | mobilityexpress | Its SSH port. |
| `MOBILITYEXPRESS_USER` | required | mobilityexpress | Its login (`docs/mobilityexpress.md`). |
| `MOBILITYEXPRESS_PW` | required | mobilityexpress | Its password. Keep it in an env file. |
| `MOBILITYEXPRESS_AP` | required | mobilityexpress | The access point this agent shows, by its name in `show ap summary`. Each one needs an agent of its own. |
| `MOBILITYEXPRESS_APPLY` | `0` | mobilityexpress | `1` sets the channel, width and power of the access point's radios as the controller has them, and blinks its LED; `0` only logs what it would send. |
| `MOBILITYEXPRESS_REPIN` | `0` | mobilityexpress | `1` replaces the pinned SSH host key with what the Mobility Express presents next, once per start; unset it afterwards. |
| `EDGEOS_HOST` | required | edgeos | The router's management address. |
| `EDGEOS_PORT` | `22` | edgeos | Its SSH port. |
| `EDGEOS_USER` | required | edgeos | Its login. The router's own users are read from its configuration (`docs/edgeos.md`). |
| `EDGEOS_KEY` | required | edgeos | The path of its SSH private key. Key authentication only: this backend never sends a password. |
| `EDGEOS_HOSTNAME` | `edge-router` | edgeos | The hostname the controller is told. The EdgeOS hostname is not in the captures, so it is set here rather than read. |
| `EDGEOS_FIRMWARE` | `4.0.0` | edgeos | The firmware version the controller is told, when the router's own version does not suit it. |
| `EDGEOS_REPIN` | `0` | edgeos | `1` replaces the pinned SSH host key with what the router presents next, once per start; unset it afterwards. |
| `EDGEOS_APPLY` | `0` | edgeos | `1` lets the agent push anything to the router at all. With it off the agent reads and nothing else, whatever the feature flags say. `0` is the default: the first run of the write path is a read-only seed. |
| `EDGEOS_OVERRIDE` | `0` | edgeos | `1` lets the agent write its own value back over a change somebody made by hand to an object the agent owns. Without it the push is held and the report says so. The override is recorded in the push's report. |
| `EDGEOS_VERIFY_DNS_NAME` | `a.root-servers.net` | edgeos | The name the push's DNS check looks up through the router's own resolver before and after a change. It must be a name the router's upstream resolvers answer (not `localhost`, which the router answers from its hosts file, so the check would pass with the DNS forwarding broken). If the check fails before the change, nothing is sent. |
| `SG300_HOST` | required | sg300 | The switch's management address. |
| `SG300_PORT` | `22` | sg300 | Its SSH port. |
| `SG300_USER` | required | sg300 | Its login (`docs/sg300.md`). |
| `SG300_PW` | required | sg300 | Its password. Keep it in an env file. |
| `SG300_ENABLE_PW` | unset | sg300 | The password of the privileged session the switch asks for inside the SSH session, when the login it takes is not already privileged. Keep it in an env file. |
| `SG300_PORTS` | `auto` | sg300 | `auto` (every port the switch reports, in its order) or its own port numbers, UniFi port 1 first, e.g. `1-8,9-10`. The agent logs the map it uses. |
| `SG300_UPLINK` | unset | sg300 | UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs). |
| `SG300_POE_BUDGET` | `0` | sg300 | The switch's PoE budget in watts, for a switch that does not report it. 62 on an SG300-10PP. |
| `SG300_REPIN` | `0` | sg300 | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `SG300_TIMEOUT` | `60` | sg300 | Seconds the agent waits for the switch to answer before it gives up on the session. |
| `CISCO12_HOST` | required | cisco12 | The Catalyst's management address. |
| `CISCO12_PORT` | `22` | cisco12 | Its SSH port. |
| `CISCO12_USER` | required | cisco12 | Its login (privilege 15). |
| `CISCO12_PW` | required | cisco12 | Its password. Keep it in an env file. |
| `CISCO12_PORTS` | `auto` | cisco12 | `auto` (every port in `show interfaces status`) or ports, UniFi port 1 first, e.g. `Gi1/0/1-24`. The agent logs the map it uses. |
| `CISCO12_UPLINK` | unset | cisco12 | UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs). |
| `CISCO12_WRITE_PORTS` | unset | cisco12 | The only ports a push may change, e.g. `Gi1/0/5`. A config that would change any other port, or anything of the switch itself, is refused whole. Unset: any port that the guard does not protect. Set it to one spare port for the first change. |
| `CISCO12_STP_MODE` | `rapid-pvst` | cisco12 | The spanning-tree mode the switch runs. IOS 12.2 knows `pvst`, `rapid-pvst` and `mst`; UniFi's RSTP is none of them, and `rapid-pvst` is the closest. |
| `CISCO12_APPLY` | `0` | cisco12 | `1` applies the translated config; `0` only logs the commands it would send. The default is `0`: a switch that is managed in band must not be changed by accident. |
| `CISCO12_SAVE` | `0` | cisco12 | `1` runs `write memory` after a push the switch took without an error; `0` changes the running config only, and the change is lost when the switch reboots. |
| `CISCO12_RELOAD_IN` | `10` | cisco12 | Minutes after which the switch reloads itself if the agent cannot reach it after a push. Required with `CISCO12_APPLY=1`: with `0` nothing is pushed. The agent's own `reload in` is undone once it has read the switch back. |
| `CISCO12_OVERRIDE` | `0` | cisco12 | `1` lets the agent push over a change that was made to the switch by hand, and shut a port that has a neighbour behind it. `0` refuses both. The default is `0`: the switch carries the house, and a person who knows what they are doing can say so. |
| `CISCO12_ERRDISABLE` | unset | cisco12 | Comma-separated err-disable reasons to give a recovery timer for (`bpduguard`, `link-flap`, `psecure-violation`, ...). Unset: no recovery timer is written. IOS 12.2 on the 3750G knows the reasons its `show errdisable recovery` lists; another one is named and left out. |
| `CISCO12_ERRDISABLE_INTERVAL` | unset | cisco12 | Seconds before an error-disabled port is brought back (10 to 3600). Unset: the switch's own interval (300 on this switch) stays. |
| `CISCO12_REPIN` | `0` | cisco12 | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `EDGEOS_FEATURE_STATIC_ROUTES` | `0` | edgeos | `1` lets the agent push the static routes to the router. Risk: low. Off by default: turn it on on its own, after the dry run says what it would do. |
<!-- env-table:end -->

## Health

The agent writes `STATE_DIR/heartbeat` once per inform cycle (and every 30 s of a longer wait, such as an accepted
upgrade's silence), whatever the controller answers. The image's `HEALTHCHECK` (`agent/healthcheck.py`, every 30 s
after a 120 s start period) fails when

- the file is older than `HEARTBEAT_MAX_AGE` (300 s): the loop is stuck or never started;
- the switch behind the agent is not served: RESTCONF reads have failed for `CISCO_STALE_MAX` (600 s), or the
  switch's pinned TLS certificate or SSH host key was refused (`docs/cisco.md`, "Identity pinning");
- no inform can be made from what the switch answered. The log says why, once an hour; the agent tries again every 15 s.

With [the web page](web.md) and no switch set up yet, the container is healthy while the page answers.

A controller that does not answer leaves the container healthy, because restarting the agent would not fix it. The
check's output says how the last inform went, and the problem when there is one:

    $ docker inspect --format '{{(index .State.Health.Log 0).Output}}' switch-a
    loop 4 s ago, last inform HTTP 200, last answered 4 s ago
    loop 9 s ago, last inform not informing: switch unreachable, last answered 912 s ago; PROBLEM: 192.0.2.21 unreachable for 905 s: not informing

A switch out of reach for `CISCO_STALE_MAX` also stops the informs, so the controller shows the device as
disconnected, as it would a real switch that went away, rather than its last ports and clients. Seen on a lab VM with a
scratch agent whose switch refused every connection (`CISCO_STALE_MAX=30`): the warning after 30 s, no inform after
it, and the check printing the problem with exit code 1. Docker only marks
the container unhealthy; it does not restart it. Watch the health status (and the controller's device list) with
whatever monitors the host.

A Catalyst whose uplink is down also stops the informs, although the agent still reaches it out of band: a real switch
with its uplink unplugged would go silent, and the controller would show it disconnected. The uplink is the port
`CISCO_UPLINK` names; without it, the switch counts as cut off only when no port is up. The container stays healthy
(the agent is working), the heartbeat reads `not informing: uplink port 25 (TenGigabitEthernet1/1/3) is down`, and
the log has one line when the informs stop and one when the link comes back. A bench switch managed only out of
band, with nothing cabled, needs `CISCO_REQUIRE_UPLINK=0` to stay in the controller.

## The uplink

Name the port that leads to your router in the backend's `_UPLINK` setting, such as `SNMP_UPLINK=47`. Without it the agent picks one and logs which
(`uplink: taken to be port ...`):

1. the port where the router's own MAC is: the router of the agent's host, when the container has its own address on the network, and on the
   `snmp` backend also that of the switch's default route
2. on the `snmp` backend, the only port whose LLDP neighbour is a router and nothing else, as a UniFi gateway without Wi-Fi says
3. the port with the most learned MACs, the way to the spanning tree's root first when several have as many. On the `snmp` backend never one
   whose LLDP neighbour is an access point, unless the root is there

The third is a guess, and a port with a server or another switch on it can win. UniFi then draws the switch under that device: set the port yourself.

## Upgrading

Pull or build the new image and recreate the container with the same volume and settings. Read the release's
changes for new or renamed settings first: the agent refuses to start on a setting it does not know.

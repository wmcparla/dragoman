# Brocade and Ruckus ICX backend (FastIron)

> **Showing works on a real ICX7250-24P (#57) and ICX7150-C12P, both on FastIron 08.0.95, and changing on the ICX7250-24P.** There untagged and
> tagged VLANs, a port name, PoE Off and Power Cycle were set from UniFi. The traffic limits below were also tried on a disconnected
> ICX7150-C12P port with an earlier development build, without UniFi. The agent changes nothing until you set
> `FASTIRON_APPLY=1`, and then only on 08.0.95. Read "Trying it safely" before you do. If you have another ICX, a report of what it shows is what it needs next.

`DEVICE_BACKEND=fastiron` puts a Brocade or Ruckus ICX behind the UniFi controller, over SSH. It is meant for the ICX6430, 6450 and 6610 on 08.0.30, which have no API, as much as for the
ICX7000 series. A switch without SSH set up can be shown over SNMP instead (`docs/snmp.md`).

## Setting up the switch

Turn SSH on and make a login for the agent:

    configure terminal
    crypto key generate rsa modulus 2048
    username dragoman password <password>
    aaa authentication login default local
    write memory

The backend needs `show running-config vlan`. If the login starts at the user level (the prompt ends in `>`), the agent
types `enable`; give it that password as `FASTIRON_ENABLE_PW` if the switch asks for one. An `enable` that asks for a
user name is not supported: let the login start privileged (`aaa authentication login privilege-mode`). Whether a login with
fewer rights can read everything the agent needs was not tried.

08.0.30 only speaks SSH algorithms that are switched off elsewhere for their age (SHA-1 key exchange, CBC ciphers). The
agent accepts them for this backend, after the current ones, so a newer release does not use them. Keep the switch's
management on a network you trust.

## Running it

[The setup command](setup.md) asks for what it needs and writes the files. By hand:

    DEVICE_BACKEND=fastiron
    DEVICE_MODEL=US48PRO
    DEVICE_MODEL_DISPLAY=USW-Pro-48-PoE
    DEVICE_SYSID=60263
    FASTIRON_HOST=192.0.2.10
    FASTIRON_USER=dragoman
    FASTIRON_UPLINK=25
    FASTIRON_PORTS=1/1/1-24,1/2/1-8
    FASTIRON_APPLY=0

`FASTIRON_PW` and `FASTIRON_ENABLE_PW` go in the secrets file (`examples/icx.env`). The agent logs its port map:

    fastiron: UniFi ports 1 to 32 are 1/1/1, 1/1/2, ... 1/2/8

Without `FASTIRON_PORTS` it holds every port but the stacking ones. **Map no more ports than the model has.** UniFi takes no settings
for a port its model does not have. Up to 0.27.0 dragoman tagged the networks on such a port; now
it leaves the port as it is and says so in the log. The other settings are in `docs/deploy.md`.

| Setting | What the agent does |
|---|---|
| `FASTIRON_READ_ONLY=1` | shows the switch. The controller is offered no VLANs; its config is compared and the differences are logged |
| neither (the default) | a dry run: the controller is offered VLANs, and the log has every command the agent would send |
| `FASTIRON_APPLY=1` | changes the switch, if it runs FastIron 08.0.95 |

Set `FASTIRON_UPLINK` to the UniFi number of the port that leads to your router. Without it the agent takes the port with the
most clients, which may be one with an access point: the controller then draws the switch behind that.

**Take a model with at least as many ports as the switch.** An ICX7250-24P has 24 copper ports and eight SFP+, and no UniFi switch has the same.
As a USW Pro 48 PoE, which has 52, all 32 can be set in UniFi. It draws only the 32, with the last eight marked SFP. As a USW Pro 24, which has 26, six
SFP+ ports have to be left out: they keep working on the switch, but UniFi neither shows nor changes them. An ICX with 48 copper ports and eight SFP+ has more ports
than the USW Pro 48 PoE; leave four out with `FASTIRON_PORTS`.

UniFi keeps its settings by port number, so before you map a number to another port, make the settings of both the same in UniFi.

### From a USW Pro 24 to a USW Pro 48 PoE

UniFi keeps the model a switch was adopted as, so changing the settings alone is not enough. It has to be removed and adopted again, and **UniFi then
forgets the settings of its ports**. Do not leave `FASTIRON_APPLY=1` on for this. The switch itself keeps running as it is.

1. Write down what each port has in UniFi, or take screenshots. Take a backup of the switch's configuration (`show running-config`).
2. Set `FASTIRON_APPLY=0`, the three `DEVICE_MODEL` lines above and `FASTIRON_PORTS=1/1/1-24,1/2/1-8`. Leave `DEVICE_MAC` and `FASTIRON_UPLINK` as they are.
   Recreate the container and keep its volume.
3. In UniFi, remove the switch. It comes back in the list as a USW Pro 48 PoE; adopt it.
4. Set the ports in UniFi as they are on the switch. A port that carries no tagged VLANs needs Tagged VLAN Management on Block All: UniFi's default is to tag every
   network, on the new SFP+ ports too.
5. When the log says `nothing to change` or `the controller's config matches`, go on with step 4 of "Trying it safely".

## What it shows

| In the controller | From |
|---|---|
| ports: link, speed, duplex, disabled, name, traffic, errors | `show interfaces` |
| spanning tree: forwarding or blocked | `show interfaces` |
| clients per port and VLAN | `show mac-address` |
| link aggregation members, LACP state and partner *(next release)* | `show interfaces brief`, `show lag` |
| neighbours in the topology | `show lldp neighbors detail` (needs `lldp run` on the switch) |
| the switch's own chassis MAC for the topology (`service_mac`) | `show lldp local-info` |
| uptime | `show version` |
| CPU use (five-second average across cores) *(next release)* | `show cpu` |
| dynamic memory used and total, summed across stack units *(next release)* | `show memory` |
| hottest current temperature, warning status and fan presence *(next release)* | `show chassis` |
| SFP and SFP+ type, vendor, revision, part and serial number *(next release)* | `show media`, `show media ethernet <port>` |
| module temperature (°C), transmit and receive power (dBm), laser bias current (mA) *(next release)* | `show optic <port>` |
| PoE, with `FASTIRON_POE=1` | `show inline power` |

`show media` can identify a module even with the link down. The agent reads it on each poll, dropping details for
removed or changed types at once. It reads details for one populated, mapped cage per poll, with four seconds for
the extra login and its commands together. Closing a stalled SSH channel and connection can take another five
seconds each. A failed read drops only that cage's details, not its neighbour's or the port readings.
Each cage is due again after five minutes. On switches with many cages it can take longer to see a replacement of
the same type: a first pass over 48 populated cages takes 48 polls. The agent never turns optical monitoring on.

On an ICX7150-C12P running 08.0.95sT213, `show lldp local-info` gave the same chassis MAC on all 16 ports.
The agent sends it as `service_mac` so UniFi can match what neighbours report without changing `DEVICE_MAC`.
The agent asks until it gets one unambiguous MAC, then stops asking. Restart the agent if the chassis MAC changes.
It still reads neighbours on every poll.

On a UDM Pro running Network 11.1.65 with a development build of the agent, the controller's `service_mac`
matched that ICX's advertised chassis MAC. The topology showed one switch under the UDM Pro with wired clients
beneath it. The device panel showed the uplink to port 11 of the UDM Pro.

The agent leaves out MACs learned on `FASTIRON_UPLINK` (including other members of its link aggregation).
Otherwise, clients elsewhere on the network, including Wi-Fi clients, can appear wired to that port in UniFi.
A guessed uplink still shows its clients. LLDP neighbours are reported separately, including a UDM Pro that
advertises its chassis MAC as a locally assigned ID. The port ID can be a different MAC.

The clients of a link aggregation are shown on its first port with a link. Only mapped members count in the port
table. A dynamic group's `lacp_state` needs an operational reading for each mapped member: a link can be up but
not bundled. The partner is shown only when the active members give one unambiguous MAC. Static groups and groups
without a complete answer still show membership. After a poll with no mapped members the agent skips `show lag`
until it sees a group again, so a new group's LACP state can take one more poll. This does not enable LAG changes.

A command the switch refuses leaves its part empty and is logged once.
The agent reports overheating support only when it can compare a current temperature
with its own warning level, not another unit's. This reading does not hold configuration changes after an upgrade.
Fan speed steps aren't percentages, so it leaves out fan speed. The spanning-tree root port is not read.
It reads the switch before every inform, about every 15 to 35 seconds as the controller asks, over a new login each time: the
controller works the traffic rates out from the counters of two informs, and shows 0 when they have not moved.

## PoE

`FASTIRON_POE=1` shows which ports have PoE, the watts each draws and the switch's budget. UniFi then also offers PoE Off and Power
Cycle, and cannot leave them out. With `FASTIRON_APPLY=1` they work ("What it sets"). Without it **they do nothing**, though the controller
accepts them: a device you power-cycle there keeps running, and the agent logs each one it did not do. That is why it is off by default.

Every PoE port is shown as PoE+ (802.3at), also one that can do more. Voltage and current are not in the switch's answer and are left
out; the class is reported, but Network 10.6.109 did not show it anywhere we looked. A switch without PoE, or one that
refuses the command, is shown as without the setting.

## Where the agent may run

> **After a lockout, only turning the switch off and on brings it back.** By itself the agent protects **only the uplink**: its
> link, its untagged VLAN and the VLANs the switch has an address in. Every other port is the controller's to change.

So the machine that runs the agent, the UniFi controller, and everything between them and the switch must reach the switch through
the uplink (`FASTIRON_UPLINK`), in a VLAN that stays on it. If one of them has to be on another port, name that port in
`FASTIRON_PROTECT`, e.g. `FASTIRON_PROTECT=3,5-7`. A config that would change anything on it (VLANs, name, off or on) is then refused
whole, with the reason in the log. A new network in UniFi is a change too: it is tagged on every port that allows all VLANs.

## Trying it safely

1. Run it with `FASTIRON_READ_ONLY=1` and compare what it shows with the switch.
2. Take a backup of the switch's configuration (`show running-config`), save it on the switch (`write memory`), and make sure that
   you can get to the switch to turn it off and on: that brings back what was saved last.
3. Take `FASTIRON_READ_ONLY` out: a dry run. The log must say `nothing to change`, or `the controller's config matches`. If it says
   `HOLDING`, set the ports it names in UniFi as they are on the switch, or set `CONTROLLER_URL` and the agent does it
   (`docs/seed.md`). VLANs that are only on the switch have to be made as networks in UniFi first.
4. In UniFi, change the VLAN of **a port that does not matter, with nothing plugged in**. Read the `would send` lines in the log.
5. Set `FASTIRON_PROTECT` to every port but that one, the uplink included, then `FASTIRON_APPLY=1` and `FASTIRON_SAVE=0`. Every change
   is then gone after the switch is turned off and on.
6. After the change compare `show running-config vlan` with UniFi. When you trust it, take `FASTIRON_SAVE` and the other ports out.

## What it sets

| UniFi | On the switch |
|---|---|
| native VLAN | `untagged ethernet` in the VLAN, after `no untagged ethernet` in the old one. The default VLAN needs no command |
| tagged VLANs | `tagged ethernet`, `no tagged ethernet` |
| no native VLAN, only tagged ones | `no untagged ethernet` in the default VLAN |
| a new network | `vlan <id> by port`, without a name, with the spanning tree of the default VLAN |
| IGMP snooping of a network | `multicast active` in the VLAN if UniFi has the querier on, `multicast passive` if not. `DEVICE_FEATURES_OFF=igmp-snooping` leaves the switch's own setting alone |
| bridge priority | `spanning-tree 802-1w priority` in every VLAN that has spanning tree on |
| port name | `port-name`, up to 64 characters, without `!` and `|`. A port with UniFi's default name keeps the switch's |
| port disabled | `disable`, `enable` |
| speed and duplex *(next release)* | `speed-duplex`, `no speed-duplex` for the port default |
| storm control *(next release)* | `broadcast limit`, `multicast limit`, `unknown-unicast limit` in packets per second |
| egress rate limit *(next release)* | `rate-limit output shaping` in kbit/s |
| spanning tree off on a port | `no spanning-tree` |
| edge port, BPDU guard | `spanning-tree 802-1w admin-edge-port`, `stp-bpdu-guard`. "Auto" and "disabled" are both the switch's default |
| loop protection | `loop-detection` |
| port isolation | `protected-port` |
| PoE, with `FASTIRON_POE=1` | `inline power`, `no inline power`. A priority or limit on the port stays until it is switched off, and is then gone |
| Power Cycle | `no inline power` for 5 seconds, then the port's own `inline power` line again |
| Re-enable, for a port that BPDU guard or loop protection closed | `disable`, `enable` |
| Reset Stats | `clear statistics` |

**Spanning tree is never switched on or off in a VLAN.** An ICX runs one for each VLAN and UniFi knows one for the switch, so each VLAN keeps
what it has. The agent compares the bridge priority of the default VLAN, or of the first with spanning tree, and sets all of them.

**The default VLAN is not tagged on a port.** UniFi asks for it on a port with another native VLAN that allows all VLANs. An ICX cannot tag its
default VLAN, so the agent leaves it out and says so in the log. `default-vlan-id` on the switch makes another VLAN the default one.

**Speed and duplex:** On Gigabit Ethernet the agent accepts 10 and 100 Mbit/s, full or half duplex (full only on the
ICX7150 and ICX7250 copper uplink ports). On 10 Gigabit Ethernet it accepts 1 and 10 Gbit/s full duplex. Check the
[08.0.95 speed matrix](https://docs.ruckusnetworks.com/prod/ruckus-docs/fastiron-08095-managementguide/$/Auto-negotiationGUID-7B114C5B-E719-4E86-B7C5-55D683D94DB72en-US)
for your port and optic. **A wrong speed can take a link down.** Match both ends. The agent refuses a speed change on
`FASTIRON_UPLINK`, including a return to Auto.

Network 10.6 omits `autoneg` on Auto. For a named port the agent then clears only a speed it set itself during this
adoption and that the port still has. It remembers those settings across restarts. If the speed was set by hand,
the log says how to clear it on the switch. An explicit `autoneg=enabled` also clears a supported speed set by hand.
A mode the agent cannot restore, such as `1000-full-master`, stays as it is. The agent refuses a request to change
that port's speed, but can still change its other settings and the other ports.

**Traffic limits** depend on the [family](https://docs.ruckusnetworks.com/prod/ruckus-docs/fastiron-08095-featuresupportmatrix/$/FIRateLimitingandShapingGUID-1C0DC7F2-8002-4CBA-A1E9-F9C66B1AF1CC8en-US)
in `show version`. The agent offers packet storm control on ICX7150, 7650, 7750 and 7850; egress shaping on
ICX7150, 7250, 7450, 7650 and 7850. Neither is offered on unknown or mixed families. An empty `show version` keeps
the last capabilities, but the agent still needs a fresh version before writing. Storm control takes 1–8,388,607
packets/s per traffic class, not percentages. The [port shaper](https://docs.ruckusnetworks.com/prod/ruckus-docs/fastiron-08095-trafficguide/$/RateshapingconfigurationnotesFIGUID-BCFF81D1-E75C-4E8C-BB05-0A496474CBCA7.1.1en-US)
rounds up in steps of 8 kbit/s up to 999,936 on gigabit ports and 128 up to 10,000,000 on 10G ports.
On other port types, including 2.5G, it logs that the egress limit stays as it is and still applies other changes.

Limits on `FASTIRON_UPLINK` cannot be changed. A storm policy replaces all three classes on that port. When UniFi
omits a limit on a named port, the agent clears only a setting it made during this adoption and that still matches.
It logs manual limits it keeps, including storm control in kbit/s, which it cannot restore. To keep both kinds of limit
under manual control, set `DEVICE_FEATURES_OFF=storm-control,egress-rate-limit`.

Not translated, and not offered to the controller: link aggregation, jumbo frames, Restart. VLANs that
UniFi does not have stay on the switch. The controller still shows some of these settings, and shows them as applied.

A config is refused whole, with the reason in the log, when

- the switch does not run FastIron 08.0.95. Before 08.0.80 a port with tagged and untagged VLANs is set up in another way (`dual-mode`);
  09 and 10 were not looked at;
- the agent does not know the uplink for sure: `FASTIRON_UPLINK` is not set, or that port has no link;
- it would switch the uplink or its PoE off, change its untagged VLAN, take a VLAN from it in which the switch has an address, take it out of spanning
  tree, or put BPDU guard, loop protection or isolation on it; or it would change a port in `FASTIRON_PROTECT`;
  When no VLAN on the switch has an address (`router-interface`, `management-vlan`), the agent cannot tell which one it is managed in and
  takes none from the uplink. So **after you delete a network in UniFi, nothing more is applied** until you take that VLAN off the uplink on
  the switch yourself: `vlan <id>`, `no tagged ethernet <port>`;
- a mapped port is in a link aggregation or is a stacking port (map the others with `FASTIRON_PORTS`), or UniFi puts one in an
  aggregation;
- a port would have no VLAN at all;
- the same config failed on the switch before.

## After an upgrade

A version that offers UniFi more than the one before it (up to 0.17.1 this backend only showed the switch; `FASTIRON_POE` counts too) asks
the controller for a new config, and holds it like the first one after an adoption: nothing is sent until it matches the switch. So
UniFi's defaults cannot replace settings that were made on the switch. The log names the ports that differ.

## Applying

- Before the first command the settings are read again. If they are not the ones that were compared, nothing is sent.
- VLANs are made first, and a port that is disabled goes off first. **A port that changes its untagged VLAN is in the default VLAN for a
  moment**, as an ICX refuses a second untagged VLAN.
- After the last command everything is read back over a new login. Only when it is right is it saved (`write memory`), unless
  `FASTIRON_SAVE=0`. Saving stores everything the switch runs, including changes made by hand and not saved. No answer, or one with
  "done" in it, counts as saved; any other is logged as a warning to save by hand.
- When it is not right, or the switch refused a command, the ports are put back as they were, the VLANs just made are deleted, and
  nothing is saved. The same config is not sent again until it is changed in UniFi.
- When the switch cannot be reached, nothing is saved and the log says that turning it off and on brings its saved settings back. The
  agent remembers the change, also when it is restarted, and finishes or undoes it before anything else. VLANs that the old settings
  need and that were lost with the restart of the switch, as they were not saved, are made again.
- Every minute the settings are compared again. What was changed by hand is set back to UniFi's, at most every 10 minutes.

In a dry run, and with `FASTIRON_READ_ONLY=1`, the code sends no command but `show ...`, `enable` and `skip-page-display`. The
read-only mode offers the controller no VLANs and compares its config with the switch: BPDU guard and spanning tree too, if the config
mentions them.

## Proven, and not

The parsers read whole recordings published by the ntc-templates project (`NOTICE`): `show interfaces` of a 24-port
switch and of a stack, `show interfaces brief` of five switches, MAC tables in both layouts, LLDP neighbours, VLANs and
versions. Every port, address and neighbour in them is found, and where two commands of one stack show the same 84
ports, they agree on link, state and speed. The SSH login, with 08.0.30's algorithms, `enable`, the pager and a changed host key,
ran against a small SSH server (`tests/test_fastiron.py`).
The same server supplied made-up `show lag` rows in the FastIron command reference's layout. With those rows on
a simulated C12P, self-hosted Network 10.6.109's device record showed both ports in group 1, port 3 active at 1 Gbit/s,
port 4 inactive and the partner's system ID. It returned `aggregated_by: false` even on port 4, where the inform
sent 3. The real C12P had no group configured; LACP state and partner have not been checked with a live peer.

On a real ICX7250-24P (08.0.95q, dragoman's first ICX, reported in #57 by @Barrel0Memes97) with a self-hosted UniFi OS Server: the
login, adoption, the port map, links and speeds, clients, traffic totals and, since 0.17.0, traffic rates. The parsers read its
`show inline power` and `show lldp neighbors detail` right.

PoE was read from the output of that switch and from two samples in Ruckus's manuals (08.0.30 and 08.0.70).
On an ICX7150-C12P on 08.0.95sT213, `FASTIRON_POE=1` read 12 PoE ports and a 124 W budget. No sample shows one
denied power, or a stack of several units.

On the ICX7150-C12P, `show media` identified both passive 10G cables and the per-port readings gave their vendors,
revisions, parts and serial numbers. Optical monitoring was off. The single-channel optical readings were tested with
made-up values in the layouts of the FastIron 08.0.95 command reference and monitoring guide, not with a live optic.
On self-hosted Network 10.6.109 the adopted C12P simulator's device record held the type and identity of both modules.
With sample readings on port 15 it also held 24.5 °C, −3.4 dBm out, −5.6 dBm in and 7 mA there, and none on port 16.

On the ICX7250-24P @Barrel0Memes97 moved an unused port from the default VLAN to another and back from UniFi (with `FASTIRON_SAVE=0`). The switch
took the commands, dragoman read both changes back as right, and `show running-config vlan` after the first showed that port moved and no
other VLAN changed. Nothing was saved on the switch.

They then tagged three existing VLANs on its uplink, a copper port, from UniFi, also with `FASTIRON_SAVE=0`. dragoman read the change back as
right, `show running-config vlan` shows the three on that port and nothing else changed, and the switch stayed reachable.

As a USW Pro 48 PoE the same switch shows all 32 ports. They moved an empty SFP+ port, 1/2/8, to another VLAN and back from UniFi, and gave it a
name with saving on: the name was still there after a restart of the switch. `write memory` prints nothing on it.

With `FASTIRON_POE=1` they used Power Cycle on a port with a camera, which restarted, and then set the port's PoE to Off and back on. dragoman
read both of those back as right, and the camera lost its power and got it again.

The simulated ICX7250-24P (`tests/fastiron_sim.py`) has been tried with every kind of port changed to every other, refused
commands, lost connections, a restart of the switch and of the agent. The commands are from Ruckus's guides for 08.0.80 and 08.0.90, and
those for VLANs are also in a Terraform provider used on real ICX7250 and ICX7150 switches on 08.0.95 (pgehres/terraform-provider-fastiron-icx;
none of its code is here). The simulated switch was also adopted by a self-hosted controller (Network 10.6.109), which set and
took back the port settings other than speed, duplex and traffic limits, a Power Cycle and Reset Stats. IGMP snooping, the bridge priority and Re-enable were tried without a
controller. The same went well for a switch adopted read-only on an earlier configuration and then switched to `FASTIRON_APPLY=1`.

The USW Pro 48 PoE and the change to it from a USW Pro 24 ran against the simulated ICX7250-24P, with Network 10.6.109: the switch's VLANs stayed as they were until a
VLAN was changed on 1/2/8, and then only that changed. On Network 11.1.65, dragoman's simulated switch with the same 32 ports took a name on every one, a VLAN on the last
and PoE Off as that model.

Run `python -m tests.fastiron_sim --model ICX7150-C12P` for the compact switch instead (SSH on `127.0.0.1:2022`,
login `reader`, password `secret`). Use `FASTIRON_UPLINK=16` and `FASTIRON_POE=1`. Ports 1–12 have PoE, 13–14 are
copper without PoE and 15–16 are 10G SFP+. Port 5 draws power and port 16 has an LLDP neighbour. The simulator
uses sample health readings and models configuration changes, not packet forwarding or electrical power delivery.
On a self-hosted Network 10.6.109 controller the simulated C12P as a USW Pro Max 16 PoE showed 69 °C and
53.2% memory use in the device panel. Turning PoE off on port 5 and back on brought its reading back to 2.50 W.
On the same controller version, setting port 3 of the simulated C12P to 100 Mbit/s full duplex and back to Auto
sent `speed-duplex 100-full` and `no speed-duplex`. Both changes were read back and saved. On the real C12P,
a dry run read 14 copper ports on Auto and two optic-based ports. It did not change a speed or test negotiation.

On Network 10.6.109 a 300 packets/s broadcast limit and 8,000 kbit/s egress limit on port 3 of the C12P simulator
were set, read back, saved and removed. On a real C12P on 08.0.95sT213 an earlier development build set and removed
those limits over SSH on a disconnected port with saving off. The running configuration matched afterwards. Neither
test measured packet loss or throughput.

Not proven on a real switch: taking a tagged VLAN off a port, new networks and the other settings in the table, changes
from UniFi on a model other than the ICX7250-24P, and FastIron 09 and 10.

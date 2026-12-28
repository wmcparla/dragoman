# On a Catalyst itself: Guest Shell (experiment)

> **An experiment that no Catalyst has run.** `dragoman-guestshell` is a starting point for somebody with a switch to try it on. It
> only shows the switch until you tell it to change it. To manage a Catalyst you need, use the container and [`docs/cisco.md`](cisco.md).

`dragoman-guestshell` runs in the Guest Shell of a Catalyst with IOS XE and connects that switch to a UniFi Network controller,
without a separate machine: UniFi shows its ports and, if you want, sets their VLANs, names and state. It is one static Go binary of about 5 MB and needs no Python. The first target is the 3850, whose
Guest Shell is a MIPS container with Python 2.7, too old for the container's agent.

It reads the switch through Guest Shell's `dohost`: `show interfaces` at every inform, `show mac address-table`,
`show lldp neighbors detail` and `show version` once a minute, and `show running-config` and `show vlan brief` when UniFi sends a
config. That code refuses to run anything but a plain `show` command. Changes go another way, the `cli` module of Guest Shell's
Python, and only as lines of a fixed list of forms ("Changing the switch").

## What stands in the way

From Cisco's [programmability guide for 16.12](https://www.cisco.com/c/en/us/td/docs/ios-xml/ios/prog/configuration/1612/b_1612_programmability_cg/guest_shell.html),
not tried here:

- **Only the management port.** On a 3850 Guest Shell uses the management VRF, and front-panel ports are not offered. The
  controller must be reachable from `GigabitEthernet0/0`, so that port needs a cable even though the switch is the one being shown.
- **Whoever runs it is an administrator.** Guest Shell runs commands with full rights. The program limits itself, but its settings
  file, its state directory and the UniFi controller must be as well guarded as the switch.
- **`dohost` needs `ip http server`**, the switch's plain HTTP server. Limit who can reach it before turning it on.
- **Space.** Guest Shell has 18 MB of its own on a 3850; the flash is there as well.
- **`guestshell destroy` deletes everything in it.** Keep the settings and the state directory on the flash.
- **Stack switchover.** The new active switch makes its own Guest Shell, and only one directory on the flash is copied between
  members. The guide does not name it. Without the state directory the switch has to be adopted again.

Not solved: starting the agent by itself after a reload.

## First: does it run at all?

The probe changes nothing, needs no settings and no controller, and answers most of what is not known. Each release has two
builds: `dragoman-guestshell-linux-mips64-softfloat`, to try first, and `dragoman-guestshell-linux-mips-softfloat`, if the switch
answers "Exec format error" or "not found" to the first. (To build them: `./build.sh dist` in `switch/`, with Go 1.27.)

With `iox` and `ip http server` configured and `guestshell enable` done, copy the file to the flash as `dragoman-guestshell` and
run it from IOS:

    guestshell run chmod +x /flash/dragoman-guestshell
    guestshell run /flash/dragoman-guestshell -probe

The flash may be `/bootflash` in the container. If programs may not run from it, copy the file to the home directory first. The
probe prints the kernel, how long each command took and what was understood of it, and no address, serial number, host name
or port description, so the output can go into a report as it is. What matters in it:

- that it starts, and with which of the two builds
- how long `show interfaces` takes: it runs about every 28 seconds
- `changing the switch`: whether Python has the `cli` module when started this way
- the media types: a multigigabit port should read `100/1000/2.5G/5G/10GBaseTX as 10GE`, a cage `... as SFP+`
- the number of ports, addresses and neighbours, against what the switch itself shows

## Then: showing the switch

Leave `mode` out for this: nothing on the switch is changed.

Copy [`switch/guestshell/dragoman.conf`](../switch/guestshell/dragoman.conf) to `/flash/dragoman/dragoman.conf`, fill it in, and
run `dragoman-guestshell` in Guest Shell. Use a test controller, or a site of its own. Adopt the switch when it shows up.

| Setting | Default | |
|---|---|---|
| `inform_url` | required | `http://<controller address>:8080/inform` |
| `mac` | required | The identity in UniFi, made for this switch: `DEVICE_MAC` in [`docs/deploy.md`](deploy.md) |
| `model`, `model_display`, `version`, `sysid` | `US48PRO`, `USW-Pro-48-PoE`, `8.0.8.17876`, none | The UniFi switch to appear as |
| `ports` | every switch port | In the order UniFi numbers them, e.g. `Gi1/0/1-36,Te1/0/37-48` |
| `uplink` | the port that is up with the most addresses | The port toward the gateway |
| `hostname`, `ip` | the switch's name, the container's address | |
| `state_dir` | `/flash/dragoman` | Holds the adoption, its key included: a secret |
| `dohost`, `python` | `dohost`, `python` | The commands themselves |
| `mode` | `show` | `show`, `dry-run` or `apply`: below |
| `protect` | none | Ports that are never changed, e.g. `Te1/1/2-4` |
| `first_push` | `hold` | `apply`: the first config overwrites the switch |
| `rollback` | `90` | Seconds the controller has to answer after a change |
| `save` | `1` | `0`: a change is not written to the startup config |

With `mode = show` **nothing set in UniFi reaches the switch.** The agent offers UniFi no features and reports each config as taken,
since UniFi would otherwise show the switch as provisioning for ever; the log says that it was not applied.

## Changing the switch

Set from UniFi: a port's untagged and tagged VLANs, its name (the description) and whether it is on. VLANs that UniFi has and the
switch lacks are made. A port without tagged VLANs in UniFi becomes a fixed access port: without `switchport mode access` in its
config a Catalyst port is `dynamic auto`, and the device on it could make it a trunk. Everything else in the config is left alone.

The agent also leaves these alone, and the log names them:

- the VLANs of a port that is routed, in a port-channel, or has a voice VLAN
- **the VLANs of a port with Native VLAN None in UniFi, whatever its tagged VLANs.** UniFi shows the config as applied all the same, while
  the port keeps the VLANs it had (`NOT DONE` in the log). To take a port off a network, give it another native VLAN or disable it.
- the dynamic mode of the uplink and of the ports in `protect`

**Use a switch you can do without, have a console cable at hand, and save its config first.** Then:

1. `mode = dry-run`, with `uplink` set, and restart the agent. **Adopt the switch now**: with `apply` an adoption is refused, because
   whoever adopts it could then change it. UniFi does not show it as connected until both sides match.
2. The log lists what differs, and the commands. Change UniFi until the log says "the switch has it", port by port.
   A port that is still dynamic has to be changed on the switch: type `switchport mode access` on it, or let the first config do it
   with `first_push = apply`.
3. `mode = apply`, restart, and change one port that does not matter.

What keeps a change from doing harm:

- **The first config is held until it matches the switch.** After an adoption UniFi sends its own defaults, which would put every port
  on every VLAN. The same goes after Forget (which also undoes a change that still waits for its confirmation), after a change of `ports`, and when coming from `show`.
- **The uplink is never turned off and keeps its untagged VLAN.** Such a config is refused whole, as is one that would change a port in
  `protect`. If the management port `GigabitEthernet0/0` is plugged into this same switch, put that port in `protect`.
- **Every change is read back.** If the switch did not take all of it, all of it is undone.
- **The controller must still answer after it**, within `rollback` seconds, or it is undone. An empty "nothing new" answer does not
  count, as anybody on the way could play back an old one; until a change is confirmed the controller sends the config with every answer. The agent is on the switch, so it can do
  that with the network down. If it is stopped in between, it undoes the change at its next start. A description
  comes back in plain ASCII: a letter such as `ü` is left out, and the log has the old text.
- **Only then is it saved.** Until then a reload brings back the old config. Saving writes the whole running config, also what
  somebody else changed and did not save. A config that was undone is not tried again until UniFi sends another, or the agent restarts.

Good to know: a VLAN that is on the switch but not in UniFi stays on the trunks that have it. A VLAN deleted in UniFi stays on the
switch. A port's description stays when its name is cleared in UniFi. A change made on the switch itself is not undone, and UniFi
does not see it. Not there yet: spanning tree, PoE, link aggregation, port speed, storm control, Restart and Power Cycle.

## What it shows

Ports (link, speed, duplex, disabled, media, traffic, errors, drops), clients by port and VLAN, LLDP neighbours that name
themselves by MAC, the uplink, uptime and the host name. While a neighbour sends text that looks like another neighbour, none is
shown, as the real ones cannot be told; the log says so. Not read, and so left out: spanning tree, PoE, temperature, CPU and
memory, module details, clients behind a port-channel. A stack is shown as one switch with all its ports, not as a UniFi stack.

## Proven, and not

- The MIPS and 64-bit MIPS builds ran under QEMU, with Python 2.7 and a stand-in for the switch, on UniFi Network 10.6.109 and 11.1.65:
  adoption, the ports, the held first config, a name and a VLAN, a port off and on, a change the switch did not take and its undo,
  saving, restarts and Forget.
- In the tests: a lost controller, lines refused or without effect, an answer that never came, an undo that failed at first, a stop in the
  middle of a change, and random configs with random faults.
- **Not proven: everything on a real switch.** Whether Go runs on Guest Shell's kernel (3.10 in Cisco's example), how `dohost` answers
  and how it reports an error, whether `cli.configure` goes on after a line that fails and what it says, whether `write memory` works
  that way, the load on the switch, and the layout of 16.12's output: the parsers follow recordings of other releases
  (`NOTICE`), and the multigigabit media type is as we expect it, not as recorded.

## Going on from here

- `switch/internal/iosxe`: `shell.go` runs the show commands, `parse.go` reads them, `agent.go` makes the inform, `config.go` compares a
  config with the switch, `configure.go` sends lines (its list is every form there is), `apply.go` holds, applies, confirms and undoes.
- `switch/internal/exchange`: the talk with the controller, shared with the OpenWrt agent.
- For more settings, the Python backend's translators (`agent/cisco*.py`) are what to port. A new kind of line needs its place in
  `owned`, so that it can be undone, and in the list in `configure.go`.

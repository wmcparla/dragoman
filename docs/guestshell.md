# On a Catalyst itself: Guest Shell (experiment)

> **An experiment, read-only, and no Catalyst has run it.** `dragoman-guestshell` is a starting point for somebody with the
> switch. To manage a Catalyst from UniFi, use the container and [`docs/cisco.md`](cisco.md).

`dragoman-guestshell` runs in the Guest Shell of a Catalyst with IOS XE and shows that switch in a UniFi Network controller,
without a separate machine. It is one static Go binary of about 5 MB and needs no Python. The first target is the 3850, whose
Guest Shell is a MIPS container with Python 2.7, too old for the container's agent.

It reads the switch with four commands, `show interfaces` at every inform and `show mac address-table`,
`show lldp neighbors detail` and `show version` once a minute, through Guest Shell's `dohost`. The code refuses to run
anything but a plain `show` command.

## What stands in the way

From Cisco's [programmability guide for 16.12](https://www.cisco.com/c/en/us/td/docs/ios-xml/ios/prog/configuration/1612/b_1612_programmability_cg/guest_shell.html),
not tried here:

- **Only the management port.** On a 3850 Guest Shell uses the management VRF, and front-panel ports are not offered. The
  controller must be reachable from `GigabitEthernet0/0`, so that port needs a cable even though the switch is the one being shown.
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
- the media types: a multigigabit port should read `100/1000/2.5G/5G/10GBaseTX as 10GE`, a cage `... as SFP+`
- the number of ports, addresses and neighbours, against what the switch itself shows

## Then: showing the switch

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
| `dohost` | `dohost` | The command itself |

**Nothing set in UniFi reaches the switch.** The agent claims no features, reports each config as taken, since UniFi would
otherwise show the switch as provisioning for ever, and logs that it was not applied.

## What it shows

Ports (link, speed, duplex, disabled, media, traffic, errors, drops), clients by port and VLAN, LLDP neighbours that name
themselves by MAC, the uplink, uptime and the host name. Not read, and so left out: spanning tree, PoE, temperature, CPU and
memory, module details, clients behind a port-channel. A stack is shown as one switch with all its ports, not as a UniFi stack.

## Proven, and not

- The MIPS and 64-bit MIPS builds pass the tests under QEMU, and there they were adopted by UniFi Network 10.6.109 and 11.1.65,
  showed their ports and uplink, went on after a restart and were forgotten again. The switch was a script that answers with made-up output.
- **Not proven: everything on a real switch.** Whether Go runs on Guest Shell's kernel (3.10 in Cisco's example), how `dohost`
  answers and how it reports an error, the load of the commands on the switch, and the layout of 16.12's output: the parsers
  follow recordings of other releases (`NOTICE`), and the multigigabit media type is as we expect it, not as recorded.

## Going on from here

- `switch/internal/iosxe`: `shell.go` runs the commands, `parse.go` reads them, `agent.go` makes the inform.
- `switch/internal/exchange`: the talk with the controller, shared with the OpenWrt agent.
- Changing the switch is left out on purpose. It needs a way back when a change cuts the agent off: the Python backend has
  one, and its translators (`agent/cisco*.py`) are what to port.

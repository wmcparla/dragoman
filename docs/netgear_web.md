# Netgear GS308Ev4 backend

> **Showing works. Changing is a starting point**, and off by default. It has run on one real GS308Ev4 on firmware V1.0.1.3, where an unused
> port was changed from UniFi Network 10.6.111. The undo has run against an emulated switch only.

`DEVICE_BACKEND=netgear_web` shows a Netgear GS308Ev4 in the controller, through its web page: it has no SNMP, API or command line.
[The setup command](setup.md) asks for what it needs and writes the files. By hand, use `examples/netgear_web.env`, with `NETGEAR_WEB_PW` in the secrets file. Name the port that leads to your router in
`NETGEAR_WEB_UPLINK`: the switch shows nothing the agent could tell it from.

It reports link, speed, duplex, port names, and the bytes and CRC errors of each port, so the controller shows traffic rates. The switch
has no MAC table, LLDP, packet counters or uptime on its page. So the controller cannot say which client is on which port, and the uptime
it shows is the agent's.

- **The agent logs in about every 30 seconds for two seconds**, and logs out. The switch lets a few users in at a time (four on the one tried;
  Settings, "HTTP Configuration"), so you can stay on its page.
- **The password is not safe on an open network.** The page is plain HTTP. Only a hash of the password is sent, but the number it is
  mixed with was the same every time on the switch tried, so whoever reads the hash can log in with it. Use a password that is used nowhere
  else, and keep the switch's address in a management network.
- **After a refused login the agent waits ten minutes**, as the switch locks the login after wrong passwords. While it says that it is
  locked, the agent sends no password. When it has too many users, the agent tries again after a minute.

## VLANs

The VLANs of a port are the controller's own setting: it never takes them from a switch, so after adoption every port there has the
defaults. These settings show the switch's own:

- **`CONTROLLER_URL`** and its login ([seed.md](seed.md)): the agent writes the ports as they are on the switch into the controller.
  This is enough for Access ports.
- **`NETGEAR_WEB_SHOW_VLANS=1`**, for Trunk ports too: the agent then claims VLANs, without which the controller refuses a port with
  no untagged VLAN. The price is a control that does nothing: a VLAN changed in the controller looks applied there and is only
  logged here. `NETGEAR_WEB_APPLY=1` claims them too, and makes the control work.

Of the switch's five VLAN modes the agent reads two:

| Mode on the switch | Read as |
|---|---|
| Basic 802.1Q VLAN | an Access port: untagged in its VLAN. A Trunk port: tagged in all VLANs, nothing untagged, as the manual has it |
| No VLANs | every port untagged in VLAN 1 |
| Advanced 802.1Q VLAN, Basic and Advanced Port-Based VLAN | not read, and the log says so. The rest works |

## Changing the switch

`NETGEAR_WEB_APPLY=1` lets the controller change it. The first config after that is held until it matches the switch
([seed.md](seed.md)); without `CONTROLLER_URL` you set the ports in the controller as they are on the switch yourself.

> **The switch keeps a change at once.** Turning it off and on does not bring the old settings back after a lockout.

| UniFi | Switch |
|---|---|
| native VLAN, no tagged ones | an Access port in that VLAN |
| no native VLAN, all networks tagged | a Trunk port |
| a network whose VLAN the switch does not have | a new VLAN, named `VLAN70`. None is ever deleted, as every trunk is in it |
| port name | the port's name, up to 16 characters. Not the uplink's |
| port disabled | Speed "Disable"; the port keeps its VLAN. Enabled again its speed is "Auto" |

Basic 802.1Q mode has nothing else. **A config with any other port is refused whole**, with the reason in the log: a native VLAN together
with tagged ones, which is the controller's default for a port, or a trunk with only some VLANs. The same goes for:

- anything that would change the uplink, or a port in `NETGEAR_WEB_PROTECT`, e.g. `2,6-7`. The machine that runs the agent, the controller,
  and everything between them and the switch must be reached through the uplink or one of those ports
- another VLAN mode: the agent never changes the mode, as that deletes every VLAN. Choose Basic 802.1Q VLAN on the switch's page
- a link aggregation that has a link, and VLAN ids above 4093

The switch has one form for the VLANs of all ports, and one for all settings of a port. So the agent reads the pages again before each form,
and sends nothing when somebody changed the switch since the comparison. Afterwards it reads back what it sent. When that is not right:

- it puts back only the settings it sent, and none that somebody changed since. What happens on other ports undoes nothing
- in another VLAN mode, or with a link aggregation, it sends nothing more and logs the old settings
- when the switch refuses the login just then, as with too many users, the agent looks again after the pause and undoes the change only if it
  did not work. Until then it sends nothing else. A restart of the agent forgets this

The page asks you to wait after a change of a port that has a link: its name or state may interrupt that link for a moment.

Not translated: speeds, rate limits, flow control (they stay as they are), loop prevention, IGMP snooping, link aggregation, Restart.

## What it has run on

A GS308Ev4 on V1.0.1.3 with four ports up, in Basic 802.1Q mode: model, link, speed, names, counters over 4 GB and VLANs were read, and
compared with the switch's own page. From the controller, a port without a link got another VLAN, became a trunk, got a name, was switched
off and on, and got its old settings back. Each change was on the switch 18 to 40 seconds later, and the other ports kept their settings.
The agent also made a new VLAN there, without the controller: it read back in 8 seconds, every port kept its settings, and the switch and two
machines on its trunk ports answered every ping. It was deleted again with a script, not by the agent.

Not tried: changing a port that has a link, the undo (tested against a stand-in only), newer firmware, a port at half duplex, and other
models. A GS108Ev4 has the same pages in [py-netgear-plus](https://github.com/foxey/py-netgear-plus)'s captures.

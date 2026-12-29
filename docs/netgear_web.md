# Netgear GS308Ev4 backend

> **A starting point, read-only.** It has run on one real GS308Ev4 on firmware V1.0.1.3. It never changes the switch.

`DEVICE_BACKEND=netgear_web` shows a Netgear GS308Ev4 in the controller, through its web page: it has no SNMP, API or command line.
Use `examples/netgear_web.env`, with `NETGEAR_WEB_PW` in the secrets file. Name the port that leads to your router in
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
defaults. Two settings show the switch's own:

- **`CONTROLLER_URL`** and its login ([seed.md](seed.md)): the agent writes the ports as they are on the switch into the controller.
  This is enough for Access ports.
- **`NETGEAR_WEB_SHOW_VLANS=1`**, for Trunk ports too: the agent then claims VLANs, without which the controller refuses a port with
  no untagged VLAN. The price is a control that does nothing: a VLAN changed in the controller looks applied there and is only
  logged here.

The controller's config is only compared and logged, never sent. Of the switch's five VLAN modes the agent reads two:

| Mode on the switch | Read as |
|---|---|
| Basic 802.1Q VLAN | an Access port: untagged in its VLAN. A Trunk port: tagged in all VLANs, nothing untagged, as the manual has it |
| No VLANs | every port untagged in VLAN 1 |
| Advanced 802.1Q VLAN, Basic and Advanced Port-Based VLAN | not read, and the log says so. The rest works |

## What it has run on

A GS308Ev4 on V1.0.1.3 with four ports up, in Basic 802.1Q mode: model, link, speed, names, counters over 4 GB and VLANs were read, and
compared with the switch's own page. Not tried: newer firmware, a port that is off or at half duplex, and other models. A GS108Ev4 has the same
pages in [py-netgear-plus](https://github.com/foxey/py-netgear-plus)'s captures.

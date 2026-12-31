# MikroTik full SwOS backend

> **Showing and changing work on a CRS328-24P-4S+** with SwOS 2.20 that carries its owner's home network (#171), adopted by a UniFi
> Cloud Gateway Fiber. A CSS106-5G-1S has been read and changed too, its VLANs not yet from a controller ([CSS106](#css106)). Start in dry run.

`DEVICE_BACKEND=swos_full` shows a MikroTik on full SwOS (CRS3xx, CSS3xx, CSS106) in the controller, over the API its own web page
uses. **It does not change the switch** unless `SWOS_APPLY=1` is set: it sends GET requests only, and refuses anything else before
it opens a connection. For
SwOS Lite see `docs/swos.md`, for RouterOS `docs/routeros.md`.

## Running it

[The setup command](setup.md) asks for what it needs and writes the files. By hand, `examples/mikrotik-swos-full.env` is a whole example:

    DEVICE_BACKEND=swos_full
    DEVICE_MODEL=USPH24P
    DEVICE_MODEL_DISPLAY=USW-Pro-HD-24-PoE
    DEVICE_SYSID=60786
    SWOS_HOST=192.0.2.10
    SWOS_USER=admin
    SWOS_UPLINK=27
    SWOS_POE_BUDGET=450

`SWOS_PW` goes in the secrets file. SwOS has HTTP only: digest authentication keeps the password itself off the network, but
the settings are readable on it. A switch without a password works too (`SWOS_PW=`), with a warning at every start: anybody who
reaches such a switch can change it.

Leave `SWOS_APPLY` at `0` to only watch the switch.

## What it shows

| In the controller | From SwOS |
|---|---|
| link, speed, duplex, name, on or off | `link.b`: `lnk`, `spd`, `dpx`, `nm`, `en` |
| which ports are SFP+ | `link.b`: `prt`, `sfp`, `sfpo` |
| traffic | `stats.b`, or `!stats.b` where the switch has that instead: low and high words added up |
| errors | the same page. Received: `rte`, `rfcs`, `rae`, `rr`, `fr` (MAC and FCS errors, jabber, runts, fragments). Sent: `tur`, `tec`, `tlc` (underruns, excessive and late collisions). Dropped: `rov` (overruns) |
| flow control in use, each way | `link.b`: `tfct`, `rfct` |
| SFP module: vendor, part, revision, serial number; with diagnostics also temperature, voltage, current and light | `sfp.b`: `vnd`, `pnr`, `rev`, `ser`, `tmp`, `vcc` (mV), `tbs` (mA), `tpw` and `rpw` (0.1 µW, sent as dBm) |
| MAC addresses, each in its own VLAN | `!dhost.b`: `adr`, `vid`, `prt` |
| spanning tree | `rstp.b`: `ena`, `role`, `cst`, `edge`, `lrn`, `fwd` |
| PoE mode, power, voltage, current | `poe.b`: `poe`, `poes`, `pwr` and `volt` (tenths), `curr` (mA) |
| uptime, temperature | `sys.b`: `upt` (hundredths of a second), `temp` |

The counters are named as on the switch's own Errors page. They run since the switch started, and the controller lowers a port's
score for good once one of them is not 0. A received power of -40 dBm means no light. SwOS does not say which standard a module
follows (10GBASE-SR and so on), so that is not shown.

PoE is shown with `SWOS_POE_BUDGET` set, from the switch's data sheet. The controller then also offers to change it; that is
only logged without `SWOS_APPLY=1`. A port set to "on" has no equivalent in UniFi and is shown without PoE.

Names, VLANs, spanning tree and PoE set in the controller are compared with the switch, and the differences are logged. UniFi
shows such a setting as applied although it reaches the switch only with `SWOS_APPLY=1`.

### VLANs in the controller

The VLANs of a port are the controller's own setting: it never takes them from a switch, so after adoption every port there has
the defaults, whatever the switch does. By default the backend claims no VLANs, and the controller then refuses them for a port
(`api.err.VlanManagementOptionsUnsupportedByDevice` on Network 11).

With `SWOS_SHOW_VLANS=1` it claims them. The ports can then be set in the controller as they are on the switch, by hand or with
`CONTROLLER_URL` (`docs/seed.md`), and the log names each port that differs. The price is a control that does nothing: a VLAN
changed in the controller looks applied there and is only logged here, until `SWOS_APPLY=1` is set.

## Changing the switch

With `SWOS_APPLY=1` the controller's port names, on or off, VLANs, spanning tree per port and PoE (auto or off) are written to the
switch, and a PoE port can be power-cycled. Save a backup on the switch's System page first, and keep every port but a spare one
in `SWOS_PROTECT` until you trust it.

- **SwOS undoes nothing by itself.** A change that cuts the agent off stays until somebody reaches the switch another way, in the
  worst case with a factory reset. So `SWOS_UPLINK` is required and nothing on that port is ever changed, not its name either, but
  for a new network (below). `SWOS_PROTECT` does the same for other ports: put the port of the machine the agent runs on there, and
  every switch and access point. A config that would change such a port is refused whole. So is every config while the uplink port
  has no link, as the number is then wrong.
- **A new network.** UniFi puts it, tagged, on every port that allows all networks, mostly the uplink too. So a VLAN that the switch
  does not have yet, or that the agent has added, may be added to the uplink and the protected ports as well. The VLANs they carry, and
  all their other settings, stay as they are.
- **A deleted network.** The agent takes a VLAN out of the uplink, the protected ports and the switch's VLAN table only if it added
  the VLAN itself (it keeps a list in `swos_full-vlans.json` in its state directory), the controller no longer has it, and its row
  still has the settings the agent gave it. The row goes last, once no port uses it. A VLAN made on the switch always stays.
- After an adoption nothing is sent until the controller's config matches the switch (`docs/seed.md`).
- Only ports that differ are touched. What a port has that UniFi cannot say (a mode other than strict, Force VLAN ID) stays until
  its VLANs change; the port is then made strict. A VLAN keeps its name and settings, also without members. UniFi does not send the
  names of networks: a VLAN the agent adds has none.
- VLANs are widened before a port moves and narrowed after. What was written is read back for up to 30 s, VLAN mode, "VLAN
  Receive" and Force VLAN ID included, and if it differs the pages that were sent are put back as they were read. They count as put
  back only when every setting on them reads back as before; otherwise the log warns to check the switch's web page,
  and the next try writes these ports again, until they are strict (not across a restart of the agent).
- A port whose default VLAN is 1 without being a member of it is what the controller calls "Default" there, and is left so: VLAN 1 is
  not added.
- **VLAN 1 for another port.** Moving a port to VLAN 1 ("Default") adds the row for it if the switch has none. Switching a port off and
  on in UniFi asks for that too. While the uplink or a port in `SWOS_PROTECT` has VLAN 1 as its default without being a member of it,
  such a config is refused whole, as the new row may cut that port's untagged frames off. Choose another untagged VLAN for the port, or
  first add VLAN 1 on the switch's VLAN page with the uplink and those ports in it. A row that is already there is not checked.
- A port switched off in the controller keeps its VLANs on the switch. UniFi forgets them: switched on again, the port asks for every
  VLAN, and the agent gives it them, as UniFi asks. Choose the port's VLANs again when you switch it on.
- "VLAN Receive" follows the port's VLANs when they change: "only untagged" with one untagged VLAN and no tagged ones, "any" with
  both, "only tagged" without an untagged VLAN. As long as a port's VLANs stay, its setting does too.
- After a write the switch saves its settings anew. On the real switch, writes to `rstp.b`, `poe.b`, `vlan.b` and `fwd.b` also changed the
  fixed speed (`spdc`) stored for the copper ports, to the value `link.b` had shown all along, and added three fields to `sys.b` in
  `backup.swb`. The speed is used only once negotiation is turned off.
- Not written: a PoE port that is forced on, ports in a link aggregation, the bridge priority, speeds, a tagged VLAN 1 on a port
  without an untagged VLAN.
- If a port in a link aggregation allows all networks, a new network in UniFi changes that port too, so the whole config is refused, and
  every later one with it, until the port is set to the VLANs it has on the switch or is taken out of the aggregation there.

A page is posted with exactly the fields and the order the switch's own web page uses; they are taken from the page that SwOS 2.20
serves on a CRS328-24P-4S+. That page is made for each model, so the agent writes to a CRS328-24P-4S+ or CSS328-24P-4S+ only, and
only while every setting on it looks as expected. Pages other than `vlan.b`, `fwd.b`, `link.b`, `rstp.b` and `poe.b` are never posted.

## CSS106

A CSS106-5G-1S (RB260GS) has the pages of the bigger switches with other fields, and is found by them: nothing has to be set. `DEVICE_BACKEND=swos_full`,
`SWOS_HOST`, `SWOS_USER`, `SWOS_PW` and `SWOS_UPLINK` are enough. All of "Changing the switch" holds for it as well, with these differences:

- **Tags are set per VLAN and port.** Each VLAN has "leave as is", "always strip", "add if missing" or "not a member" for every port. The agent
  writes "always strip" for the port's untagged VLAN and "add if missing" for its tagged ones. A port that keeps a VLAN keeps "leave as is" there,
  and the uplink and the ports in `SWOS_PROTECT` keep any setting they had.
  MikroTik's manual says that a VLAN's own setting counts, and "VLAN Header" on the VLAN page does not: the agent sends that one back as it was read.
- **The uplink's VLAN mode is not changed.** The switch comes with every port on "optional". A new network is added to the uplink and to the ports in
  `SWOS_PROTECT` without making them strict; every other port becomes strict once its VLANs change. On "disabled" the switch does not use the VLAN table,
  so with such an uplink a new network is refused.
- **Leave VLAN 1 in the VLAN table.** Says MikroTik's manual: with a strict port, the switch itself is only reached untagged while it is there.
- A new VLAN has "IVL" off, as "Independent VLAN Lookup" on the System page is by default. Both stay as they are on the switch.
- It has no link aggregation, and this model no PoE and no temperature: leave `SWOS_POE_BUDGET` out. Its gigabit cage is shown as SFP+.
- The CSS106-1G-4P-1S (RB260GSP) is only shown: its web page sends PoE settings with the ports, which nobody has tried.

What it sends was recorded from the switch's own web page (SwOS 2.16) when "Apply All" is pressed.

## What differs from SwOS Lite

- VLAN mode "strict" is 3, not 2 (0 disabled, 1 optional, 2 enabled).
- A port in strict mode whose default VLAN is not in the VLAN table is read as having no untagged VLAN, as on SwOS Lite. Whether
  full SwOS really drops its untagged frames is not proven: the switch this was made with has such ports with VLAN 1, and
  lists MAC addresses in VLAN 1 on three of them, the uplink included. It still does since a port that was switched off and on
  added a VLAN 1 row with only itself in it. That shows frames coming in, not that they are forwarded or answered.
- A VLAN has a name (`nm`), isolation (`piso`), learning (`lrn`) and mirroring (`mrr`) besides its members.
- Port names of 16 characters exist.

## Proven, and not

On a CRS328-24P-4S+ with SwOS 2.20: links, speeds, counters, MAC addresses, PoE and the VLANs of all ports read as in the switch's
own settings pages, and power equals voltage times current. Adopted over inform as a USW Pro HD 24 PoE. Each of the five pages
has been written there with the agent's own requests (spanning tree, PoE, an access VLAN, name and off for one empty port) and put
back; no other port lost its link. From the controller, a name, an access VLAN with its "VLAN Receive", a PoE power cycle, and a port
switched off and on again have run there. A device on a port moved to another VLAN got an address there and answered. Tagged VLANs
were taken from and added to an access point's port, and its other VLANs kept their devices. A network added to the controller came
to the uplink and three other ports, and left them and the VLAN table when it was deleted. Not proven: link aggregation, other models
and versions. Speed codes above 10G are taken from SwOS Lite.

On a CSS106-5G-1S with SwOS 2.16, by the agent's own code and without a controller: links, speeds, counters, MAC addresses, the SFP module and the VLANs
were read. On a port with nothing plugged in, these were written, read back and put back, after which every setting was as before: a name of 16
characters, spanning tree off, port off, an access VLAN that was new to the switch (tagged on the uplink at once), a trunk, and its two VLANs
changing places. A push took at most 1.4 s, and the switch missed 2 of 250 pings. With a device on that port, pinged from elsewhere in VLAN 1: no
answer with the port in another VLAN, neither as an access port nor with VLAN 1 tagged on it; every answer with VLAN 1 untagged, on a strict access port
and with a tagged VLAN next to it; none with the port off, and every one again after it was switched on. From a Network
controller, with the same device on the port: a new name, spanning tree off and on, and the port off and on again, each on the switch within 35 s.
Not proven there: a device that uses a tagged VLAN, and a VLAN change made in UniFi.

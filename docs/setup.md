# Setting up by questions

*Next release:* [the web page](web.md#setting-up) asks the same in the browser, without a terminal.

Make a new, empty folder for the switch, and run this in it:

```sh
mkdir office-switch && cd office-switch
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/out" ghcr.io/wmcparla/dragoman:latest python configure.py
```

On a Synology the commands need `sudo`: [the Synology guide](synology.md). On Unraid, use [the Apps page](unraid.md).

First prepare the switch as [its guide](../README.md#does-it-work-with-my-switch) says, and take a backup of it. Then it asks for:

1. **which kind of switch it is**
2. **its address and login.** The password is not shown as you type
3. **the port that leads to your router.** It lists the ports with their links and how many devices are behind each, and suggests one
4. **your controller's address**, and checks that a UniFi controller answers there
5. **whether dragoman may copy the switch's port settings into UniFi**, below

Then it writes `compose.yaml` and the folder `state`, and says how to start. From the next release on the container has [a web page](web.md) at port 8480; for another switch on the
same computer, change the first 8480 in its `compose.yaml`, or delete the lines with `WEB_PORT` and `ports` to have none. It only reads from the switch, writes nothing until every question is
answered, and never touches a setup that is already in the folder. Changes are off: the container shows the switch, and logs what it would do. [Turning them on](changes.md) is a command too, and [another](check.md) says what is
wrong when something is.

- **When it cannot read the switch,** it says why: nothing there, a service that is off, a refused login, encryption it does not know, or a prompt it does not know. In brackets is
  what the switch or the connection said. Send that part too when you ask for help.
- **The password** is in `state/switch.env`, which only you can read. Keep the `state` folder private, in backups too.
- **To change a setting,** edit `state/switch.env` and run `docker compose restart`.
- **A second switch** gets a folder and a container of its own: run it again there.
- **As root,** the container still runs as an ordinary user (uid 1000).

## Copying the port settings into UniFi

A switch that is new in UniFi has every port at its defaults there. Before UniFi may change the switch, each port needs the name and VLANs it has now. Say yes, and dragoman
writes them as soon as you have adopted the switch, also while changes are off. It works for ports, their names and VLANs, and what else UniFi has a setting for
([all of it](seed.md)). In UniFi it changes only this one device.

- **A UniFi console** (UDM, Cloud Gateway, UniFi OS Server) takes an API key: Integrations, "Create API Key". In some versions it is under Settings > Control Plane.
- **A self-hosted controller** takes the login of a local administrator, without two-factor sign-in.
- Setup finds the web interface, shows its certificate, tries the key, and asks for the site when there are several.
- **It names the VLANs UniFi has no network for.** Create those networks in UniFi; the ports in them are copied within a minute.
- The key or login is an administrator's, and it is kept in `state/switch.env`. When the log says that the controller's config matches the switch, you can delete the
  `CONTROLLER_` lines there and restart.

A switch read over SNMP is only shown, so there is nothing to copy.

## Which switches

Cisco Catalyst 3850 and 3650, Juniper EX and QFX (ELS), MikroTik (RouterOS 7, SwOS, SwOS Lite), TP-Link Easy Smart, Zyxel GS1200, Netgear GS308Ev4, Horaco and the like, RTLPlayground, EdgeSwitch, Brocade and Ruckus ICX, Dell N-Series,
Cisco 350 and 550 series, and others that are only shown over SNMP.

**Not yet:** Netgear ProSAFE Plus over NSDP (it depends on the container's network),
the Cisco SG200, access points, Linux bridges and HomePlug. They start from [an example file](deploy.md).

**A Catalyst or a Juniper** names more or fewer ports than it has on the front, so setup shows the list it worked out and asks whether it is right. Compare it with the
switch, uplink module and all, and type the list if it is not.

**RouterOS** gets three things more. Setup shows the ports in the switch's bridge, and you can type the list without the ones you do not want in UniFi, such as a copper
management port. The UniFi model goes by the number of ports that are left. When the switch does not take a secure connection yet, it prints the commands to prepare it. And it shows the switch's certificate before it
asks for the password; from then on the agent accepts only that one. To compare it, see the fingerprint of `rest` in `/certificate/print detail` on the switch.

## What dragoman finds itself

Without a `DEVICE_MAC`, the agent asks these switches at its first start too, so a setup by hand or on Unraid needs no more than the switch's address, login and uplink.

- **`DEVICE_MAC`:** a Ubiquiti prefix and three bytes of its own. Where the switch gives a MAC or serial number of its own, it always gets the same one; otherwise it is made up once.
- **`DEVICE_MODEL`**, its name and `DEVICE_SYSID`: the smallest UniFi switch in the agent's list with at least as many ports. An EdgeSwitch with PoE gets
  [the UniFi switch with the same ports](edgeswitch.md#running-it).
- **RouterOS:** [the ports and the bridge](routeros.md#what-it-finds-itself) as well.
- **Catalyst** (`CISCO_PORTS`): the gigabit and 10 gigabit ports, without those the switch calls "not present", which belong to uplink modules it does not have. A stack is not guessed.
- **Juniper** (`JUNOS_PORTS`): the ports it has an interface for, and the empty SFP+ cages from `show chassis fpc pic-status`. A QSFP port without an interface is left out,
  as it may be a stacking port. A virtual chassis is not guessed.

When you put another module in a Catalyst or a Juniper, set the list yourself: the one that was found is kept.

They are kept in `device.json` in the state folder and used from then on. A setting you make yourself is never replaced. When the switch refuses the login, the agent stops at
once: tried again and again, some switches lock it.

## Tested

RouterOS on two real switches with RouterOS 7.17beta4, a CRS305-1G-4S+ and a CRS326-24S+2Q+, by [@eivamu](https://github.com/eivamu)
([#200](https://github.com/wmcparla/dragoman/issues/200)): the ports, QSFP+ lanes included, were found in the right order. They stopped there; the rest, up to a switch
adopted in UniFi Network 10.6, has run on a virtual MikroTik only.

Horaco on three emulated switches that run the
vendors' firmware (V1.9, V1.9.1 and V200.1). EdgeSwitch on a real ES-24-250W, from a Synology, up to the switch adopted in UniFi. The others with made-up answers only. No other on a real switch yet:
[tell us](https://github.com/wmcparla/dragoman/issues) how it went, right or wrong.

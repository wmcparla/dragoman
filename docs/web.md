# The web page

dragoman has a page of its own in the browser: set up the switch, see its status, change its settings, turn changes on or off, try a change, and write a
report. You need no terminal for any of it.

- **It is off until you turn it on,** with `WEB_PORT` on the container. An update alone never opens a port.
- **One container, one switch, one page.** A second switch has a container and a page of its own.
- It is part of the container only, not of the agent [on an OpenWrt switch](switch.md) or [an ESP32](esp32.md).

## Starting it

Anything that can start a container from a Compose file will do, such as **Container Manager** on a Synology (Project > Create), [TrueNAS](truenas.md) or Portainer. No other setting is needed:

```yaml
services:
  dragoman:
    image: ghcr.io/wmcparla/dragoman:latest
    restart: unless-stopped
    environment: {WEB_PORT: "8480"}
    ports: ["8480:8480"]            # for a second switch: another name for the project, and "8481:8480" here
    volumes: ["state:/state"]       # the settings, the switch's password and the adoption: keep it across updates
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    sysctls: {net.ipv4.ip_unprivileged_port_start: "0"}     # so that a controller on the same computer can adopt it
volumes:
  state:
```

Then open `http://<address of that computer>:8480` and [set up the switch](#setting-up). [The setup command](setup.md) writes a Compose file with the page turned on as well.

**To add it to a container you have,** set `WEB_PORT` on the container (not in `switch.env`), publish that port, and create the container again. Nothing else changes.

## Setting up

Setup asks [the same as the setup command](setup.md): which switch, its address and login, the port that leads to your router, your controller, and whether dragoman may
copy the switch's port settings into UniFi. It only reads from the switch, keeps nothing before the last step, and leaves changes off. At the end you choose a password for the page.

- **Prepare the switch first,** as [its guide](../README.md#does-it-work-with-my-switch) says. That is done on the switch itself, on some in its own terminal.
- **A MikroTik** shows its certificate before you type the password. From then on only that one is accepted.
- **Not in the list?** Those start from [an example file](deploy.md#setting-up-by-hand). Once they run, the page works for them too.
- **A setting that is on the container itself** counts before what you type here. Setup says so when the two differ.
- **Left open, it is over after an hour,** and when somebody starts it again in another browser.

## Who can do what

| | |
|---|---|
| No switch set up yet | setup is open to everybody who can reach the page, so finish it when you start the container |
| Afterwards, everybody who can reach the page | can see the status, the ports, the log, the guided test and the report. They can change nothing on the switch, and passwords are hidden |
| With the page's password | settings, changes on or off, a restart, adopting again |

- **A saved password never goes to the browser.** You can type a new one, not read the old one. When you change the address of the switch or the controller, you type its password again.
- **After five wrong passwords** you wait, up to 30 seconds for each try.
- **The page is not encrypted.** What you type crosses your network as it does on most switches' own pages. Do not use a password you use elsewhere, and do not open the port to the
  internet. For HTTPS put a reverse proxy in front, and its name into `WEB_HOSTS`.
- **It answers to an IP address and to local names** (`nas`, `nas.local`, `nas.lan`) only, so that another website cannot reach it through your browser. Other names go into `WEB_HOSTS`.

**Forgot the password?** Press **Forgot password?** and enter the switch's own password, or its SNMP community. A container from before it had a page gets its first password the same way. When the switch has no
password, or its community is `public` or `private`, that proves nothing: delete `web.json` in the state folder, with your NAS's file manager for instance, and choose a new one.

## Status

What [`check.py`](check.md) says, and what to do about it. Below that are the switch's ports, and the log.

The container keeps running when the agent in it cannot: the page then says why, and tries again. After five starts that end at a wrong setting or a refused login it waits for you, as some
switches lock a login that is refused again and again.

## Settings

Every setting of your switch, [as in the table](deploy.md#settings). The page writes them to `switch.env` in the state folder, and starts the agent again. What is set on the container itself
is shown, and can only be changed there.

- **Accept the switch's new certificate or key:** after the switch was replaced, reset or given a new one. It is the `..._REPIN=1` of the guides, for one start.
- **Adopt again:** after the switch was removed in UniFi, or for another controller.

## Changes

The [same checks as `changes.py`](changes.md), and the list of what would change at once. When that list changes before you press the button, you are asked again.

## Trying a change

**Test** takes you through one change, on a port without a link that is neither your uplink nor protected: another name and another VLAN in UniFi, and both put back. The page itself changes
nothing. It watches what dragoman reads from the switch, so "it arrived on the switch" means that it really is there. That takes up to two minutes for each step.

A port that had no name keeps the new one on most switches, as UniFi's own name ("Port 5") does not replace one there. So dragoman suggests a port that has a name, if one is free. You can also skip the name step.

It works for the switches whose settings dragoman compares with UniFi's, with changes on: not for a Catalyst 3850 or 3650, or a switch that is only shown. The result goes into the report, without the port's number or any name.

## The report

Under **Report**: what [`report.py`](report.md) writes. Nothing is sent: you read it, and a link opens it on GitHub, filled in. There you need an account, and press Create yourself.

## Tested

On a simulated EdgeSwitch with the lab's UniFi Network 10.6.109: from an empty container to adopted, port settings copied, changes on, the guided test, and the report. The steps for a RouterOS
certificate, a UniFi console's API key and several sites have run with made-up answers only. Not on a real switch yet:
[tell us](https://github.com/wmcparla/dragoman/issues) how it went, right or wrong.

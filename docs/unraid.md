# On Unraid

The template is [`unraid/dragoman.xml`](../unraid/dragoman.xml), and `ca_profile.xml` in the repository's root is what Unraid's Community
Applications asks of a publisher. Both are read from the `main` branch.

Not affiliated with or endorsed by Lime Technology, Inc. Unraid® is a trademark of Lime Technology, Inc.

## Install

One container manages one switch. Its settings are in a file, because every brand has its own. **Make the file first:
without it Unraid cannot create the container.**

1. Read [your switch's guide](../README.md#does-it-work-with-my-switch). It says how to prepare the
   switch and take a backup, and how well that switch is supported.

2. Open Unraid's terminal and download the example for your switch. This one is for MikroTik RouterOS; for another switch
   change `mikrotik.env` to its file in [the examples](../examples).

   ```sh
   mkdir -p /mnt/user/appdata/dragoman && cd /mnt/user/appdata/dragoman
   V=$(curl -fsS https://api.github.com/repos/wmcparla/dragoman/releases/latest | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p')
   curl -fsS -o switch.env "https://raw.githubusercontent.com/wmcparla/dragoman/$V/examples/mikrotik.env"
   chmod 600 switch.env
   nano switch.env
   ```

3. In the file:
   - Set the switch's address, login name, ports and uplink.
   - Add a line with its password, such as `ROUTEROS_PW=...`. Your guide names the setting. Write it without quotes: they
     would become part of the password.
   - Change the last three bytes of `DEVICE_MAC`. It must be unique on your network and stay the same afterwards.
   - Leave the `..._APPLY` setting at `0`. That is the dry run.

4. Install dragoman from the Apps page. Fill in your controller's address and press Apply.

5. Read the container's log, then adopt the switch in UniFi. Set its ports there to match how the switch is configured now.

6. When the log shows only changes you expect, set `..._APPLY=1` in the file and apply it as below.

## After you edit the file

Restarting the container does **not** read the file again. On the Docker page click the container, choose **Edit**, change
any field and change it back, and press **Apply**.

## A second switch

Add the container again with another name, and give it its own file and folder:

- **Extra Parameters** (Advanced View): `--env-file=/mnt/user/appdata/dragoman-2/switch.env`, keeping the rest of the line
- **State folder**: `/mnt/user/appdata/dragoman-2/state`
- another `DEVICE_MAC` in the new file

## Networks

Leave the template on the bridge network. It works with a controller elsewhere on your network and with one in a container
on the same Unraid server. The controller may log in to the container on port 22 to adopt it; that is inside the
container, so nothing is published and Unraid's own SSH is not involved.

- **`br0`** (the container has its own address): needs no other settings, but nobody has tried it on Unraid yet.
- **Host**: does not work, Docker refuses the `--sysctl` in Extra Parameters there.

**Installed before 2026-12-29?** If UniFi says the adoption failed, and your controller is a container on the same server: choose **Edit**, add
`--sysctl=net.ipv4.ip_unprivileged_port_start=0` to Extra Parameters (Advanced View), set **SSH port in the container** to
`22`, press **Apply**, then remove the switch in UniFi and adopt it again.

## What was tested

On Unraid 7.4.1 with v0.24.1 (2026-12-29), with the code behind the Apps page's search and install and the Docker page's Add and Edit,
not by clicking in a browser: this template, the settings file, a missing password, and UniFi Network 10.6.109 in a container on
the same server. It adopted a simulated switch, both at the controller's own address and at a port published on the server. A port
name set in UniFi arrived, the adoption survived a restart and an Edit, and Forget worked. Not tested: a real switch from an Unraid server.

## If it does not start

| What you see | Why |
|---|---|
| `--env-file: open ...: no such file or directory` | The settings file is missing, or Extra Parameters names another path |
| The container stops after a few tries, and its log says `settings: error:` | A wrong or misspelt setting. The line names it |

Keep `switch.env` and the state folder private, in backups too: they hold the switch's password and the adoption.

Problems: [dragoman's issues](https://github.com/wmcparla/dragoman/issues).

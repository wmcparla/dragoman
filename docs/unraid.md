# On Unraid

The template is [`unraid/dragoman.xml`](../unraid/dragoman.xml), and `ca_profile.xml` in the repository's root is what Unraid's Community
Applications asks of a publisher. Both are read from the `main` branch.

Not affiliated with or endorsed by Lime Technology, Inc. Unraid® is a trademark of Lime Technology, Inc.

## Install

One container manages one switch.

1. Prepare the switch and take a backup of it, as [its guide](../README.md#does-it-work-with-my-switch) says. It also says how well that switch is supported.

2. Install dragoman from the Apps page. The defaults will do; for a second switch, another name, another port and another state folder. Press Apply.

3. Click its icon, choose **WebUI**, and [set the switch up](web.md#setting-up). Do it right away: until then the page is open to everybody on your network.

4. Adopt the switch in UniFi.

5. When it looks right there, turn changes on, on the page under [Changes](web.md#changes). Until then it is a dry run.

Is your switch not in the list on the page? Then it starts from [an example file](../examples), as the next part says.

## The settings file

The page keeps the settings in `switch.env`, in the state folder. You can write that file yourself as well, in Unraid's terminal:

```sh
cd /mnt/user/appdata/dragoman/state
nano switch.env
chown 99:100 switch.env && chmod 600 switch.env
```

Then restart the container: it reads the file at every start. Write values without quotes.

## A second switch

Add the container again with another name, another port for the web page, and a **State folder** of its own: `/mnt/user/appdata/dragoman-2/state`.

## Installed before it had a web page?

Nothing changes for you: Unraid does not change installed containers, and what you filled in on its page still counts before the settings file.

**To get the web page,** choose **Edit**, then **Add another Path, Port, Variable, Label or Device** twice: a Variable with the key `WEB_PORT` and the value `8480`, and a Port with container and host port `8480`. Press **Apply** and
open `http://<your server>:8480`. Its first password you set with the switch's password.

**The password.** What you typed on Unraid's own page is plain text on its USB stick, and its Flash Backup may upload it. To avoid that, move it to the settings file, under the name your guide gives, such as `ROUTEROS_PW=...`, and empty the field.

**With an `--env-file` in Extra Parameters,** a restart does not read that file again: choose **Edit**, change any field and change it back, and press **Apply**. To be able to restart instead,
move the file into the state folder as `switch.env`, give it to `99:100` as above, and take the `--env-file=...` out of Extra Parameters (Advanced View).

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

This page's web page field: not on an Unraid server yet, only the same options in Docker. Before it:

On Unraid 7.4.1, with the code behind the Docker page, not by clicking in a browser:

- **This page's fields and the settings file** (2026-12-29): an empty form, a TP-Link with every field filled in but no switch at the address, a
  file alone with an edit and a restart, and an installation from before the fields.
- **Adoption**, with v0.24.1 and the page before it had the fields (2026-12-29): search and install from the Apps page, Add and Edit, and UniFi Network 10.6.109 in a
  container on the same server. It adopted a simulated switch, both at the controller's own address and at a port published on the server. A port
  name set in UniFi arrived, the adoption survived a restart and an Edit, and Forget worked.

Not tested: a real switch from an Unraid server.

## If it does not start

| What you see | Why |
|---|---|
| `--env-file: open ...: no such file or directory` | An installation from before the fields: the file that Extra Parameters names is missing |
| The container stops after a few tries, and its log says `settings: error:` | A wrong or misspelt setting. The line names it |

Keep the state folder private, in backups too: it holds the adoption, and the switch's password if that is in `switch.env`.

Problems: [dragoman's issues](https://github.com/wmcparla/dragoman/issues).

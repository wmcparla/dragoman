# On Unraid

*Next release:* dragoman has [a web page](web.md) for setup, settings and changes, so you need neither the fields nor the terminal. On a container you have: **Edit**, **Add another Path, Port, Variable**,
a Variable `WEB_PORT` with the value `8480` and a Port `8480`, and **Apply**. Then open `http://<your server>:8480`.

The template is [`unraid/dragoman.xml`](../unraid/dragoman.xml), and `ca_profile.xml` in the repository's root is what Unraid's Community
Applications asks of a publisher. Both are read from the `main` branch.

Not affiliated with or endorsed by Lime Technology, Inc. Unraid® is a trademark of Lime Technology, Inc.

## Install

One container manages one switch.

1. Read [your switch's guide](../README.md#does-it-work-with-my-switch). It says how to prepare the
   switch and take a backup, and how well that switch is supported.

2. Install dragoman from the Apps page and fill in the fields. **Switch type** is the word your guide gives for `DEVICE_BACKEND`.
   Leave **Switch user name** empty where the guide has no such setting. Press Apply.

3. Read the container's log. It says which port got which number: compare that with your switch. If a setting is missing or wrong, the container stops and the log
   names it.

4. Adopt the switch in UniFi. Set its ports there to match how the switch is configured now.

5. When the log shows only changes you expect, put your switch's `..._APPLY=1` in the settings file and restart the container. Until then
   it is a dry run.

## The settings file

Most switches need none: dragoman [finds the ports and the UniFi model, and makes a MAC](setup.md#what-dragoman-finds-itself), and says in the log what it found. `switch.env`
in the state folder holds what the page has no field for:

- **turning changes on**: your switch's `..._APPLY=1`
- **a setting you want yourself**, such as another UniFi model or port list
- **a switch that is not in the Switch type list**: choose `file` there, and put all of its settings in the file, from [its example](../examples)
- **`netgear_nsdp`**: `DEVICE_MODEL`, `DEVICE_MODEL_DISPLAY` and `DEVICE_SYSID`, from its example. It also needs a **Device MAC**, under the page's advanced fields

In Unraid's terminal:

```sh
cd /mnt/user/appdata/dragoman/state
nano switch.env
chown 99:100 switch.env && chmod 600 switch.env
```

Then **restart the container**: it reads the file at every start. Write values without quotes. What you fill in on the page counts before the
file, and the log says so where they differ.

**The password.** Unraid keeps what you type on the page as plain text on its USB stick, and its Flash Backup may upload it. To avoid that, leave the field empty and
put the password in the file, under the name your guide gives, such as `ROUTEROS_PW=...`. Do that for a password with a `<` in it too: Unraid removes
what looks like an HTML tag.

## A second switch

Add the container again with another name, and give it a **State folder** of its own: `/mnt/user/appdata/dragoman-2/state`.

## Installed before this page had the switch's fields?

Nothing changes for you: your container keeps its `--env-file` in Extra Parameters, and Unraid does not change installed containers. After an edit of that
file, choose **Edit**, change any field and change it back, and press **Apply**; a restart does not read it again. To be able to restart instead,
move the file into the state folder, give it to `99:100` as above, and take the `--env-file=...` out of Extra Parameters (Advanced View).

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

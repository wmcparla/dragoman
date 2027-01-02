# On a Synology

> Run on a DS920+, up to a switch adopted in UniFi. [Tell us](https://github.com/wmcparla/dragoman/issues) how it went on yours, right or wrong.

You need a Synology with an Intel, AMD or 64-bit ARM processor that has **Container Manager** in its Package Center (some versions of DSM call it Docker).
Not affiliated with or endorsed by Synology Inc.

One container manages one switch.

**The easy way:** with [the web page](web.md#starting-it) you need no terminal and no SSH: Container Manager > Project > Create, paste the Compose file from there, and set the switch up in the browser.

## Install

1. **Prepare the switch** as [its guide](../README.md#does-it-work-with-my-switch) says, and take a backup of it. For an EdgeSwitch that is turning on SSH.

2. **Install Container Manager** from Package Center. It makes the shared folder `docker`.

3. **Turn on SSH on the Synology:** Control Panel > Terminal & SNMP > Enable SSH service. You can turn it off again when you are done.

4. **Log in to the Synology** from a terminal (on Windows: PowerShell), with an account that is an administrator there:

   ```sh
   ssh your-name@192.0.2.5
   ```

5. **Run setup,** one line at a time. `sudo` asks for your Synology password. If your shared folder is not on the first volume, change `/volume1`.

   ```sh
   mkdir /volume1/docker/office-switch
   cd /volume1/docker/office-switch
   sudo docker run --rm -it --user 0:0 -v "$PWD:/out" ghcr.io/wmcparla/dragoman:latest python configure.py
   ```

   `--user 0:0` is for setup only: it hands the files to an ordinary user, and dragoman itself never runs as root. (With your own user, as in the other guides, 0.26.0 stops with
   `No username set in the environment` on switches it reaches over SSH.) To edit `state/switch.env` later, use `sudo`.

   It asks which switch it is, its address and login, and where your UniFi controller is. [What it asks, and why](setup.md). It only reads from the switch.

6. **Start it:**

   ```sh
   sudo docker compose up -d
   ```

7. **Press Adopt** in UniFi, under Devices. Nothing on the switch is changed until you [turn that on](changes.md).

**The other commands in these guides** need the same two things: be in the switch's folder, and put `sudo` in front of `docker`.

## Update

In the switch's folder, put the new version behind `image:` in `compose.yaml`, then start it again. The switch stays adopted.

```sh
sudo sed -i 's|image: .*|image: ghcr.io/wmcparla/dragoman:0.30.0|' compose.yaml
sudo docker compose up -d
```

## When something is not right

| What you see | What to do |
|---|---|
| `permission denied` and `docker.sock` | put `sudo` in front of the command |
| `docker: command not found` | install Container Manager |
| `docker: 'compose' is not a docker command` | Docker is too old: update Container Manager and DSM, or try `sudo docker-compose up -d` |
| `mkdir: cannot create directory` | give your account Read/Write on the shared folder `docker`: Control Panel > Shared Folder > Edit > Permissions |
| `No username set in the environment` | use the command in step 5, with `--user 0:0` |
| `no matching manifest` | the Synology's processor is not supported |
| the switch refuses the connection | turn on SSH, or what its guide asks for, on the **switch** too |
| it started, but does not show up in UniFi | `sudo docker compose run --rm dragoman python check.py` says why ([more](check.md)) |

Still stuck? [Open an issue](https://github.com/wmcparla/dragoman/issues/new/choose) with your Synology's and your switch's model, and the last lines you see. Leave out passwords.

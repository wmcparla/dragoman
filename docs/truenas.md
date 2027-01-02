# On TrueNAS

> Nobody has run this on TrueNAS yet. [Tell us](https://github.com/wmcparla/dragoman/issues) how it went on yours, right or wrong.

You need TrueNAS 24.10 or newer with Apps set up (it asks for a pool the first time). dragoman is not in TrueNAS's own list of apps, so you paste a Compose file.
Not affiliated with or endorsed by TrueNAS or iXsystems, Inc.

One container manages one switch. You need no terminal: the rest happens on [dragoman's web page](web.md).

## Install

1. **Prepare the switch** as [its guide](../README.md#does-it-work-with-my-switch) says, and take a backup of it.

2. In TrueNAS, go to **Apps > Discover Apps**, open the **⋮** menu next to Custom App and choose **Install via YAML**.

3. Give it a name, such as `dragoman`, paste this under **Custom Config**, and press **Save**:

   ```yaml
   services:
     dragoman:
       image: ghcr.io/wmcparla/dragoman:latest
       restart: unless-stopped
       environment: {WEB_PORT: "8480"}
       ports: ["8480:8480"]
       volumes: ["state:/state"]
       read_only: true
       cap_drop: [ALL]
       security_opt: ["no-new-privileges:true"]
       sysctls: {net.ipv4.ip_unprivileged_port_start: "0"}
   volumes:
     state:
   ```

4. Open `http://<address of your TrueNAS>:8480` and [set the switch up](web.md#setting-up). Do it right away: until then the page is open to everybody on your network.

5. **Press Adopt** in UniFi, under Devices. Nothing on the switch is changed until you turn that on, on the page under [Changes](web.md#changes).

**A second switch** is a second app: another name, and `"8481:8480"` under `ports`.

## Update

When TrueNAS offers an update for the app, take it. The switch stays adopted.

## Keep the app, or lose the adoption

**Deleting the app in TrueNAS deletes its settings and the adoption too**, as they are in the app's volume. Editing, stopping and updating it keep them. To keep them
outside the app, make a dataset for them, give it to user and group 1000, and put its path in place of `state`, without the two `volumes:` lines at the end:

```yaml
    volumes: ["/mnt/tank/dragoman:/state"]
```

It holds the switch's password, so share it with nobody, and keep its backups private.

## When something is not right

| What you see | What to do |
|---|---|
| `port is already allocated` | another app has port 8480: change the first number under `ports`, such as `"8490:8480"` |
| `Permission denied` and `/state` in the log | the dataset does not belong to user and group 1000 |
| the page opens, but the switch does not show up in UniFi | the page's [Status](web.md#status) says why |

Still stuck? [Open an issue](https://github.com/wmcparla/dragoman/issues/new/choose) with your TrueNAS version, your switch's model and the last lines of the app's log. Leave out passwords.

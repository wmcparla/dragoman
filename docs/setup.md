# Setting up by questions

*In the next release.* For a MikroTik on **RouterOS 7**. Every other switch starts from an example file ([deploy.md](deploy.md)).

Make a new, empty folder for the switch, and run this in it:

```sh
mkdir office-switch && cd office-switch
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/out" ghcr.io/wmcparla/dragoman:latest python configure.py
```

It asks for:

1. **the switch's address.** When the switch does not take a secure connection yet, it prints the commands to prepare it, and tries again when you are done
2. **its login.** The password is not shown as you type
3. **the port that leads to your router.** It lists the ports it found, with UniFi's number for each, and suggests one
4. **your controller's address**, and checks that a UniFi controller answers there

Then it writes `compose.yaml` and the folder `state`, and says how to start. It only reads from the switch, writes nothing until every question is
answered, and never touches a setup that is already in the folder. Changes are off: the container logs what it would do ([what comes next](routeros.md#running-it)).

- **The password** is in `state/switch.env`, which only you can read. Keep the `state` folder private, in backups too.
- **To change a setting,** edit `state/switch.env` and run `docker compose restart`.
- **A second switch** gets a folder and a container of its own: run it again there.
- **The certificate** it shows is the one the switch presented the first time. From then on the agent accepts only that one. To compare it, see the
  fingerprint of `rest` in `/certificate/print detail` on the switch.
- **As root,** the container still runs as an ordinary user (uid 1000).

It has been run against a virtual MikroTik and a UniFi Network 10.6 controller, not against a real switch yet.

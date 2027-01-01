# Turning changes on

*Next release:* [the web page](web.md#changes) does this too, and restarts the agent for you.

A new setup changes nothing on the switch: it shows it in UniFi, and logs what it would do. When the switch looks right there, turn changes on with

```sh
docker compose exec dragoman python changes.py
```

On Unraid, click the container, choose **Console** and type `python changes.py`. It asks a few questions, edits the settings file, and tells you to restart the container.
It does not touch the switch or UniFi itself.

It checks:

1. **that UniFi has adopted the switch**
2. **that the port to your router is named,** since dragoman never cuts that one off
3. **how the computer that runs dragoman reaches the switch.** If that is through another port, a change to it could lock dragoman out, so that port is protected too. Where
   the switch has no setting for that (Catalyst and Juniper), it stops and sends you to the guide
4. **what differs between UniFi and the switch,** in plain words. If they do not agree yet, dragoman holds back until they do; [setup can copy the settings](setup.md#copying-the-port-settings-into-unifi)
5. **that you have a backup and another way into the switch**

A switch that is only shown so far (`..._READ_ONLY=1`) goes to a dry run first. Run the command once more after that.

Then try it on a port with nothing plugged in.

**To turn changes off:** `python changes.py off`, and restart. What was changed on the switch stays.

The settings have to be in [the settings file](deploy.md#settings-in-a-file). When they are on the container, or in Compose's `env_file`, set your switch's `..._APPLY=1` there.

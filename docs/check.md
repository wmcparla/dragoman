# When something is not right

*Next release:* [the web page](web.md#status) shows the same, and keeps saying why when the agent cannot start.

```sh
docker compose run --rm dragoman python check.py
```

On Unraid, click the container, choose **Console** and type `python check.py`. If the container has stopped there is no console: its log then says what is wrong.

It goes through the settings, the switch, the agent, the controller, the adoption, and what UniFi wants from the switch, and ends with what to do. It changes nothing and does not
log in to the switch.

| It says | What it is, most of the time |
|---|---|
| nothing answers there; nothing is at that address | the switch or the controller is off, has another address, or is on a network this computer cannot reach |
| it refuses the connection | the address is right, but the service is off: SSH, the web page, RouterOS's `www-ssl`. The switch's guide says what to turn on |
| the switch refuses the login | a wrong user name or password, or a login that may only be used from another address |
| the switch shows another certificate or key than before | it was replaced, reset or given a new certificate: start once with its `..._REPIN=1` |
| UniFi sees the switch but has not adopted it yet | press Adopt in UniFi |
| UniFi does not know this switch any more | it was removed there |
| UniFi and the switch have different settings | the ports in UniFi are not set as the switch has them yet: [let dragoman copy them](setup.md#copying-the-port-settings-into-unifi) |

**Still stuck?** [Open an issue](https://github.com/wmcparla/dragoman/issues/new?template=bug.md) with what it says and the log around it. Both have addresses and the names of ports in
them: take those out first.

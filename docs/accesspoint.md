# Access points

dragoman is about switches. A backend can also show an access point: `agent/accesspoint.py` turns the agent's inform into an
access point's. It knows no make of access point. So far it is **read-only**.

## The WLAN in the controller

UniFi lists wireless clients inside the WLAN they use, and drops a WLAN whose id is not one of its own. The ids come with the
controller's config (`aaa.N.id`, `aaa.N.ssid`). So the access point's clients show only **once UniFi has a WLAN with the same
name (SSID)**. The agent logs which name is missing.

> **Warning: a real UniFi access point on the same site broadcasts that WLAN too**, with the password typed in UniFi. By
> default a WLAN goes to the group "All APs", which includes access points adopted later.

If the site has UniFi access points, or may get some:

1. make an AP group that holds only the access points dragoman shows;
2. set the WLAN to broadcast on that group, before you save it for the first time.

An access point outside the group is then not sent the WLAN at all (checked on Network 10.6.111, with two WLANs in two groups).

## Wi-Fi passwords

The controller sends every access point the passwords of its WLANs. The agent has no use for them and does not write them to
disk: of the config it keeps only the WLANs' names and ids and the device login, by name (`accesspoint.KEPT`), so a secret in a
field nobody knows yet is not kept either. The same goes for the history (`DEVICE_CFG_HISTORY`), which is then redacted as well. The
message log has no config in it.

## Writing a backend

Put `accesspoint.AccessPoint` before the backend's base class. The backend then:

- calls `self.heard(Air(radios, vaps, stations))` after each reading. A field the access point does not tell is None, and is left out
  of the inform;
- sets the access point's own `name`, `ip`, `netmask` and `gateway`, and `docs`, its guide;
- returns its wired ports from `table()`, one of them with `is_uplink`.

`DEVICE_MODEL` has to be an access point's.

The inform takes over only the agent's fields named in `accesspoint.FIELDS` (and `PORT_FIELDS` for a port), so what the agent sends
for a switch cannot end up in it. The two hooks behind this, `inform(body)` and `keep(system_cfg)` in `agent/backend.py`, change
nothing for a switch.

`Experience` works out the client score with the UniFi firmware's formula, as openUF documents it (`NOTICE`), without its TCP terms. A
client last sent to at a low rate (6 or 12 Mbit/s) gets a low score, whatever its signal.

## Proven, and not

With a made-up access point as `U7PG2`, on UniFi Network 10.6.111 (self-hosted): adoption, a client in its WLAN, the AP groups above,
and no Wi-Fi password in the state directory. Not proven: 802.11ax and 6 GHz.

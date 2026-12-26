# Cisco Mobility Express backend

> **Read-only, and a starting point.** It shows the access points of a Cisco Mobility Express in the UniFi controller. It
> never changes them. It has run on one Mobility Express with two access points.

A Mobility Express is a wireless controller that runs on one of its own access points (Aironet 1800, 2800, 3800 and
others). UniFi has no such device, only access points, so `DEVICE_BACKEND=mobilityexpress` shows **one access point**. Run one
agent for each, with its own `DEVICE_MAC` and state directory. All of them log in to the same Mobility Express.

## Running it

    DEVICE_BACKEND=mobilityexpress
    DEVICE_MODEL=U7HD
    DEVICE_MODEL_DISPLAY=UniFi AP-HD
    DEVICE_VERSION=6.8.2.15592
    MOBILITYEXPRESS_HOST=192.0.2.10
    MOBILITYEXPRESS_AP=AP-North

`MOBILITYEXPRESS_USER` and `MOBILITYEXPRESS_PW` go in the secrets file. SSH has to be on. `MOBILITYEXPRESS_AP` is the name in
`show ap summary`. `DEVICE_MODEL` has to be an access point's: `U7HD` (UniFi AP-HD) and `U7PG2` (UniFi AP-AC-Pro) have been
adopted. UniFi then shows that model, not the Cisco one.

A Mobility Express takes **five command-line sessions** at once, yours included. Each agent opens one for a few seconds every 30
seconds. A sixth is turned away before its login ("Sorry, maximum number of connections reached!"): the agent logs that, keeps
showing its last reading, and tries again at the next one. After 10 minutes without a reading the access point goes offline in UniFi.

After a refused login the agent waits 15 minutes before the next, because repeats can lock the account.

## The WLAN in the controller

**Create a WLAN with the same name (SSID) in UniFi**, or the access point shows with no clients.

> **Warning:** a real UniFi access point on the same site would broadcast that WLAN too, with the password typed in UniFi. Limit the
> WLAN to an AP group that holds only the Cisco access points: `docs/accesspoint.md` has the steps.

The Cisco access points do not use the password of that WLAN. Any will do.

## What the controller gets

| In the controller | From |
|---|---|
| name, address, uptime, CPU, memory | `show ap config general`, `show ap stats system` |
| Ethernet ports: link, speed, traffic, errors | `show ap stats ethernet` |
| radios: channel, width, power, antenna gain | `show ap config 802.11a` (`802.11b`, `802.11-abgn`) |
| channel use and noise | `show ap auto-rf` |
| radio packets and retries | `show ap stats 802.11a` (`802.11b`, `802.11-abgn`) |
| WLANs and their BSSIDs | `show ap wlan`, `show wlan` |
| clients: address, signal, rate, traffic | `show client summary`, `show client detail` |

- **The link rate is worked out** from the MCS index, the streams and the radio's channel width, with the long guard interval. The
  Mobility Express does not say a client's own width, so a client on a narrower channel shows too high a rate. Only the rate towards
  the client is known.
- **Experience is worked out** too (`docs/accesspoint.md`).
- **Traffic rates jump.** The access point refreshes a client's traffic every 90 seconds or so (measured on an AIR-AP2802I and an
  AIR-CAP3702I), so the controller shows 0 in between. The totals are right.
- The uplink switch and port are not reported. Client names are not known to the Mobility Express.

An access point that is no longer joined to its Mobility Express goes offline in UniFi.

## The controller's settings

Nothing the controller sends reaches the access points: not channels, power, WLANs, a blocked client, a restart or an
upgrade. The controller still offers them, and shows them as applied. They are not.

`Cli.allowed` in `agent/mobilityexpress.py` is the full list of commands the agent can send: `show` commands, and
`config paging disable`, which only affects its own session.

## Proven, and not

On a Mobility Express 8.10.151.0 with an AIR-AP2802I-E-K9 (which runs it) and an AIR-CAP3702I-E-K9, and a UniFi Network
10.6.111 controller: both adopted; 25 clients compared with the Mobility Express, all with the same access point, address,
channel and SSID.

- **The controller restarted:** both access points were back online in it within a minute. The number of Wi-Fi clients did not change.
- **An access point's cable pulled,** so that it was gone for four minutes: the Mobility Express dropped it after about a minute and a half, and it went offline in
  UniFi within a minute of that. Plugged in again, it was online in UniFi 40 seconds after it answered a ping. Meanwhile UniFi went on listing its
  clients.

Not proven: other versions and models, 802.11ax, more than one WLAN, a radio that is off, a read-only login, and a
stand-alone wireless LAN controller, whose command line is close to this one.

# Cisco Mobility Express backend

> **Showing works. Changing the radios is a starting point.** It shows the access points of a Cisco Mobility Express in the UniFi controller. With
> `MOBILITYEXPRESS_APPLY=1` it also sets their radios' channel, width and power; that is off by default. It has run on one Mobility
> Express with two access points.

A Mobility Express is a wireless controller that runs on one of its own access points (Aironet 1800, 2800, 3800 and
others). UniFi has no such device, only access points, so `DEVICE_BACKEND=mobilityexpress` shows **one access point**. Run one
agent for each, with its own `DEVICE_MAC` and state directory. All of them log in to the same Mobility Express.

## Running it

    DEVICE_BACKEND=mobilityexpress
    DEVICE_MODEL=U7HD
    DEVICE_MODEL_DISPLAY=UniFi AP-HD
    DEVICE_VERSION=6.8.2.15592
    MOBILITYEXPRESS_HOST=192.0.2.10
    MOBILITYEXPRESS_USER=admin
    MOBILITYEXPRESS_AP=AP-North

`MOBILITYEXPRESS_PW` goes in the secrets file. SSH has to be on. `MOBILITYEXPRESS_AP` is the name in
`show ap summary`. `DEVICE_MODEL` has to be an access point's: `U7HD` (UniFi AP-HD) and `U7PG2` (UniFi AP-AC-Pro) have been
adopted. UniFi then shows that model, not the Cisco one.

A Mobility Express takes **five command-line sessions** at once, yours included. Each agent opens one for a few seconds every 30
seconds. A sixth is turned away before its login ("Sorry, maximum number of connections reached!"): the agent logs that, keeps
showing its last reading, and tries again at the next one. After 10 minutes without a reading the access point goes offline in UniFi.

After a refused login the agent waits 15 minutes before the next, whatever it is for, because repeats can lock the account.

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

## Changing the radios

Off by default: the agent logs the commands it would send, and sends none. `MOBILITYEXPRESS_APPLY=1` sends them. The login then has to be
one that may change the Mobility Express.

| In the controller | On the access point |
|---|---|
| channel, or Auto | `channel ap <name> <channel>`, or `global`: the Mobility Express chooses |
| channel width, 5 GHz, **with a fixed channel** | `chan_width <name> 20`, `40` or `80` |
| transmit power: Auto | `txPower ap <name> global`: the Mobility Express chooses |
| transmit power: custom | the strongest of the access point's levels that is not above it (they are 3 dB apart) |
| transmit power: High, Medium, Low | the highest level, 6 dB and 12 dB below it: this agent's choice |
| Locate | the LED blinks, for an hour at most |

- **A change cuts that radio for a moment**, as the Mobility Express takes these settings only while the radio is off. The other radio and
  the other access points go on. A 5 GHz channel from 52 to 144 can stay silent for a minute or more first, listening for radar.
- **With an automatic channel the width is not set**: the Mobility Express chooses both. UniFi may say 40 MHz while the radio runs 80.
- **Back to Auto** keeps the power until the next automatic assignment, every 10 minutes by default, and can leave a 5 GHz radio at 20 MHz.
  The width came back at the next assignment once, and another time not in two of them. If it does not, set the channel and width you want,
  then Auto again.
- **The first config after an adoption is held** until the controller's radio settings match the access point's (`docs/seed.md`).
- **Refused, and logged:** turning a radio off, 160 MHz, and a channel the access point may not use. Nothing of that config is sent then.
- **Nothing is saved.** The agent never sends `save config`, which would save everything else on the Mobility Express too. After a restart of
  the Mobility Express the agent sets the radios again. Stop the agent and restart the Mobility Express, and its own settings are back.

What it does so that a change does not leave an access point silent:

- Settings are read back over a new connection. When they did not take, the radio gets its old ones, and the new ones are tried again after an
  hour or when they change.
- It writes down that a radio is off before it turns it off. If the session breaks or the agent is stopped in between, it turns the
  radio on again, at its next start if need be.
- The commands for one radio get 30 seconds. After that it is turned on again, whatever was not sent.
- A changed radio that is not up after 5 minutes gets its old settings.
- Only a radio that was changed gets old settings back. What happens to the other one meanwhile undoes nothing.
- A radio turned off on the Mobility Express stays off, also when that happens during a change. It then keeps the settings it has.

Nothing else the controller sends reaches the access points: not WLANs and their passwords, a minimum signal, a blocked client, a restart or an
upgrade. The controller still offers them, and shows them as applied. They are not.

`Cli.allowed` in `agent/mobilityexpress.py` is the full list of commands without `MOBILITYEXPRESS_APPLY=1`: `show` commands, and
`config paging disable`, which only affects its own session. `writer()` has the ones that change something. Each has the access point's
name in it.

## Proven, and not

On a Mobility Express 8.10.151.0 with an AIR-AP2802I-E-K9 (which runs it) and an AIR-CAP3702I-E-K9, and a UniFi Network
10.6.111 controller: both adopted; 25 clients compared with the Mobility Express, all with the same access point, address,
channel and SSID.

- **The controller restarted:** both access points were back online in it within a minute. The number of Wi-Fi clients did not change.
- **An access point's cable pulled,** so that it was gone for four minutes: the Mobility Express dropped it after about a minute and a half, and it went offline in
  UniFi within a minute of that. Plugged in again, it was online in UniFi 40 seconds after it answered a ping. Meanwhile UniFi went on listing its
  clients.

Changing was tried on the AIR-CAP3702I only, from the controller to the radio: power, channel on both bands, a radar channel, 40 and 80 MHz,
back to Auto, the LED, and a radio turned off (refused). The other access point's settings stayed as they were.

The session was also broken there on purpose, with the 5 GHz radio off and half of a change sent. The agent read over a new connection that the
radio was off, turned it on, and gave it its old channel, width and Auto again, 6 seconds after the break.

Not proven: other versions and models, 802.11ax, more than one WLAN, a radio that is off, a read-only login, a stand-alone wireless LAN
controller, whose command line is close to this one, and changing the access point that runs the Mobility Express or a dual-band radio
(`802.11-abgn`). An agent stopped while a radio is off and a radio that does not come up are tested against a stand-in only. The Mobility
Express called a radio up within 12 seconds of its move to channel 100, so its state may not show that a radio still listens for radar.

# EnGenius Private Cloud (EPC) access points

Read-only backend (`DEVICE_BACKEND=engenius`, `agent/engenius.py`) that polls an EnGenius Private Cloud (EPC) controller's `/api/v1` REST API and shows one AP in UniFi through `agent/accesspoint.py`.

## What it shows

- AP name, IP, netmask, gateway, uptime, CPU load, and uplink link status/speed
- 2.4 GHz (`wifi0`/`ng`) and 5 GHz (`wifi1`/`na`) radios: channel, width, tx power, antenna gain, generation, and latest channel utilization (`chan_util`)
- Enabled SSIDs on each radio (per `accesspoint.md`, UniFi shows clients only once a matching WLAN name exists in UniFi)
- Active connected clients (`last_seen` within `EPC_ACTIVE_WINDOW` seconds of the AP's `last_seen`): MAC, IP, hostname, SSID, band, signal (`rssi`), SNR, link rate, and TX/RX bytes

## Settings

| Variable | Required | Default | Description |
|---|---|---|---|
| `DEVICE_BACKEND` | yes | `sim` | Set to `engenius` |
| `EPC_URL` | yes | — | Base URL of the EPC controller (e.g. `https://engenius.example.com`) |
| `EPC_EMAIL` | yes | — | EPC login email (use a read-only viewer account without 2FA if possible) |
| `EPC_PASSWORD` | yes | — | EPC login password |
| `EPC_AP_MAC` | no | — | Target AP MAC address (required when EPC manages more than one AP, unless `EPC_AP_ID` or `EPC_AP_NAME` is set) |
| `EPC_AP_ID` | no | — | Target AP ID |
| `EPC_AP_NAME` | no | — | Target AP name |
| `EPC_TIMEZONE` | no | `America/Los_Angeles` | Timezone header for `/api/v1/user/auth` |
| `EPC_TLS_VERIFY` | no | `1` | Set `0` to skip TLS verification for a self-signed LAN IP |
| `EPC_ACTIVE_WINDOW` | no | `300` | Max age in seconds behind AP `last_seen` for a client to be reported as connected |
| `EPC_UPLINK_MAC` | no | — | Optional upstream switch MAC reported in `lldp_table` for UniFi topology placement |
| `EPC_UPLINK_PORT` | no | — | Optional upstream switch port number paired with `EPC_UPLINK_MAC` |

## Proven / not proven

- Proven: live read-only polling against EPC 1.8.8 (`EWS356-FIT` and `EWS276-FIT`): AP discovery, SSIDs, channel utilization, and active client counts matching `information.client_count`.
- Proven: adoption and live display of 4 APs (`U7PG2`) and their active wireless clients on a UCG Fiber (after creating a matching WLAN scoped to those APs).
- Not proven: 6 GHz / Wi-Fi 7 radios, or write/management operations (read-only only).

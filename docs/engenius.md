# EnGenius Private Cloud (EPC) access points

> **Showing works** on four real access points (#156). It changes nothing on them.

Read-only backend (`DEVICE_BACKEND=engenius`, `agent/engenius.py`) that polls an EnGenius Private Cloud (EPC) controller's `/api/v1` REST API and shows one AP in UniFi through `agent/accesspoint.py`.

> **Warning:** Use `https://` for `EPC_URL`. Plain `http://` sends your EPC email, password, and bearer token in clear text: the agent warns about it when it starts, and does not start with `EPC_TLS_PIN=1`, as there is no certificate to pin. Redirects are refused (`webread.NoRedirect`) so credentials are never forwarded to another host.

## What it shows

- AP name, IP, netmask, gateway, uptime, CPU load, and uplink link status/speed
- 2.4 GHz (`wifi0`/`ng`) and 5 GHz (`wifi1`/`na`) radios: channel, width, tx power, antenna gain, generation, and latest channel utilization (`chan_util`)
- Enabled SSIDs on each radio (per `accesspoint.md`, UniFi shows clients only once a matching WLAN name exists in UniFi)
- Active connected clients (`last_seen` within `EPC_ACTIVE_WINDOW` seconds of the AP's `last_seen`): MAC, IP, hostname, SSID, band, signal (`rssi`), SNR, link rate, and TX/RX bytes

When EPC reports an AP as anything other than `online`, `read_state()` raises an error so dragoman stops informing after 10 minutes instead of keeping stale clients online.

## Estimated fields

EPC 1.8.8 does not report every field UniFi expects, so the following are derived estimates:

- **Client Wi-Fi generation** is estimated from band and link rate (for example, a low-rate 2.4 GHz Wi-Fi 6 client is reported as `n`).
- **Wired port fallback:** if `information.port_status` is absent, port 1 defaults to `1000 full` while the AP is online.
- **BSSIDs:** EPC does not report per-VAP BSSIDs on `/devices/aps`, so deterministic locally-administered unicast BSSIDs are hashed from `(ap_mac, radio, ssid)` to avoid collisions between APs.

## Settings

`examples/engenius.env` is a whole example.

| Variable | Required | Default | Description |
|---|---|---|---|
| `DEVICE_BACKEND` | yes | `sim` | Set to `engenius` |
| `EPC_URL` | yes | — | Base URL of the EPC controller (e.g. `https://engenius.example.com`) |
| `EPC_EMAIL` | yes | — | EPC login email (use a read-only viewer account without 2FA if possible) |
| `EPC_PASSWORD` | yes | — | EPC login password |
| `EPC_AP_MAC` | no | — | Target AP MAC address (required when EPC manages more than one AP, unless `EPC_AP_ID` or `EPC_AP_NAME` is set) |
| `EPC_AP_ID` | no | — | Target AP ID |
| `EPC_AP_NAME` | no | — | Target AP name |
| `EPC_TIMEZONE` | no | `UTC` | Timezone header for `/api/v1/user/auth` |
| `EPC_TLS_PIN` | no | `0` | Set `1` to pin a self-signed TLS certificate on first use (`pin.py`) instead of validating against system CAs; needs `https://` |
| `EPC_REPIN` | no | `0` | Set `1` once to replace the pinned TLS certificate (when `EPC_TLS_PIN=1`), then unset it |
| `EPC_ACTIVE_WINDOW` | no | `300` | Max age in seconds behind AP `last_seen` for a client to be reported as connected |
| `EPC_UPLINK_MAC` | no | — | Optional upstream switch MAC reported in `lldp_table` for UniFi topology placement |
| `EPC_UPLINK_PORT` | no | — | Optional upstream switch port number paired with `EPC_UPLINK_MAC` |

## Proven / not proven

- Proven: live read-only polling against EPC 1.8.8 (`EWS356-FIT` and `EWS276-FIT`): AP discovery, SSIDs, channel utilization, and active client counts matching `information.client_count`.
- Proven: adoption and live display of 4 APs (`U7PG2`) and their active wireless clients on a UCG Fiber (after creating a matching WLAN scoped to those APs).
- Not proven: 6 GHz / Wi-Fi 7 radios, or write/management operations (read-only only).

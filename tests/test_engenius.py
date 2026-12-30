"""Tests for the EnGenius Private Cloud (EPC) read-only access point backend (agent/engenius.py)."""
import http.server
import json
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import accesspoint
import dragoman
import engenius
import webread

AP = {
    "id": "6950e86c0000000000000001",
    "org_id": "60b83e130000000000000001",
    "hierarchy_view_id": "60b83e990000000000000001",
    "network_id": "60b83f5f0000000000000001",
    "network_name": "Home",
    "name": "Lab-AP-1",
    "mac": "02:00:00:00:10:01",
    "model": "EWS356-FIT",
    "wifi_planner": {"antenna_gain": {"2_4G": 6.0, "5G": 7.0}},
    "radios": [
        {
            "type": "2_4G",
            "is_enable": True,
            "channel": "11",
            "tx_power": 9,
            "ht_mode": "20",
            "is_80211ax_disable": False,
        },
        {
            "type": "5G",
            "is_enable": True,
            "channel": "0",
            "tx_power": 17,
            "ht_mode": "80",
            "is_80211ax_disable": False,
        },
    ],
    "information": {
        "status": "online",
        "last_seen": 1798360300000,
        "uptime": 12345,
        "cpu_loading": 10,
        "client_count": 2,
        "lan": {"ip": "192.0.2.39", "mask": "255.255.255.0", "gateway": "192.0.2.1"},
        "channel": {"2_4G": 11, "5G": 153},
        "port_status": [{"port": 1, "link_status": "up,1000,full"}],
    },
}

NETWORK = {
    "id": "60b83f5f0000000000000001",
    "name": "Home",
    "ssids": [
        {
            "id": "60b83f5f0000000000000010",
            "ssid_name": "Private Network",
            "is_enable": True,
            "ssid_types": [
                {"id": 0, "type": "2_4G", "is_enable": True},
                {"id": 1, "type": "5G", "is_enable": True},
                {"id": 2, "type": "6G", "is_enable": False},
            ],
        },
        {
            "id": "60b83f5f0000000000000011",
            "ssid_name": "Disabled SSID",
            "is_enable": False,
            "ssid_types": [{"id": 0, "type": "2_4G", "is_enable": True}],
        },
    ],
}

CLIENTS = {
    "size": 3,
    "clients": [
        {
            "device_name": "stale-laptop",
            "mac": "02:00:00:00:aa:01",
            "last_seen": 1798346501000,
            "ssid_name": "Private Network",
            "ip": "192.0.2.139",
            "rssi": -42,
            "snr": 52,
            "rate": 960,
            "band": "5GHz",
            "download": 1000,
            "upload": 200,
        },
        {
            "device_name": "speaker",
            "mac": "02:00:00:00:aa:02",
            "last_seen": 1798360300000,
            "ssid_name": "Private Network",
            "ip": "192.0.2.89",
            "rssi": -62,
            "snr": 32,
            "rate": 351,
            "band": "5GHz",
            "download": 33403904,
            "upload": 27921408,
        },
        {
            "device_name": "camera",
            "mac": "02:00:00:00:aa:03",
            "last_seen": 1798360250000,
            "ssid_name": "Private Network",
            "ip": "192.0.2.60",
            "rssi": -52,
            "snr": 46,
            "rate": 65,
            "band": "2.4GHz",
            "download": 2409472,
            "upload": 512000,
        },
    ],
}

CU = {
    "mac": "02:00:00:00:10:01",
    "details": [
        {"time": "2026-12-26T08:35:00Z", "chan_util": {"11": 21, "153": 2}},
        {"time": "2026-12-27T08:30:00Z"},
    ],
}


class Parsing(unittest.TestCase):
    def test_channel_util_skips_empty_tail(self):
        self.assertEqual(engenius.latest_chan_util(CU), {"11": 21, "153": 2})

    def test_radios_use_live_channel_and_util(self):
        radios = engenius.parse_radios(AP, engenius.latest_chan_util(CU))
        self.assertEqual(len(radios), 2)
        ng, na = radios
        self.assertEqual((ng.name, ng.band, ng.channel, ng.width, ng.power, ng.gain, ng.busy, ng.generation),
                         ("wifi0", "ng", 11, 20, 9, 6, 21, "ax"))
        self.assertEqual((na.name, na.band, na.channel, na.width, na.power, na.gain, na.busy, na.generation),
                         ("wifi1", "na", 153, 80, 17, 7, 2, "ax"))

    def test_vaps_skip_disabled_ssid_and_band(self):
        vaps = engenius.parse_vaps(AP, NETWORK)
        self.assertEqual([(v.radio, v.ssid) for v in vaps],
                         [("wifi0", "Private Network"), ("wifi1", "Private Network")])
        self.assertNotEqual(vaps[0].bssid, vaps[1].bssid)

    def test_stations_filter_stale_and_swap_tx_rx(self):
        stns = engenius.parse_stations(CLIENTS, AP["information"]["last_seen"], active_window_s=300)
        self.assertEqual([s.mac for s in stns], ["02:00:00:00:aa:02", "02:00:00:00:aa:03"])
        speaker = stns[0]
        self.assertEqual((speaker.radio, speaker.ssid, speaker.ip, speaker.hostname, speaker.signal, speaker.snr),
                         ("wifi1", "Private Network", "192.0.2.89", "speaker", -62, 32))
        # AP perspective: download -> tx_bytes, upload -> rx_bytes
        self.assertEqual((speaker.tx_bytes, speaker.rx_bytes, speaker.tx_rate), (33403904, 27921408, 351000))

    def test_port_rows_mark_uplink(self):
        rows = engenius.parse_port_rows(AP)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["up"])
        self.assertTrue(rows[0]["is_uplink"])
        self.assertEqual((rows[0]["speed"], rows[0]["full_duplex"]), (1000, True))

    def test_uplink_lldp(self):
        self.assertEqual(engenius.uplink_lldp(""), [])
        entry = engenius.uplink_lldp("02:00:00:00:00:97", 4)
        self.assertEqual(entry, [{
            "chassis_id": "02:00:00:00:00:97",
            "is_wired": True,
            "local_port_idx": 1,
            "local_port_name": "eth0",
            "port_id": "Port 4",
            "port_descr": "Port 4",
        }])

    def test_derived_bssids_do_not_collide_for_consecutive_macs(self):
        ap2 = {**AP, "mac": "02:00:00:00:10:02"}
        b1 = {v.bssid for v in engenius.parse_vaps(AP, NETWORK)}
        b2 = {v.bssid for v in engenius.parse_vaps(ap2, NETWORK)}
        self.assertEqual(b1 & b2, set())

    def test_select_ap_does_not_fall_back_across_selectors(self):
        ap2 = {**AP, "id": "other-id", "mac": "02:00:00:00:10:02", "name": "Other"}
        self.assertIsNone(engenius._select_ap([AP, ap2], target_mac="02:00:00:00:ff:ff", target_id=AP["id"]))
        self.assertIsNone(engenius._select_ap([AP, ap2]))


class InformIntegration(unittest.TestCase):
    def test_backend_produces_valid_ap_inform(self):
        env = {
            "EPC_URL": "https://epc.example.test",
            "EPC_EMAIL": "viewer@example.test",
            "EPC_PASSWORD": "secret",
            "EPC_AP_MAC": AP["mac"],
        }
        with mock.patch.dict("os.environ", env, clear=False), \
             mock.patch.object(engenius.EpcClient, "discover_hvs", return_value=[("org1", "hv1", "HV_1")]), \
             mock.patch.object(engenius.EpcClient, "list_aps", return_value=([AP], [NETWORK])), \
             mock.patch.object(engenius.EpcClient, "ap_clients", return_value=CLIENTS), \
             mock.patch.object(engenius.EpcClient, "ap_channel_util", return_value=CU):
            b = engenius.EnGeniusBackend("/tmp", mac="02:00:00:00:10:01")
            b.tick()
            b.apply("aaa.1.id=6b0000000000000000000001\naaa.1.ssid=Private Network\n")
            body = dragoman.payload(
                {"adopted": True, "authkey": "0" * 32, "cfgversion": "1", "inform_url": "http://192.0.2.1:8080/inform"},
                b,
                "192.0.2.39",
            )
            self.assertEqual((body["hostname"], body["ip"]), ("Lab-AP-1", "192.0.2.39"))
            self.assertEqual(len(body["radio_table"]), 2)
            self.assertEqual(sum(v["num_sta"] for v in body["vap_table"]), 2)
            self.assertEqual(set(body) - {"radio_table", "radio_table_stats", "vap_table", "if_table", "satisfaction"}
                             - set(accesspoint.FIELDS), set())

    def test_offline_ap_raises_in_read_state(self):
        offline_ap = {**AP, "information": {**AP["information"], "status": "offline"}}
        env = {
            "EPC_URL": "https://epc.example.test",
            "EPC_EMAIL": "viewer@example.test",
            "EPC_PASSWORD": "secret",
            "EPC_AP_MAC": AP["mac"],
        }
        with mock.patch.dict("os.environ", env, clear=False), \
             mock.patch.object(engenius.EpcClient, "discover_hvs", return_value=[("org1", "hv1", "HV_1")]), \
             mock.patch.object(engenius.EpcClient, "list_aps", return_value=([offline_ap], [NETWORK])):
            b = engenius.EnGeniusBackend("/tmp", mac="02:00:00:00:10:01")
            with self.assertRaisesRegex(ValueError, "offline"):
                b.read_state()

    def test_a_read_of_many_slow_answers_ends(self):
        asked = []

        class Epc(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                asked.append(self.path)
                if self.path.endswith("/auth"):
                    answer = {"message": {"id_token": "t"}}
                elif self.path.endswith("/user/orgs"):
                    answer = [{"id": f"org{n}"} for n in range(60)]
                else:
                    time.sleep(0.05)
                    answer = []
                body = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Epc)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        env = {"EPC_URL": f"http://127.0.0.1:{server.server_address[1]}", "EPC_EMAIL": "viewer@example.test", "EPC_PASSWORD": "secret"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict("os.environ", env, clear=False), \
                mock.patch.object(webread, "READ_TIME", 0.3):
            b = engenius.EnGeniusBackend(tmp, mac="02:00:00:00:10:01")
            began = time.monotonic()
            with self.assertRaisesRegex(webread.AnswerTooSlow, "read not complete after 0.3 s"):
                b.read_state()
            self.assertLess(time.monotonic() - began, 2)       # 60 organisations take 3 s
            self.assertLess(len(asked), 20)
            self.assertIsNone(b.client.end)


if __name__ == "__main__":
    unittest.main()

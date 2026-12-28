#!/usr/bin/env python3
"""Writes the ESP32's settings: Wi-Fi network, controller and uplink port (docs/esp32.md).

    setup.py --ssid <network> --url http://<controller's address>:8080/inform --uplink <front port, 1 to 8> --port <serial port> [--apply]

Run it in ESP-IDF's environment. It asks for the Wi-Fi password, or takes it from WIFI_PASSWORD. With an update
key in UPDATE_KEY (64 hex digits, `openssl rand -hex 32`) the board takes new firmware over Wi-Fi from tools/update.py; without one it never does. --image <file> makes the partition without writing
it to a board; the file holds the password and the key as they are, and only you can read it. --apply lets the controller change the switch; without it the switch is only shown. The settings are not encrypted on the board: whoever holds it can read the password."""
import argparse
import getpass
import ipaddress
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse

OFFSET, SIZE = 0x190000, 0x3000   # partitions.csv


def url(text):
    u = urllib.parse.urlsplit(text)
    ipaddress.IPv4Address(u.hostname or "")   # the controller refuses a name
    if u.scheme != "http" or u.username or u.query or u.fragment or len(text) > 127:
        raise ValueError(text)
    return text


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ssid", required=True)
    ap.add_argument("--url", required=True, type=url)
    ap.add_argument("--uplink", required=True, type=int, choices=range(1, 9))
    ap.add_argument("--apply", action="store_true")
    out = ap.add_mutually_exclusive_group(required=True)
    out.add_argument("--port")
    out.add_argument("--image")
    a = ap.parse_args()
    password = os.environ.get("WIFI_PASSWORD") or getpass.getpass("Wi-Fi password: ")
    if not 1 <= len(a.ssid.encode()) <= 32 or not 8 <= len(password.encode()) <= 64:
        sys.exit("the network's name has 1 to 32 characters and its password 8 to 64")
    rows = [("ssid", "string", a.ssid), ("password", "string", password), ("url", "string", a.url), ("uplink", "u8", str(a.uplink)), ("apply", "u8", str(int(a.apply)))]
    key = os.environ.get("UPDATE_KEY", "").strip().lower()
    if key:
        if not re.fullmatch("[0-9a-f]{64}", key):
            sys.exit("UPDATE_KEY has 64 hex digits")
        rows.append(("update_key", "string", key))
    os.umask(0o077)
    if a.image and os.path.exists(a.image):   # one that is there keeps its mode
        os.chmod(a.image, 0o600)
    with tempfile.TemporaryDirectory() as d:
        table, image = os.path.join(d, "settings.csv"), a.image or os.path.join(d, "settings.bin")
        with open(table, "w") as f:
            f.write("key,type,encoding,value\nsettings,namespace,,\n")
            for key, kind, value in rows:
                f.write(f'{key},data,{kind},"{value.replace(chr(34), chr(34) * 2)}"\n')
        subprocess.run([sys.executable, "-m", "esp_idf_nvs_partition_gen", "generate", table, image, hex(SIZE)], check=True, stdout=subprocess.DEVNULL)
        if a.port:
            subprocess.run([sys.executable, "-m", "esptool", "--port", a.port, "write_flash", hex(OFFSET), image], check=True)


if __name__ == "__main__":
    main()

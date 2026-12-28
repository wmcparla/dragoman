#!/usr/bin/env python3
"""Sends new firmware to the ESP32 over Wi-Fi (docs/esp32.md): update.py <board's address> build/dragoman-esp32.bin

The board's update key, as given to setup.py, comes from UPDATE_KEY. The board answers only to that key, checks the image, and goes back to the firmware
before if the new one has not reported to the controller within five minutes."""
import hashlib
import hmac
import os
import socket
import sys

PORT, HELLO = 3232, b"dragoman-update1"


def request(key, nonce, image):
    head = len(image).to_bytes(4, "big") + hashlib.sha256(image).digest()
    return head + hmac.new(key, HELLO + nonce + head, hashlib.sha256).digest()


def read(s, n):
    data = b""
    while len(data) < n:
        part = s.recv(n - len(data))
        if not part:
            sys.exit("the board closed the connection")
        data += part
    return data


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    key = bytes.fromhex(os.environ["UPDATE_KEY"])
    image = open(sys.argv[2], "rb").read()
    if len(key) != 32 or image[:1] != b"\xe9":
        sys.exit("the key has 64 hex digits, and an image starts with E9")
    with socket.create_connection((sys.argv[1], PORT), timeout=30) as s:
        hello = read(s, 48)
        if hello[:16] != HELLO:
            sys.exit("not a board with this firmware")
        s.sendall(request(key, hello[16:], image))
        if read(s, 1) != b"K":
            sys.exit("refused: another key, or the image is too large")
        s.sendall(image)
        if read(s, 1) != b"D":
            sys.exit("the board did not take it and keeps the firmware it has")
    print(f"{len(image)} bytes taken; the board restarts")


if __name__ == "__main__":
    main()

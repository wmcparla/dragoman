#!/usr/bin/env python3
"""Decode UniFi inform traffic from a pcap, with secrets removed.

Usage (read only against the controller):
    CONTROLLER_URL=https://<console> K=<API key> python -I tools/decode-pcap.py capture.pcap outdir/

K is a UniFi Network API key (X-API-KEY); keep it out of shell history, e.g. load it from a secrets manager.
Each device's authkey is read from the UniFi API (stat/device, field x_authkey) into memory only; it is
never printed or written. Every decoded request and reply is written to outdir as JSON with passwords,
keys, hashes and tokens replaced by "<redacted>", whether they are JSON fields or key=value lines inside a
config text. The pcap holds only ciphertext. See docs/protocol.md.
"""

import json
import os
import ssl
import sys
import urllib.request
from collections import defaultdict

import dpkt

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
import inform  # noqa: E402
from redact import redact  # noqa: E402

def authkeys():
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(os.environ["CONTROLLER_URL"].rstrip("/") + "/proxy/network/api/s/default/stat/device",
                                 headers={"X-API-KEY": os.environ["K"]})
    data = json.load(urllib.request.urlopen(req, context=ctx, timeout=20))["data"]
    return {d["mac"]: d["x_authkey"] for d in data if d.get("x_authkey")}


def streams(path):
    """Reassemble each TCP direction by sequence number."""
    segs = defaultdict(dict)
    with open(path, "rb") as fh:
        for ts, buf in dpkt.pcap.Reader(fh):
            eth = dpkt.ethernet.Ethernet(buf)
            ip = eth.data
            if not isinstance(ip, dpkt.ip.IP) or not isinstance(ip.data, dpkt.tcp.TCP):
                continue
            tcp = ip.data
            if tcp.data:
                key = (ip.src, tcp.sport, ip.dst, tcp.dport)
                segs[key].setdefault(tcp.seq, (ts, bytes(tcp.data)))
    for key, parts in segs.items():
        data, first_ts = b"", None
        for seq in sorted(parts):
            ts, chunk = parts[seq]
            first_ts = first_ts or ts
            data += chunk
        yield key, first_ts, data


def http_bodies(data):
    """Split a stream into (start line, body) for each HTTP message, using Content-Length."""
    while data:
        head_end = data.find(b"\r\n\r\n")
        if head_end < 0:
            return
        head = data[:head_end].decode("latin-1").split("\r\n")
        length = 0
        for line in head[1:]:
            name, _, value = line.partition(":")
            if name.strip().lower() == "content-length":
                length = int(value.strip())
        body = data[head_end + 4:head_end + 4 + length]
        yield head[0], body
        data = data[head_end + 4 + length:]


def main():
    pcap, outdir = sys.argv[1], sys.argv[2]
    os.makedirs(outdir, exist_ok=True)
    keys = authkeys()
    n = 0
    for (src, sport, dst, dport), ts, data in sorted(streams(pcap), key=lambda s: s[1]):
        direction = "request" if dport == 8080 else "reply"
        for start, body in http_bodies(data):
            if not body.startswith(inform.MAGIC):
                continue
            mac = inform.mac_str(body[8:14])
            try:
                hdr, payload = inform.decode(body, keys.get(mac, inform.DEFAULT_KEY))
            except inform.InformError as exc:
                print(f"{mac} {direction}: {exc}")
                continue
            try:
                doc = json.loads(payload)
            except ValueError:
                doc = {"_raw": payload.decode("utf-8", "replace")}
            n += 1
            name = f"{int(ts)}-{mac.replace(':', '')}-{n:03d}-{direction}.json"
            with open(os.path.join(outdir, name), "w") as fh:
                json.dump({"header": hdr, "http": start, "bytes": len(body), "payload": redact(doc)}, fh, indent=1)
            kind = doc.get("_type", "inform") if isinstance(doc, dict) else "?"
            print(f"{name}: flags=0x{hdr['flags']:02x} {len(body)} bytes {kind}")
    print(f"{n} messages decoded")


if __name__ == "__main__":
    main()

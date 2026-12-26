"""Reads the packets test.c made with the container agent's own code. Usage: check.py <folder that run.sh printed>"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../agent"))
import identity  # noqa: E402
import inform  # noqa: E402

for name, macs in (("small", 3), ("big", 128)):
    head, body = inform.decode(open(f"{sys.argv[1]}/{name}.bin", "rb").read(), "00112233445566778899aabbccddeeff")
    m = json.loads(body)
    rows = m["port_table"]
    assert head["mac"] == m["mac"] == "02:11:22:33:44:ff" and m["service_mac"] == "02:11:22:33:45:00" and m["hostname"] == 'tl-"sg"108'
    assert [r["port_idx"] for r in rows] == list(range(1, 9)) and [r["is_uplink"] for r in rows] == [False] * 7 + [True]
    assert rows[7]["speed"] == 1000 and rows[1]["speed"] == 100 and not rows[2]["enable"] and rows[7]["rx_bytes"] == 2**32
    assert sum(r["mac_table_count"] for r in rows) == macs == sum(len(r["mac_table"]) for r in rows), name
    assert m["uptime_str"] == "1d1h1m1s" and m["switch_caps"]["feature_caps"] == 0 and m["state"] == 2
    print(name, "read by dragoman:", len(body), "bytes,", macs, "addresses")
c = identity.common("02:11:22:33:44:ff", "192.0.2.98", 1798243200, 90061)
for k in ("anon_id", "hash_id", "service_mac", "connect_request_port", "uptime_str"):
    assert str(c[k]) == str(m[k]), (k, c[k], m[k])
for k, v in identity.fields("US8").items():
    assert str(m[k]) == str(v), (k, v, m[k])
print("identity as the container agent's")

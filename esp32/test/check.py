"""Reads the packets test.c made with the container agent's own code. Usage: check.py <folder that run.sh printed>"""
import json
import os
import random
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../agent"))
import identity  # noqa: E402
import inform  # noqa: E402
import portcfg  # noqa: E402

for name, macs in (("small", 3), ("big", 128)):
    head, body = inform.decode(open(f"{sys.argv[1]}/{name}.bin", "rb").read(), "00112233445566778899aabbccddeeff")
    m = json.loads(body)
    rows = m["port_table"]
    assert head["mac"] == m["mac"] == "02:11:22:33:44:ff" and m["service_mac"] == "02:11:22:33:45:00" and m["hostname"] == 'tl-"sg"108'
    assert [r["port_idx"] for r in rows] == list(range(1, 9)) and [r["is_uplink"] for r in rows] == [False] * 7 + [True]
    assert rows[7]["speed"] == 1000 and rows[1]["speed"] == 100 and not rows[2]["enable"] and rows[7]["rx_bytes"] == 2**32
    assert sum(r["mac_table_count"] for r in rows) == macs == sum(len(r["mac_table"]) for r in rows), name
    assert m["uptime_str"] == "1d1h1m1s" and m["switch_caps"]["feature_caps"] == 0 and m["state"] == 2
    assert (m["root_switch"], rows[2]["stp_state"], rows[7]["stp_role"], rows[1]["stp_pathcost"]) == ("02:09:09:09:09:09", "disabled", "root", 200000)
    there = [{"chassis_id": "02:09:09:09:09:08", "is_wired": True, "local_port_idx": 8, "local_port_name": "Port 8", "port_id": "Port 24", "port_descr": "Port 24"}]
    assert (m["lldp_table"], m["if_table"][0].get("uplink_remote_port")) == ((there, 24) if name == "small" else ([], None)), name
    print(name, "read by dragoman:", len(body), "bytes,", macs, "addresses")
c = identity.common("02:11:22:33:44:ff", "192.0.2.98", 1798243200, 90061)
for k in ("anon_id", "hash_id", "service_mac", "connect_request_port", "uptime_str"):
    assert str(c[k]) == str(m[k]), (k, c[k], m[k])
for k, v in identity.fields("US8").items():
    assert str(m[k]) == str(v), (k, v, m[k])
print("identity as the container agent's")


def parsed(text):
    """The firmware's reading of a system_cfg."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", newline="") as f:
        f.write(text)
        f.flush()
        return json.loads(subprocess.run([sys.argv[1] + "/test", f.name], capture_output=True, text=True, check=True).stdout)


def compare(text, what):
    """The firmware must read a config as agent/portcfg.py does, or refuse it."""
    got = parsed(text)
    if "no" in got:
        return got["no"]
    want, _ = portcfg.parse(text, 8)
    monitors = {i for i, p in want.ports.items() if p.mirror}
    members = {v: m for v, m, _ in got["vlans"]}
    assert bool(got["stp"]) == want.stp and got["priority"] == (0x8000 if want.priority is None else want.priority), (what, got["priority"], want.priority)
    for i, w in want.ports.items():
        g, bit = got["ports"][i - 1], 1 << (i - 1)
        assert (g["enabled"], g["isolated"], g["egress"], g["mirror"] + 1) == (w.enabled, w.isolated, w.egress, w.mirror or 0), (what, i, g, w)
        assert (bool(g["tree"]), ("auto", "enabled", "disabled")[g["edge"]], bool(g["guard"])) == (w.stp, w.edge, w.guard), (what, i, g, w)
        assert (g["speed"], g["half"]) == ((w.speed[0], not w.speed[1] and w.speed[0] < 1000) if w.speed else (0, 0)), (what, i, g, w)
        if got["vlans"] and i not in monitors:
            assert g["native"] == (w.native or 0), (what, i, g, w)
            assert {v for v, m in members.items() if m & bit} == set(w.tagged) | ({w.native} if w.native else set()), (what, i, members, w)
            assert {v for v, _, u in got["vlans"] if u & bit} == ({w.native} if w.native else set()), (what, i)
    return ""


here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../tests/fixtures")
names = [n for n in sorted(os.listdir(here)) if n.startswith("system_cfg_")]
said = {n: compare(open(os.path.join(here, n), newline="").read(), n) for n in names}
print("recorded configs:", len(names), "refused:", {k: v for k, v in said.items() if v})
random.seed(1)
refused = 0
for n in range(1500):
    lines = random.sample(["switch.stp.status=" + random.choice(["enabled", "disabled"]), "switch.stp.priority=" + random.choice(["4096", "32768", "0", "5", "x"])], random.randint(0, 2))
    slots = random.sample(range(1, 12), random.randint(0, 5))
    ids = random.sample([1, 2, 10, 20, 30, 4000, 4094], len(slots))
    for s, v in zip(slots, ids):
        lines += [f"switch.vlan.{s}.id={v}", f"switch.vlan.{s}.mode={random.choice(['tagged', 'exclude'])}"]
        if random.random() < .8:
            lines.append(f"switch.vlan.{s}.status={random.choice(['enabled'] * 5 + ['disabled'])}")
    for p in range(1, 10):   # port 9 is not on this switch
        own = random.choice(slots) if slots and (p == 8 or random.random() < .8) else 0   # its untagged network, seldom two of them
        for s in slots:
            if s == own or random.random() < .4:
                lines.append(f"switch.vlan.{s}.port.{p}.mode={'untagged' if s == own or random.random() < .01 else random.choice(['tagged', 'exclude'])}")
        for key, values, odds in (("status", ["disabled", "enabled"], .2), ("isolation", ["enabled", "disabled"], .3), ("egress_rate_limit_kbps", ["64", "100000", "0", "x"], .3),
                                  ("pvid", ids or ["1"], .03), ("opmode", ["switch"], .3), ("name", ["a=b", "Port 1"], .3), ("stp.port_mode", ["enabled", "disabled"], .3),
                                  ("stp.edge", ["auto", "enabled", "disabled"], .5), ("stp.bpdu_guard", ["enabled", "disabled"], .3)):
            if random.random() < odds and (p, key) != (8, "status"):
                lines.append(f"switch.port.{p}.{key}={random.choice(values)}")
        if random.random() < .2:
            lines += [f"switch.port.{p}.autoneg=disabled", f"switch.port.{p}.speed={random.choice([10, 100, 1000])}", f"switch.port.{p}.duplex={random.choice(['enabled', 'disabled'])}"]
    if random.random() < .3:
        to, of = random.sample(range(1, 8), 2)
        lines = [x for x in lines if x != f"switch.port.{to}.opmode=switch"] + [f"switch.port.{to}.opmode=mirror", f"switch.port.{to}.mirror_port={of}"]
    random.shuffle(lines)
    refused += bool(compare("# x\n" + random.choice(["\n", "\r\n"]).join(lines) + "\n", lines))
print("1500 made-up configs read as agent/portcfg.py does,", refused, "of them refused")
storm = parsed("switch.port.3.stormctrl.status=enabled\nswitch.port.3.stormctrl.type=rate\nswitch.port.3.stormctrl.bcast=100\nswitch.port.3.stormctrl.ucast=7\n")
assert storm["ports"][2]["storm"] == [100, 0, 7] and "percent" in parsed("switch.port.3.stormctrl.status=enabled\nswitch.port.3.stormctrl.type=level\n")["no"]

# setup.py --image: the file holds the Wi-Fi password and the update key, so nobody else on this computer may read it, not even where one lay before
os.umask(0o022)
with tempfile.TemporaryDirectory() as d:
    for there in (False, True):
        image = os.path.join(d, "settings.bin")
        if there:
            os.chmod(image, 0o644)
        subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/setup.py"), "--ssid", "lab", "--url", "http://192.0.2.1:8080/inform",
                        "--uplink", "8", "--image", image], check=True, env={**os.environ, "WIFI_PASSWORD": "not-a-real-one", "UPDATE_KEY": "00" * 32})
        assert b"not-a-real-one" in open(image, "rb").read() and os.stat(image).st_mode & 0o777 == 0o600, oct(os.stat(image).st_mode)
print("settings image of tools/setup.py: for its owner only")

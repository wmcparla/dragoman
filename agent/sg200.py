"""Read an eight-port Cisco SG200 through its English web interface (docs/sg200.md).

  read     System Summary, Port Settings, Dynamic Addresses, Interface Statistics and, optionally, PoE
  changes  none. The switch gives even an observer a full login. sg200_web knows only the requests above,
           logging in and logging out. A port selector on Interface Statistics is a POST.
"""

import atexit
from html.parser import HTMLParser
import json
import logging
import os
import re
import time
from typing import NamedTuple

from backend import POE_8023AF
import polled
import portcfg
import sg200_web as web

log = logging.getLogger("dragoman.sg200")


class Model(NamedTuple):
    ports: tuple        # Cisco names in UniFi port order
    poe: tuple          # UniFi port numbers in the order of the PoE table


GIGABIT = tuple(f"g{i}" for i in range(1, 9))
MODELS = {"SG200-08P": Model(GIGABIT, (1, 2, 3, 4)), "SG200-08": Model(GIGABIT, ())}
TABLE_START, TABLE_END = re.compile(r"var\s+arraydata_3_1\s*=\s*(?=\[)"), re.compile(r"\s*;")


def check(ok, why):
    if not ok:
        raise ValueError(why)


class Page(HTMLParser):
    """Only the named hidden controls. The page scripts stay on the switch."""

    def __init__(self, html, title):
        super().__init__()
        check(html.rstrip().lower().endswith("</html>") and
              # Without "<" in the tag: else each start on a page of "<title<title" is searched to the end of the page.
              re.findall(r"<title[^<>]*>([^<]*)</title>", html, re.I) == ["Cisco - " + title],
              f"expected a complete Cisco {title} page")
        self.html, self.fields = html, {}
        try:
            self.feed(html)
            self.close()
        except (AssertionError, ValueError):   # an HTMLParser exception can contain part of the response
            raise ValueError(f"invalid Cisco {title} page") from None
        check(self["err_flag"] == "0", f"the switch reported an error on {title}")

    def handle_starttag(self, tag, attrs):
        if tag != "input":
            return
        data = dict(attrs)
        name = data.get("name") or ""
        if (data.get("type") or "").lower() == "hidden" and (name == "err_flag" or name.startswith("v_") or ".v_" in name):
            check(name not in self.fields, "duplicate status field")
            self.fields[name] = data.get("value", "")

    def __getitem__(self, key):
        value = self.fields.get(key)
        check(isinstance(value, str), f"missing status field {key}")
        return value.strip()

    def number(self, key):
        value = self[key]
        check(re.fullmatch("[0-9]{1,20}", value), f"expected a number in {key}")
        return int(value)

    def reading(self, key):
        value = self[key]
        check(re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,3})?", value), f"expected a reading in {key}")
        return f"{float(value):.2f}"


def flag(text, yes="Enable", no="Disable"):
    check(text in (yes, no), "unknown link or administrative state")
    return text == yes


def summary(page, chassis):
    check(page["v_1_4_3"].lower() == chassis, "the switch's MAC differs from SG200_CHASSIS")
    model = MODELS.get(page["v_1_2_8"].replace("SG ", "SG", 1))
    check(model and page["v_1_15_2"] == "1.0.8.3", "expected an SG200-08 or SG200-08P on 1.0.8.3")
    match = re.fullmatch(r"(\d{1,6}) days?, (\d\d?) hours?, (\d\d?) mins? (\d\d?) secs?", page["v_1_2_2"])
    check(match, "unknown Cisco uptime")
    days, hours, minutes, seconds = map(int, match.groups())
    check(hours < 24 and minutes < 60 and seconds < 60, "invalid Cisco uptime")
    return model, ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def links(page, model):
    for i, port in enumerate(model.ports, 1):
        prefix = f"1.{i-1}.{len(model.ports)}.v_1_1_"
        check(page[prefix + "3"] == port, "wrong port order")
        up = flag(page[prefix + "6"], "Up", "Down")
        speed = page.number(prefix + "7") if up else 0
        check(not up or speed in (10, 100, 1000), "unexpected link speed")
        yield dict(idx=i, name=f"GE{i}", up=up, speed=speed, sfp=False,
                   full_duplex=up and flag(page[prefix + "8"], "Full", "Half"),
                   enable=flag(page[prefix + "11"]), autoneg=flag(page[prefix + "12"]))


def statistics(page, port):
    # A stale selection can return perfectly good counters for a different port.
    check(page["v_1_1_3"] == page["v_1_23_1"] == port, "wrong port on Interface Statistics")

    def counter(n):
        return page.number(f"v_1_{n}_1")

    return dict(rx_bytes=counter(3), tx_bytes=counter(12), rx_errors=counter(7),
                rx_packets=sum(map(counter, (4, 5, 6))), tx_packets=sum(map(counter, (13, 14, 15))))


def poe(page, model):
    values = {}
    for row, i in enumerate(model.poe):
        prefix = f"1.{row}.{len(model.poe)}.v_1_1_"
        check(page[prefix + "2"] == model.ports[i-1] and page[prefix + "6"] == "Dot3AF", "unexpected PoE port")
        enabled = flag(page[prefix + "3"])
        status = page[prefix + "14"].lower()
        check(status in ("disabled", "searching", "delivering power", "delivering", "test", "fault", "other fault"),
              "unknown PoE state")
        on = status.startswith("delivering")
        check(not on or enabled, "power on a disabled port")
        mw = page.number(prefix + "10") if on else 0
        kind = re.fullmatch(r"Class ?([0-4])", page[prefix + "9"])
        values[i] = {"poe_mode": "auto" if enabled else "off", "poe_enable": on, "poe_good": on,
                     "poe_class": f"Class {kind[1]}" if on and kind else "Unknown",
                     "poe_power": f"{mw / 1000:.2f}", "poe_current": page.reading(prefix + "11"),
                     "poe_voltage": page.reading(prefix + "12")}
    return values


def learned(page, model):
    """({port: its addresses}, the names of other interfaces with addresses, as a link aggregation, the types of entries
    on a port that are not "Learned"). The dynamic address table is a single array in a script. Read it as data,
    including the empty last row."""
    match = TABLE_START.search(page.html)
    check(match, "missing forwarding table")
    try:
        records, end = json.JSONDecoder().raw_decode(page.html, match.end())
    except (ValueError, RecursionError):
        raise ValueError("unknown forwarding table format") from None
    check(TABLE_END.match(page.html, end), "invalid forwarding table")
    table, others, kinds = {port: [] for port in model.ports}, set(), set()
    for record in records:
        if record == []:
            continue
        check(isinstance(record, list) and len(record) == 6 and all(isinstance(v, str) for v in record),
              "invalid forwarding entry")
        port, vlan, mac, other, kind, _ = record
        if port not in table:
            others.add(port)
            continue
        if kind != "Learned":
            kinds.add(kind)
            continue
        check(port == other and
              re.fullmatch("[0-9]{1,4}", vlan) and 1 <= int(vlan) <= 4094 and
              re.fullmatch("(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac), "invalid learned address")
        table[port].append({"mac": mac.lower(), "vlan": int(vlan), "static": False, "age": 0})
    return table, others, kinds


class SG200Backend(polled.PolledBackend):
    label, docs = "sg200", "docs/sg200.md"
    features = frozenset({"device-ssh"})
    read_only = True

    def __init__(self, state_dir, mac=None):
        env = os.environ
        super().__init__(state_dir, mac, env["SG200_HOST"], GIGABIT, int(env["SG200_UPLINK"]), False, False, "")
        self.read_every = int(env.get("SG200_READ_EVERY", "60"))
        self.expected = env["SG200_CHASSIS"].lower()
        self.show_poe = env.get("SG200_POE", "0") == "1"
        self._power, self._budget = {}, 0
        self._no_power, self._left_out, self._not_learned = None, False, False      # what the log has said
        self.peer = env.get("SG200_UPLINK_MAC", "").lower()
        self.remote = int(env.get("SG200_UPLINK_PORT", "0"))
        self.source = env.get("SG200_UPLINK_SOURCE", self.peer).lower()
        self.vlan = int(env.get("SG200_UPLINK_VLAN", "1"))
        self.web = web.Web(self.host, int(env.get("SG200_PORT", "80")), env["SG200_USER"],
                           env.get("SG200_LOGIN_FILE", "/run/secrets/sg200.json"))
        atexit.register(self.web.logout)

    def neighbor(self, up, addresses):
        # An operator's cable map, only while the switch sees the given source on the uplink. No native LLDP.
        if not self.peer or not self.remote or not up:
            return []
        if not any(a["mac"] == self.source and a["vlan"] == self.vlan for a in addresses):
            return []
        return [{"chassis_id": self.peer.upper(), "local_port_idx": self.uplink, "is_wired": True,
                 "local_port_name": f"Port {self.uplink}", "port_id": f"Port {self.remote}", "port_descr": ""}]

    def read_state(self):
        for attempt in range(2):
            self.web.login()
            try:
                return self._sample()
            except web.Expired:
                if attempt:
                    raise    # repeat the whole read once, including the identity check
            except Exception:
                self.web.logout()    # perhaps an ended session in a form page() does not know: the next read logs in again
                raise

    def _sample(self):
        started = time.monotonic()

        def page(path, port=None):
            if time.monotonic() - started >= 45:
                raise TimeoutError("SG200 read took too long")
            return Page(self.web.page(path, port), web.READING[path])

        model, uptime = summary(page(web.SUMMARY), self.expected)
        self._hardware = next(name for name, m in MODELS.items() if m is model), "1.0.8.3"      # the one summary() takes
        ports = list(links(page(web.PORTS), model))
        power, budget = self.power(page, model) if self.show_poe and model.poe else ({}, 0)
        table, others, kinds = learned(page(web.ADDRESSES), model)
        if others and not self._left_out:
            log.info("sg200: left out the addresses on %.100r: only GE1 to GE8 are shown (%s)", sorted(others), self.docs)
            self._left_out = True
        if kinds and not self._not_learned:
            log.info("sg200: left out the addresses of type %.100r: only learned ones are shown; please report this (%s)",
                     sorted(kinds), self.docs)
            self._not_learned = True
        rows = []
        for link, name in zip(ports, model.ports):
            if link["up"]:
                link["counters"] = statistics(page(web.COUNTERS, name), name)
                if link["idx"] != self.uplink:
                    link["macs"] = table[name]
            rows.append(polled.row(**link))
        peers = self.neighbor(rows[self.uplink-1]["up"], table[model.ports[self.uplink-1]])
        # Keep all readings from the last good sample together, including the PoE hooks.
        self.chassis, self._power, self._budget = self.expected, power, budget
        self.uplink_remote_port = self.remote if peers else None
        return rows, {"uptime": uptime}, peers, {}

    def power(self, page, model):
        """(readings, budget), or nothing when the pages are not as expected: the ports are worth showing without them."""
        try:
            power, budget, problem = poe(page(web.POWER), model), page(web.BUDGET).number("v_1_3_1"), None
        except ValueError as exc:
            power, budget, problem = {}, 0, str(exc)
        if problem and problem != self._no_power:
            log.info("sg200: PoE is not shown, its pages are not as expected (%s); please report this (%s)", problem, self.docs)
        self._no_power = problem
        return power, budget

    def poe_ports(self):
        return dict.fromkeys(self._power, POE_8023AF)

    def poe_budget(self):
        return self._budget

    def poe_status(self):
        return self._power

    def read_config(self):
        return portcfg.Config({p["port_idx"]: portcfg.Port(enabled=p["enable"]) for p in self.table()})

    def apply(self, system_cfg):
        # Only compare what Port Settings tells us. No seeding the controller with guessed VLANs.
        want, _ = portcfg.parse(system_cfg, len(self.ports))
        for i, port in self.read_config().ports.items():
            if want.ports[i].enabled != port.enabled:
                log.info("sg200: port %d is %s, left as it is (read-only)", i, "enabled" if port.enabled else "disabled")
        return True    # nothing is ever sent, so do not leave the device Provisioning

    def push(self, want, live):
        raise AssertionError("the SG200 backend is read-only")

    def reboot(self, reply):
        return False

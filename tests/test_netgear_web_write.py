"""Changing a Netgear GS308Ev4 (agent/netgear_web.py with NETGEAR_WEB_APPLY=1), against the web server of test_netgear_web that also
takes the switch's two forms and shows the result on its pages, as its own JavaScript sends them."""
import os
import re
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

import tests.util
import lifecycle
import netgear_web
import portcfg
import settings
from tests import test_netgear_web as web

VLANS = (1, 10, 20, 30, 40, 50)
PORTS = {1: 30, 2: 20, 3: 30, 4: 30, 5: 30, 6: "ALL", 7: "ALL", 8: "ALL"}      # as on the fixture's pages
NAMES = {6: "server1", 7: "server2", 8: "Uplink"}


def cfg(ports=None, names=None, off=(), vlans=VLANS, text=""):
    """The controller's config for {port: VLAN or "ALL"}: what differs from the fixture's pages."""
    ports, names = {**PORTS, **(ports or {})}, {**NAMES, **(names or {})}
    out = ["switch.stp.status=enabled"] + [f"switch.port.{i}.opmode=switch" for i in PORTS]     # as the controller: a line for every port
    for k, v in enumerate(vlans, 1):
        out += [f"switch.vlan.{k}.id={v}", f"switch.vlan.{k}.mode=tagged"]
        out += [f"switch.vlan.{k}.port.{i}.mode={'untagged' if v == p else 'exclude'}" for i, p in ports.items() if p != "ALL"]
    out += [f"switch.port.{i}.pvid={p}" for i, p in ports.items() if p != "ALL"]
    out += [f"switch.port.{i}.name={name}" for i, name in names.items()]
    out += [f"switch.port.{i}.status=disabled" for i in off]
    return "\n".join([*out, text])


class Switch(web.Switch):
    def __init__(self):
        super().__init__()
        self.RequestHandlerClass = Handler
        self.forms, self.key = [], 0
        self.answer = {}          # {page: what it answers instead of doing it}
        self.silent = False       # does what it is told and closes the connection
        self.deaf = False         # says yes and does nothing
        self.then = {}            # {number of a form: called after it, before the answer}
        self.new_key()

    def move(self, port, vlan):
        """Somebody gives an Access port another VLAN on the page."""
        self.change("/vlan.cgi", rf"(name='pot{port}BscQAcsVlanidTxt'[^>]*>)[^<]*", rf"\g<1>{vlan} - x")

    def set(self, port, key, value):
        """The same for a setting on the dashboard."""
        head, *ports = self.pages["/dashboard.cgi"].split('<li class="list_item index_li">')
        ports[port - 1], n = re.subn(rf'(class="{key}" value=)"[^"]*"', rf'\g<1>"{value}"', ports[port - 1])
        assert n == 1, key
        self.pages["/dashboard.cgi"] = '<li class="list_item index_li">'.join([head, *ports])

    def add(self, vlan):
        self.change("/vlan.cgi", "(?=<input type='hidden' id='vlanNum')", f"<span vid-3>{vlan}</span><span vnm-3 untrans>x</span>\n")

    def new_key(self):
        self.key += 1
        for page in ("/dashboard.cgi", "/vlan.cgi"):
            self.pages[page] = re.sub(r"(id='hash' value=)\"\w+\"", rf'\g<1>"{self.key:032d}"', self.pages[page])

    def change(self, page, pattern, new):
        self.pages[page], n = re.subn(pattern, new, self.pages[page], count=1)
        assert n == 1, (page, pattern)

    def vlan_form(self, form):
        if form["page"] == "vlanCfg":
            assert form["Action"] == "Apply" and form["vlanNum"] == str(self.pages["/vlan.cgi"].count("<span vid-3>"))
            self.change("/vlan.cgi", "(?=<input type='hidden' id='vlanNum')",
                        f"<span vid-3>{form['VLAN_ID']}</span><span vnm-3 untrans>{form['VLAN_NAME']}</span>\n")
            return
        for i in range(8):
            v = form[f"port{i}"]
            assert v == "ALL" or f"<span vid-3>{v}<" in self.pages["/vlan.cgi"], v
            self.change("/vlan.cgi", rf"pot-mod='\w+' name-3='port{i}'", f"pot-mod='{'Trunk' if v == 'ALL' else 'Access'}' name-3='port{i}'")
            if v != "ALL":
                self.change("/vlan.cgi", rf"(name='pot{i + 1}BscQAcsVlanidTxt'[^>]*>)[^<]*", rf"\g<1>{v} - x")

    def port_form(self, form):
        i = next(int(k[4:]) for k in form if k.startswith("port"))
        head, *ports = self.pages["/dashboard.cgi"].split('<li class="list_item index_li">')
        p = re.sub(r'(class="portName" value=)"[^"]*"', lambda m: f'{m[1]}"{form["DESCRIPTION"]}"', ports[i - 1])
        p = re.sub(r'<span>\w+</span>(\s*<input type="hidden" class="Speed" value=)"."',
                   lambda m: f'<span>{"Disable" if form["SPEED"] == "2" else "Auto"}</span>{m[1]}"{form["SPEED"]}"', p)
        for key, field in (("ingressRate", "IngressRate"), ("egressRate", "EgressRate"), ("flowCtr", "FLOW_CONTROL")):
            p = re.sub(rf'(class="{key}" value=)"[^"]*"', lambda m, v=form[field]: f'{m[1]}"{v}"', p)
        ports[i - 1] = p
        self.pages["/dashboard.cgi"] = '<li class="list_item index_li">'.join([head, *ports])


class Handler(web.Handler):
    def do_POST(self):
        s = self.server
        if self.path in ("/login.cgi", "/logout.cgi"):
            return super().do_POST()
        text = self.rfile.read(int(self.headers["Content-Length"])).decode()
        form = dict(urllib.parse.parse_qsl(text, keep_blank_values=True))
        s.seen.append(f"POST {self.path}")
        if not s.users or self.headers.get("Cookie") != "SID=abc`\\d":
            return self.answer(web.OUT)
        if form.pop("hash") != f"{s.key:032d}":
            return self.answer("CHECK HASH FAILED")
        s.forms.append((self.path, form, text))
        said = s.answer.get(self.path)
        if said:
            s.then.pop(len(s.forms), lambda: None)()
            return self.answer(said)
        if not s.deaf:
            (s.vlan_form if self.path == "/8021qBasic.cgi" else s.port_form)(form)
        silent = s.silent
        s.then.pop(len(s.forms), lambda: None)()
        s.new_key()
        if silent:
            self.close_connection = True
            return None
        return self.answer("<div>the page again</div>" if self.path == "/8021qBasic.cgi" else "SUCCESS")


class Write(unittest.TestCase):
    def setUp(self):
        self.switch = Switch()
        threading.Thread(target=self.switch.serve_forever, daemon=True).start()
        self.addCleanup(self.switch.server_close)
        self.addCleanup(self.switch.shutdown)
        for patch in (mock.patch.object(netgear_web, "CONFIRM", 0.5), mock.patch("polled.time.sleep")):
            patch.start()
            self.addCleanup(patch.stop)
        self.before = dict(self.switch.pages)

    def reset(self):
        self.switch.pages, self.switch.forms, self.switch.full, self.switch.answer = dict(self.before), [], False, {}
        self.switch.new_key()

    def make(self, released=True, **more):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {**web.ENV, "NETGEAR_WEB_HOST": "127.0.0.1", "NETGEAR_WEB_PORT": str(self.switch.server_port), "NETGEAR_WEB_PW": "secret123",
               "NETGEAR_WEB_APPLY": "1", **more}
        with mock.patch.dict(os.environ, env):
            b = netgear_web.NetgearWebBackend(tmp.name)
        if released:
            self.assertIs(b.apply(cfg()), True)
            self.assertFalse(b.first.held)
            self.assertEqual(self.switch.forms, [])
        return b

    def apply(self, b, text):
        with self.assertLogs("dragoman", "INFO") as log:
            result = b.apply(text)
        self.log = "\n".join(log.output)
        return result

    def live(self, b):
        c = b.read_config()
        return {i: "ALL" if p.tagged == portcfg.ALL else p.native for i, p in c.ports.items()}

    def test_the_first_config_waits_until_it_matches(self):
        b = self.make(released=False)
        self.assertEqual(self.apply(b, cfg({3: 10})), lifecycle.HELD)
        self.assertEqual(self.switch.forms, [])
        self.assertIs(self.apply(b, cfg()), True)
        self.assertIs(self.apply(b, cfg({3: 10})), True)
        self.assertEqual(len(self.switch.forms), 1)

    def test_the_vlan_of_a_port(self):
        b = self.make()
        self.assertIs(self.apply(b, cfg({3: 10})), True)
        (path, form, _), = self.switch.forms
        self.assertEqual((path, form), ("/8021qBasic.cgi", {"page": "portCfg", "port0": "30", "port1": "20", "port2": "10", "port3": "30",
                                                            "port4": "30", "port5": "ALL", "port6": "ALL", "port7": "ALL"}))
        self.assertEqual(self.live(b), {**PORTS, 3: 10})
        self.assertIn("read back over a new connection", self.log)
        self.assertEqual(self.switch.users, 0)

    def test_a_trunk_and_back(self):
        b = self.make()
        self.assertIs(self.apply(b, cfg({3: "ALL"})), True)
        self.assertEqual(self.live(b)[3], "ALL")
        self.assertIs(self.apply(b, cfg()), True)
        self.assertEqual(self.live(b), PORTS)

    def test_a_new_vlan_comes_before_the_port_that_uses_it(self):
        b = self.make()
        self.assertIs(self.apply(b, cfg({3: 70}, vlans=(*VLANS, 70, 80))), True)
        self.assertEqual([(f["page"], f.get("VLAN_ID"), f.get("vlanNum"), f.get("VLAN_NAME")) for _, f, _ in self.switch.forms],
                         [("vlanCfg", "70", "6", "VLAN70"), ("vlanCfg", "80", "7", "VLAN80"), ("portCfg", None, None, None)])
        self.assertEqual(self.live(b)[3], 70)

    def test_no_vlan_is_deleted(self):
        b = self.make()
        self.assertIs(b.apply(cfg(vlans=(1, 10, 20, 30))), True)
        self.assertEqual(self.switch.forms, [])

    def test_name_and_off_keep_the_ports_other_settings(self):
        part = self.switch.pages["/dashboard.cgi"].split('<li class="list_item index_li">')
        part[3] = part[3].replace('class="ingressRate" value="1"', 'class="ingressRate" value="4"').replace(
            'class="flowCtr" value="2"', 'class="flowCtr" value="1"').replace('class="Speed" value="1"', 'class="Speed" value="6"')
        self.switch.pages["/dashboard.cgi"] = '<li class="list_item index_li">'.join(part)
        b = self.make()
        self.assertIs(self.apply(b, cfg(names={3: "TV & co"})), True)
        path, form, text = self.switch.forms.pop()
        self.assertEqual((path, form), ("/port_status.cgi", {"port3": "checked", "SPEED": "6", "FLOW_CONTROL": "1", "DESCRIPTION": "TV & co",
                                                             "IngressRate": "4", "EgressRate": "1", "priority": "0"}))
        self.assertIn("DESCRIPTION=TV%20%26%20co", text)
        # Off: the controller takes the port out of its VLANs too, and it keeps the one it has.
        self.assertIs(self.apply(b, cfg({3: 1}, names={3: "TV & co"}, off=(3,))), True)
        self.assertEqual([(p, f["SPEED"]) for p, f, _ in self.switch.forms], [("/port_status.cgi", "2")])
        self.assertEqual((b.read_config().ports[3].enabled, self.live(b)), (False, PORTS))
        self.assertIs(self.apply(b, cfg(names={3: "TV & co"})), True)
        self.assertEqual(self.switch.forms[-1][1]["SPEED"], "1")
        self.assertTrue(b.read_config().ports[3].enabled)

    def test_a_long_name(self):
        b = self.make()
        self.assertIs(self.apply(b, cfg(names={3: "a name of over 16 characters"})), True)
        self.assertEqual(self.switch.forms[0][1]["DESCRIPTION"], "a name of over 1")
        self.assertIn("names of up to 16 characters", self.log)
        self.assertIs(b.apply(cfg(names={3: "a name of over 16 characters"})), True)
        self.assertEqual(len(self.switch.forms), 1)

    def test_the_uplink_keeps_its_name(self):
        b = self.make()
        self.assertIs(self.apply(b, cfg(names={8: "To the router"})), True)
        self.assertIn("the uplink's name is not changed", self.log)
        self.assertEqual(self.switch.forms, [])

    def test_what_is_refused_whole(self):
        for words, text, more in (("port 8 is in NETGEAR_WEB_UPLINK", cfg({3: 10, 8: 30}), {}),
                                  ("port 8 is in NETGEAR_WEB_UPLINK", cfg({3: 10}, off=(8,)), {}),
                                  ("port 2 is in NETGEAR_WEB_PROTECT", cfg({2: 10, 3: 10}), {"NETGEAR_WEB_PROTECT": "2,6"}),
                                  ("port 1 (NETGEAR_WEB_UPLINK) has no link", cfg({3: 10}, {1: ""}), {"NETGEAR_WEB_UPLINK": "1"}),
                                  ("VLANs [4094]", cfg({3: 4094}, vlans=(*VLANS, 4094)), {}),
                                  # An untagged VLAN and a tagged one; tagged in some VLANs only; in none.
                                  ("ports [3]: this switch has only", cfg(text="switch.vlan.2.port.3.mode=tagged"), {}),
                                  ("ports [6]: this switch has only", cfg(text="switch.vlan.2.port.6.mode=exclude"), {}),
                                  ("ports [6]: this switch has only", cfg(text="\n".join(
                                      f"switch.vlan.{k}.port.6.mode=exclude" for k in range(1, 7))), {})):
            with self.subTest(words):
                b = self.make(**more)
                self.assertIs(self.apply(b, text), False)
                self.assertIn("NOT SENT", self.log)
                self.assertIn(words, self.log)
                self.assertEqual((self.switch.forms, self.switch.pages), ([], self.before))

    def test_a_switch_it_does_not_change(self):
        for page, old, new, words in (("/vlan.cgi", "id='vlanMod' value=\"3\"", "id='vlanMod' value=\"0\"", "choose Basic 802.1Q VLAN"),
                                      ("/vlan.cgi", "id='vlanMod' value=\"3\"", "id='vlanMod' value=\"4\"", "Advanced 802.1Q VLAN"),
                                      ("/dashboard.cgi", "id='lag_1_state' value='Link Down'", "id='lag_1_state' value='Link Up'", "aggregation"),
                                      ("/dashboard.cgi", 'class="egressRate"', 'class="other"', "does not show egressRate")):
            with self.subTest(words):
                self.switch.pages = dict(self.before)
                b = self.make()
                self.assertIn(old, self.switch.pages[page])
                self.switch.pages[page] = self.switch.pages[page].replace(old, new, 1)
                self.assertIsNot(self.apply(b, cfg({3: 10})), True)
                self.assertIn(words, self.log)
                self.assertEqual(self.switch.forms, [])

    def test_a_change_made_on_the_page_in_the_meantime(self):
        b = self.make()
        read = b.read_config

        def then_somebody_else():
            live = read()
            self.switch.change("/vlan.cgi", "(name='pot5BscQAcsVlanidTxt'[^>]*>)[^<]*", r"\g<1>40 - x")
            b.read_config = read
            return live
        b.read_config = then_somebody_else
        self.assertIsNone(self.apply(b, cfg({3: 10})))
        self.assertIn("somebody changed", self.log)
        self.assertEqual((self.switch.forms, self.live(b)[5]), ([], 40))

    def test_any_setting_changed_between_the_comparison_and_the_sending(self):
        for what in (lambda s: s.set(3, "ingressRate", "4"), lambda s: s.set(3, "egressRate", "4"), lambda s: s.set(4, "flowCtr", "1"),
                     lambda s: s.add(60)):
            with self.subTest():
                self.reset()
                b = self.make()
                read, changed = b.read_config, []

                def then_somebody_else():
                    live = read()
                    if not changed:
                        changed.append(what(self.switch))
                    return live
                b.read_config = then_somebody_else
                self.assertIsNone(self.apply(b, cfg({3: 70}, names={3: "TV"}, vlans=(*VLANS, 70))))
                self.assertIn("somebody changed", self.log)
                self.assertEqual(self.switch.forms, [])
                self.assertIs(self.apply(b, cfg({3: 70}, names={3: "TV"}, vlans=(*VLANS, 70))), True)
                self.assertEqual(self.live(b)[3], 70)

    def test_a_change_made_between_two_forms_stays(self):
        b = self.make()
        self.switch.then = {1: lambda: (self.switch.move(5, 40), self.switch.add(60)), 3: lambda: self.switch.set(3, "ingressRate", "4")}
        self.assertIs(self.apply(b, cfg({3: 70}, names={3: "TV", 4: "PC"}, vlans=(*VLANS, 70, 80))), True)
        self.assertEqual([f.get("vlanNum") for _, f, _ in self.switch.forms][:2], ["6", "8"])
        self.assertEqual(self.live(b), {**PORTS, 3: 70, 5: 40})
        self.assertEqual(self.switch.forms[3][1]["IngressRate"], "4")

    def test_a_change_on_another_port_does_not_undo_a_good_one(self):
        b = self.make(NETGEAR_WEB_PROTECT="2")
        self.switch.then = {1: lambda: self.switch.move(2, 40)}
        self.assertIs(self.apply(b, cfg({3: 10})), True)
        self.assertEqual((len(self.switch.forms), self.live(b)), (1, {**PORTS, 2: 40, 3: 10}))

    def test_an_undo_touches_only_what_the_agent_changed(self):
        b = self.make(NETGEAR_WEB_PROTECT="2")

        def somebody():
            self.switch.move(2, 40)              # protected
            self.switch.change("/vlan.cgi", "pot-mod='Trunk' name-3='port7'", "pot-mod='Access' name-3='port7'")      # the uplink
            self.switch.set(4, "portName", "theirs")
        self.switch.answer = {"/port_status.cgi": "ml548"}
        self.switch.then = {2: somebody}
        self.assertIs(self.apply(b, cfg({3: 10}, names={3: "TV"})), False)
        self.assertEqual((self.live(b), b.read_config().ports[4].name), ({**PORTS, 2: 40, 8: 1}, "theirs"))

    def test_an_undo_leaves_a_changed_port_that_somebody_changed_again(self):
        b = self.make()
        self.switch.answer = {"/port_status.cgi": "ml548"}
        self.switch.then = {2: lambda: self.switch.move(3, 40)}
        self.assertIsNone(self.apply(b, cfg({3: 10, 4: 20}, names={3: "TV"})))
        self.assertEqual(self.live(b), {**PORTS, 3: 40})
        self.assertIn("port 3", self.log)

    def test_a_setting_that_somebody_changed_before_its_form_stays(self):
        b = self.make()
        self.switch.then = {1: lambda: self.switch.set(3, "portName", "theirs")}
        self.assertIs(self.apply(b, cfg({3: 10}, names={3: "TV"})), False)
        self.assertIn("somebody changed port 3 (name) in the meantime", self.log)
        self.assertEqual((self.live(b), b.read_config().ports[3].name), (PORTS, "theirs"))
        self.assertEqual({p for p, *_ in self.switch.forms}, {"/8021qBasic.cgi"})

    def test_an_undo_needs_the_old_vlan(self):
        b = self.make()
        self.switch.answer = {"/port_status.cgi": "ml548"}
        self.switch.then = {2: lambda: self.switch.change("/vlan.cgi", "<span vid-3>20</span>", "")}
        self.assertIsNone(self.apply(b, cfg({2: 10}, names={2: "TV"})))
        self.assertIn("no longer has the VLANs [20]", self.log)
        self.assertEqual((len(self.switch.forms), b.unsettled()), (2, False))

    def test_an_undo_sends_nothing_in_another_vlan_mode_or_with_an_aggregation(self):
        for words, page, old, new in (("Advanced 802.1Q VLAN", "/vlan.cgi", "id='vlanMod' value=\"3\"", "id='vlanMod' value=\"4\""),
                                      ("no VLANs", "/vlan.cgi", "id='vlanMod' value=\"3\"", "id='vlanMod' value=\"0\""),
                                      ("aggregation", "/dashboard.cgi", "id='lag_1_state' value='Link Down'", "id='lag_1_state' value='Link Up'")):
            with self.subTest(words):
                self.reset()
                b = self.make()
                self.switch.answer = {"/port_status.cgi": "ml548"}
                self.switch.then = {2: lambda: self.switch.change(page, old, new)}
                self.assertIsNone(self.apply(b, cfg({3: 10}, names={3: "TV"})))
                self.assertEqual(len(self.switch.forms), 2)
                self.assertIn(words, self.log)
                self.assertIn("port 3 VLAN 30", self.log)
                self.assertFalse(b.unsettled())

    def test_a_login_refused_before_anything_is_sent(self):
        for full, wait in ((True, netgear_web.FULL), (False, netgear_web.REFUSED)):
            with self.subTest(full=full):
                b = self.make()
                read = b.read_config

                def then_no_login():
                    live = read()
                    self.switch.full, self.switch.wanted = full, None
                    return live
                with mock.patch.object(b, "read_config", then_no_login):
                    self.assertIsNone(self.apply(b, cfg({3: 10})))
                self.assertIn("nothing was sent", self.log)
                self.assertNotIn("old settings", self.log)
                self.assertEqual((self.switch.forms, b.web.wait, b.unsettled()), ([], wait, False))
                self.switch.full, self.switch.wanted = False, netgear_web.digest("secret123", "1297427084")

    def test_a_connection_that_breaks_during_the_undo(self):
        b = self.make()
        self.switch.answer = {"/port_status.cgi": "ml548"}

        def breaks():
            self.switch.deaf = self.switch.silent = True      # the undo's first form gets lost

        def works():
            self.switch.deaf = self.switch.silent = False
        self.switch.then = {2: breaks, 3: works}
        self.assertIs(self.apply(b, cfg({3: 10}, names={3: "TV"})), False)
        self.assertEqual((len(self.switch.forms), self.live(b)), (4, PORTS))

    def test_too_many_users_after_the_change(self):
        for works in (True, False):
            with self.subTest(works=works):
                self.reset()
                b = self.make()
                self.switch.answer = {} if works else {"/port_status.cgi": "ml548"}
                self.switch.then = {2: lambda: setattr(self.switch, "full", True)}
                self.assertIsNone(self.apply(b, cfg({3: 10}, names={3: "TV"})))
                self.assertIn("tried again", self.log)
                self.switch.full = False
                with self.assertLogs("dragoman", "INFO") as log:
                    self.assertIsNone(b._reconcile(drift=True))              # the pause is not over
                self.assertIn("earlier change to undo first", "".join(log.output))
                b.web.until = 0
                with self.assertLogs("dragoman", "INFO"):
                    b._reconcile(drift=True)
                self.assertFalse(b.unsettled())
                self.assertEqual(self.live(b), {**PORTS, 3: 10} if works else PORTS)
                self.assertEqual(len(self.switch.forms), 2 if works else 3)      # what worked is not undone

    def test_the_switch_says_no(self):
        b = self.make()
        self.switch.answer = {"/port_status.cgi": "ml548"}      # the VLANs are changed by then
        self.assertIs(self.apply(b, cfg({3: 10}, names={3: "TV"})), False)
        self.assertIn("the switch answered 'ml548'", self.log)
        self.assertIn("has the settings from before the change again", self.log)
        self.assertEqual([f.get("port2") for _, f, _ in self.switch.forms if f.get("page")], ["10", "30"])
        self.assertEqual(self.live(b), PORTS)

    def test_a_connection_that_breaks_after_the_change(self):
        b = self.make()
        self.switch.silent = True
        self.assertIs(self.apply(b, cfg({3: 10})), True)
        self.assertIn("broke off", self.log)
        self.assertEqual(self.live(b), {**PORTS, 3: 10})
        # The second of two forms is never sent then: the first is undone.
        self.assertIs(self.apply(b, cfg({3: 20}, names={3: "TV"})), False)
        self.assertEqual(self.live(b), {**PORTS, 3: 10})

    def test_a_change_that_does_not_read_back(self):
        b = self.make()
        self.switch.deaf = True
        self.assertIs(self.apply(b, cfg({3: 10})), False)
        self.assertIn("NOT CONFIRMED", self.log)
        self.assertEqual(self.live(b), PORTS)

    def test_a_switch_that_is_gone_after_the_change(self):
        b = self.make()
        first = b.read_config()

        def gone():
            if self.switch.forms:
                raise OSError("gone")
            return first
        b.read_config = gone
        self.assertIsNone(self.apply(b, cfg({3: 10})))
        self.assertIn("WARNING: the old settings of 127.0.0.1 are not confirmed", self.log)
        self.assertIn("Before the change: port 3 VLAN 30", self.log)
        self.assertTrue(b.unsettled())

    def test_drift_is_put_right(self):
        b = self.make()
        self.switch.change("/vlan.cgi", "(name='pot5BscQAcsVlanidTxt'[^>]*>)[^<]*", r"\g<1>40 - x")
        with self.assertLogs("dragoman", "INFO"):
            self.assertIs(b._reconcile(drift=True), True)
        self.assertEqual(self.live(b), PORTS)

    def test_only_its_own_forms(self):
        b = self.make()
        self.switch.seen = []
        for path in ("/vlanMod.cgi", "/8021qAdvanced.cgi", "/portPVID.cgi", "/lag.cgi", "/ip_dhcp.cgi", "/device_reboot.cgi", "/switch_name.cgi"):
            with self.assertRaises(AssertionError):
                b.web._request("POST", path, {})
        for apply, more in (("0", {}), ("0", {"NETGEAR_WEB_SHOW_VLANS": "1"})):
            b = self.make(released=False, NETGEAR_WEB_APPLY=apply, **more)
            for path in ("/8021qBasic.cgi", "/port_status.cgi"):
                with self.assertRaises(AssertionError):
                    b.web._request("POST", path, {})
            with self.assertRaises(AssertionError):
                b.push(None, None)
            self.assertIs(b.apply(cfg({3: 10})), True)
        self.assertEqual({p for p in self.switch.seen if p.startswith("POST")}, {"POST /login.cgi", "POST /logout.cgi"})

    def test_settings(self):
        env = {**web.ENV, "NETGEAR_WEB_APPLY": "1", "NETGEAR_WEB_PROTECT": "2,6-7"}
        self.assertEqual(settings.validate(env)[0], [])
        self.assertEqual(self.make().capabilities()["switch_caps"]["vlan_caps"], 6)
        with self.assertRaisesRegex(ValueError, "NETGEAR_WEB_PROTECT names port 9"):
            self.make(released=False, NETGEAR_WEB_PROTECT="9").read_config()


if __name__ == "__main__":
    unittest.main()

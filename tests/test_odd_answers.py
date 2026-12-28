"""A switch that gives answers of another shape while a change is checked: the change is undone, or was made, and is never left as it is by
an exception. For the backends that write over SNMP or through a web page, each against the simulated switch of its own tests."""
import copy
import logging
import os
import random
import re
import unittest

import tests.util  # noqa: F401  (puts agent/ on the path)
import horaco_more as more
from tests import test_catalyst, test_gs348t, test_horaco_write, test_swos, test_swos_full_write, test_tplink

ROUNDS = int(os.environ.get("ODD_ROUNDS", "8"))


def other(rng, value):
    """`value` with another shape."""
    if isinstance(value, (list, dict)) and value and rng.random() < 0.8:
        value = copy.copy(value)
        k = rng.choice(list(value) if isinstance(value, dict) else range(len(value)))
        if rng.random() < 0.3:
            del value[k]
        else:
            value[k] = other(rng, value[k])
        return value
    return rng.choice([x for x in (7, -1, "xy", "41", b"\1", None, [], {}, [None], [[1]], {"error": "busy"}, 1 << 70) if type(x) is not type(value)])


def other_page(rng, text):
    """A web page with some cells, rows, or numbers less or other."""
    cut = rng.choice((r"<t[dh][^>]*>", r"<tr[^>]*>", r"</t[dh]>", r"\d+", r"<option[^>]*>", r"<input[^>]*>", r",", r"\w+:"))
    share, word = rng.choice((0.03, 0.3, 1)), rng.choice(("", "9", "x"))
    return re.sub(cut, lambda m: word if rng.random() < share else m[0], text)


class Until(logging.Handler):
    """`on` from the first write until the agent says that the change is not confirmed."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.on, self.over = False, False

    def wrote(self):
        self.on = not self.over

    def emit(self, record):
        if "NOT CONFIRMED" in record.getMessage():
            self.on, self.over = False, True


class OddAnswers(unittest.TestCase):
    def check(self, make, parts):
        """`make()` gives a backend and apply(), which makes a change; `parts(b, now, rng)` puts odd answers in its way and gives state()."""
        goal = None
        for seed in range(-1, ROUNDS):
            with self.subTest(seed=seed):
                rng, now = random.Random(seed), Until()
                b, apply = make()
                state = parts(b, now, rng)
                before = copy.deepcopy(state())
                logger = logging.getLogger("dragoman")
                logger.addHandler(now)
                self.addCleanup(logger.removeHandler, now)
                now.over = seed < 0
                with self.assertLogs("dragoman", "INFO") as logs:
                    logger.addHandler(now)           # assertLogs takes the handlers away
                    result = apply()
                if seed < 0:
                    goal = copy.deepcopy(state())
                    self.assertIs(result, True)
                    self.assertNotEqual(goal, before)
                else:
                    self.assertIn(result, (True, False), logs.output[-3:])
                    self.assertEqual(state(), goal if result else before, logs.output[-3:])

    def snmp(self, b, now, rng):
        ask, write = b.client._ask, b.writer.set

        def wrote(binds):
            write(binds)
            now.wrote()

        def odd(*args):
            got = ask(*args)
            return [(oid, other(rng, v) if v is not None and rng.random() < 0.3 else v) for oid, v in got] if now.on else got
        b.client._ask, b.writer.set = odd, wrote
        return lambda: dict(self.sw.m)

    def case(self, module, name):
        case = getattr(module, name)()
        self.addCleanup(case.doCleanups)
        return case

    def test_gs348t(self):
        def make():
            case = self.case(test_gs348t, "T")
            b = case.make()
            self.sw = case.sw
            return b, lambda: b.apply(test_gs348t.cfg({5: {"access": 20}}))
        self.check(make, self.snmp)

    def test_catalyst(self):
        def make():
            case = self.case(test_catalyst, "CatalystTest")
            b = case.make()
            self.sw = case.sw
            return b, lambda: b.apply(test_catalyst.config({4: {"access": 4, "name": "Printer"}}))
        self.check(make, self.snmp)

    def swos(self, b, now, rng):
        real = b.api

        class Api:
            def __call__(self, *args):
                got = real(*args)
                if args[0] == "POST":
                    now.wrote()
                return other(rng, got) if now.on and got is not None and rng.random() < 0.5 else got

            def post(self, *args):
                real.post(*args)
                now.wrote()
        b.api = Api()
        return lambda: {k: sorted(sorted(v.items()) for v in page) if k == "vlan.b" else page for k, page in self.sw.pages.items()}

    def test_swos(self):
        def make():
            case = self.case(test_swos, "SwosTest")
            b = case.start()
            self.sw = case.switch
            return b, lambda: case.apply({**test_swos.same(), 3: test_swos.access(4)})
        self.check(make, self.swos)

    def test_swos_full(self):
        def make():
            case = self.case(test_swos_full_write, "Case")
            b = case.start(change=test_swos_full_write.in_vlan_1(test_swos_full_write.UPLINK))
            self.sw = case.switch
            return b, lambda: b.apply(case.controller(p6={"native": 1, "tagged": set()}, p3={"native": 30}))
        self.check(make, self.swos)

    def web(self, b, now, rng):
        name = "_page" if hasattr(b.web, "_page") else "get"
        read = getattr(b.web, name)

        def page(path, *args, **query):
            text = read(path, *args, **query)
            if path in ("qvlanSet.cgi", "vlanPvidSet.cgi", "port_setting.cgi"):
                now.wrote()
                return text
            return other_page(rng, text) if now.on else text
        setattr(b.web, name, page)
        if hasattr(b.web, "send"):
            send = b.web.send

            def sent(*args):
                try:
                    return send(*args)
                finally:
                    now.wrote()
            b.web.send = sent
        return lambda: {k: v for k, v in self.sw.run.items() if k != "names"}

    def test_tplink(self):
        def make():
            case = self.case(test_tplink, "TplinkTest")
            b = case.start()
            self.sw = case.switch
            return b, lambda: case.apply({**test_tplink.same(), 2: test_tplink.access(2)})
        self.check(make, self.web)

    def test_horaco(self):
        for kind in test_horaco_write.KINDS:
            def make():
                case = self.case(test_horaco_write, "Case")
                self.sw, b = case.start(kind)
                return b, lambda: b.apply(test_horaco_write.cfg(self.sw.ports, case.same(p3=(20, (10,))), (10, 20)))
            with self.subTest(kind):
                self.check(make, self.web)

    # --- answers the random ones seldom hit
    def run_with(self, now, apply):
        with self.assertLogs("dragoman", "INFO") as logs:
            logging.getLogger("dragoman").addHandler(now)
            result = apply()
        return result, "\n".join(logs.output)

    def test_swos_full_a_vlan_without_a_field_after_the_undo(self):
        case = self.case(test_swos_full_write, "Case")
        b, now = case.start(drop={"fwd.b"}, change=test_swos_full_write.in_vlan_1(test_swos_full_write.UPLINK)), Until()
        real = b.api

        class Api:
            post = real.post

            def __call__(self, page):
                got = real(page)
                return [{k: v for k, v in row.items() if k != "piso"} for row in got] if page == "vlan.b" and now.over else got
        b.api = Api()
        result, said = self.run_with(now, lambda: b.apply(case.controller(p3={"native": 30})))
        self.assertIsNone(result)
        self.assertIn("WARNING: the old settings", said)
        case.same = test_swos_full_write.Breaking.same.__get__(case)
        case.same()                 # they are back all the same

    def test_tplink_says_before_the_undo_that_it_has_fewer_ports(self):
        case = self.case(test_tplink, "TplinkTest")
        b, now = case.start(drop={"vlanPvidSet.cgi"}), Until()
        b.uplink, real = 1, b._read_raw

        def fewer(get):
            got = real(get)
            if now.over:
                got.count = 4
                for name in ("pvids", "lags", "state", "speed", "flow", "actual"):
                    setattr(got, name, getattr(got, name)[:4])
            return got
        b._read_raw = fewer
        result, said = self.run_with(now, lambda: case.apply({**test_tplink.same(), 3: test_tplink.access(2)}))
        self.assertIsNone(result)
        self.assertIn("did not take the old settings back", said)

    def test_horaco_a_page_without_its_table(self):
        case = self.case(test_horaco_write, "Case")
        s, b = case.start("v1")
        get, now, before = b.web.get, Until(), copy.deepcopy(s.run)
        b.web.get = lambda path, form=None: "" if path == more.MIRROR and s.forms and not now.over else get(path, form)
        result, said = self.run_with(now, lambda: b.apply(test_horaco_write.cfg(s.ports, case.same(p3=(10, ())), (10,))))
        self.assertIs(result, False)
        self.assertIn("runs its settings from before", said)
        self.assertEqual(s.run, before)


if __name__ == "__main__":
    unittest.main()

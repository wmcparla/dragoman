"""What the clients of the web services do with an endless answer and with a redirect
(agent/webread.py). A real server on 127.0.0.1; plain HTTP, as the limits do not depend on TLS."""
import contextlib
import http.client
import http.server
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import cisco
import controller_api
import engenius
import horaco
import routeros
import rtlplayground_client
import swos
import tplink
import webread

LIMIT = 100_000


class _Server(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        self.seen.append((self.path, self.headers.get("Authorization") or self.headers.get("X-API-KEY")))
        if "redirect" in self.path:
            self.send_response(302)
            self.send_header("Location", "/stolen")
            self.end_headers()
            return
        size = LIMIT * 20 if "big" in self.path else LIMIT - 10
        self.send_response(200)
        self.end_headers()
        try:
            self.wfile.write(b'"' + b"x" * (size - 2) + b'"')
        except OSError:
            pass   # the client hung up

    def log_message(self, *args):
        pass


def _epc(port, pins=None):
    scheme = "https" if pins else "http"
    return engenius.EpcClient(f"{scheme}://127.0.0.1:{port}", "a@example.com", "p", pins=pins)


class _Pins:
    def https_handler(self):
        return urllib.request.HTTPSHandler()


class Clients(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Server)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        _Server.seen = []
        base = f"http://127.0.0.1:{self.srv.server_port}"
        api = controller_api.Controller("https://x", "default", api_key="secret")
        restconf = cisco.Restconf("x", "u", "secret", _Pins())
        rest = routeros.Rest("x", 443, "u", "secret", _Pins())
        api.base = base
        rest.connect = lambda: http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        restconf.base = base + "/"
        epc = _epc(self.srv.server_port)
        epc.token = "secret"
        rtl = rtlplayground_client.Client("127.0.0.1", self.srv.server_port)
        self.clients = {"engenius": lambda p: epc.get("/" + p), "rtlplayground": lambda p: rtl.get_json("/" + p), "controller": lambda p: api._request("GET", "/" + p), "restconf": restconf.get,
                        "routeros": lambda p: rest("GET", "/" + p)}

    def test_an_answer_over_the_limit_is_no_answer(self):
        with mock.patch("webread.MAX_ANSWER", LIMIT):
            for name, get in self.clients.items():
                with self.subTest(name):
                    self.assertEqual(len(get("fits")), LIMIT - 12)
                    with self.assertRaisesRegex(OSError, "answer over"):
                        get("big")

    def test_a_redirect_is_not_followed(self):
        del self.clients["rtlplayground"]   # http.client, which follows none
        for name, get in self.clients.items():
            with self.subTest(name):
                with self.assertRaises((urllib.error.HTTPError, routeros.Refused)) as caught:
                    get("redirect")
                self.assertIn("302", str(caught.exception))
                if isinstance(caught.exception, urllib.error.HTTPError):
                    caught.exception.close()
        self.assertEqual([p for p, _ in _Server.seen if "stolen" in p], [])
        self.assertEqual(len(_Server.seen), 4)


class Drip(unittest.TestCase):
    """A switch's web page that comes a byte at a time and never ends, in the head of the answer or after it."""

    def serve(self, first):
        srv, stop = socket.create_server(("127.0.0.1", 0)), threading.Event()
        self.addCleanup(srv.close)
        self.addCleanup(stop.set)

        def answer():
            conn, _ = srv.accept()
            with conn, contextlib.suppress(OSError):
                conn.recv(65536)
                conn.sendall(first)
                while not stop.wait(0.05):
                    conn.sendall(b"x")
        threading.Thread(target=answer, daemon=True).start()
        return srv.getsockname()[1]

    def test_it_ends_at_the_deadline(self):
        for first in (b"HTTP/1.1 200 OK\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n", b"HTTP/1.1 200 OK\r\nX: "):
            for name, ask in (("horaco", lambda p: horaco.Web("127.0.0.1", p, "u", "p").get("info.cgi")),
                              ("tplink", lambda p: tplink.Web("127.0.0.1", p, "u", "p")._request("GET", "/")),
                              ("engenius", lambda p: _epc(p).login()),
                              ("rtlplayground", lambda p: rtlplayground_client.Client("127.0.0.1", p).get_json("/ports.json")),
                              ("rtlplayground login", lambda p: rtlplayground_client.Client("127.0.0.1", p).login()),
                              ("swos", lambda p: swos.Api("127.0.0.1", p, "u", "p")._once("GET", "/", None))):
                with self.subTest(name, first=first), mock.patch.object(webread, "ANSWER_TIME", 0.5):
                    began = time.monotonic()
                    with self.assertRaisesRegex(webread.AnswerTooSlow, "not complete after 0.5 s"):
                        ask(self.serve(first))
                    self.assertLess(time.monotonic() - began, 5)


class WholeRead(unittest.TestCase):
    """What an answer gets of the time of the read it is part of (in_time(), left())."""

    def test_an_answer_has_what_is_left_of_its_read(self):
        self.assertIsNone(webread.left(None))                             # no such read: ANSWER_TIME, as before
        self.assertEqual(webread.left(time.monotonic() + 1000), webread.ANSWER_TIME)
        self.assertAlmostEqual(webread.left(time.monotonic() + 7), 7, delta=0.2)
        with self.assertRaisesRegex(webread.AnswerTooSlow, f"read not complete after {webread.READ_TIME} s"):
            webread.left(time.monotonic())


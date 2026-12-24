"""What the clients of the controller's API, RESTCONF and RouterOS do with an endless answer and with a redirect
(agent/webread.py). A real server on 127.0.0.1; plain HTTP, as the limits do not depend on TLS."""
import http.server
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import cisco
import controller_api
import routeros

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
        api.base = rest.base = base
        restconf.base = base + "/"
        self.clients = {"controller": lambda p: api._request("GET", "/" + p), "restconf": restconf.get,
                        "routeros": lambda p: rest("GET", "/" + p)}

    def test_an_answer_over_the_limit_is_no_answer(self):
        with mock.patch("webread.MAX_ANSWER", LIMIT):
            for name, get in self.clients.items():
                with self.subTest(name):
                    self.assertEqual(len(get("fits")), LIMIT - 12)
                    with self.assertRaisesRegex(OSError, "answer over"):
                        get("big")

    def test_a_redirect_is_not_followed(self):
        for name, get in self.clients.items():
            with self.subTest(name):
                with self.assertRaises((urllib.error.HTTPError, routeros.Refused)) as caught:
                    get("redirect")
                self.assertIn("302", str(caught.exception))
                if isinstance(caught.exception, urllib.error.HTTPError):
                    caught.exception.close()
        self.assertEqual([p for p, _ in _Server.seen if "stolen" in p], [])
        self.assertEqual(len(_Server.seen), 3)

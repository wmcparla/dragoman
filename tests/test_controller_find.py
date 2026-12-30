"""Finding a controller's web interface (controller_api.find), over real TLS."""
import http.server
import json
import ssl
import tempfile
import threading
import unittest
from unittest import mock

import tests.util  # noqa: F401
import controller_api
from tests.test_pin import self_signed


class Find(unittest.TestCase):
    def serve(self, answers):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append((self.path, self.headers.get("X-API-KEY"), self.headers.get("Cookie")))
                body = answers.get(self.path)
                self.send_response(200 if body is not None else 404)
                self.end_headers()
                self.wfile.write((body if isinstance(body, str) else json.dumps(body)).encode())

            def log_message(self, *a):
                pass
        asked = self.asked = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*self_signed(tmp.name, "c")[:2])
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def find(self, answers):
        port = self.serve(answers)
        with mock.patch.object(controller_api, "WEB", ((1, "/api/system"), (port, "/api/system"), (port, "/status"))):
            return port, controller_api.find("127.0.0.1", timeout=3)

    def test_a_console_says_its_name(self):
        port, (url, console, name, digest) = self.find({"/api/system": {"hardware": {"shortname": "UDMPRO"}, "name": "Office"}})
        self.assertEqual((url, console, name, len(digest)), (f"https://127.0.0.1:{port}", True, "Office", 64))
        self.assertEqual(self.asked, [("/api/system", None, None)])

    def test_a_self_hosted_one_says_its_version(self):
        port, (url, console, name, digest) = self.find({"/api/system": {"meta": {"rc": "error"}}, "/status": {"meta": {"rc": "ok", "server_version": "10.6.109"}}})
        self.assertEqual((url, console, name), (f"https://127.0.0.1:{port}", False, "UniFi Network 10.6.109"))

    def test_anything_else_is_none(self):
        for answers in ({"/api/system": "<html>", "/status": "<html>"}, {"/api/system": [], "/status": {"meta": "x"}}, {}):
            self.assertIsNone(self.find(answers)[1])


if __name__ == "__main__":
    unittest.main()

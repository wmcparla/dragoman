"""Trust on first use for the switch's TLS certificate and SSH host key (agent/pin.py, docs/cisco.md "Identity
pinning"). Real servers on 127.0.0.1: an asyncssh server and an HTTPS server with a self-signed certificate."""
import datetime
import getpass
import http.server
import json
import os
import ssl
import tempfile
import threading
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import asyncssh
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import cisco
import pin
from tests.test_cmdssh import Loop


class _Recording(asyncssh.SSHServer):
    passwords = []

    def begin_auth(self, username):
        return True

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        _Recording.passwords.append(password)
        return True


class RefusedTest(unittest.TestCase):
    def test_a_refusal_is_reported_until_the_pinned_identity_returns(self):
        with tempfile.TemporaryDirectory() as d:
            pins = pin.Pins(d, repin=False)
            pins.check("tls x:443", "aa", "aa")
            with self.assertRaises(pin.PinMismatch), self.assertLogs("dragoman.pin", "ERROR"):
                pins.check("tls x:443", "bb", "bb")
            self.assertEqual(pins.refused(), ["tls x:443"])   # the health check fails on it
            pins.check("tls x:443", "aa", "aa")
            self.assertEqual(pins.refused(), [])


class SSHPinTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.loop = Loop()
        _Recording.passwords = []
        self.key = asyncssh.generate_private_key("ssh-ed25519")
        async def listen():
            return await asyncssh.listen("127.0.0.1", 0, server_host_keys=[self.key], server_factory=_Recording)
        self.server = self.loop.run(listen())
        self.port = self.server.sockets[0].getsockname()[1]

    def tearDown(self):
        async def close():   # on the server's own loop: asyncio servers are not thread-safe
            self.server.close()
            await self.server.wait_closed()
        self.loop.run(close())
        self.loop.close()
        self.tmp.cleanup()

    def connect(self, pins):
        async def go():
            async with pins.ssh("127.0.0.1", self.port, username="admin", password="pw", client_keys=None):
                return True
        return self.loop.run(go())

    def stored(self):
        with open(os.path.join(self.tmp.name, "pins.json")) as fh:
            return json.load(fh)

    def test_first_use_pins_and_later_connections_check(self):
        with self.assertLogs("dragoman.pin", "INFO") as logs:
            self.assertTrue(self.connect(pin.Pins(self.tmp.name, repin=False)))
        self.assertIn("pinned SHA256:", "\n".join(logs.output))
        ident = f"ssh 127.0.0.1:{self.port}"
        self.assertEqual(self.stored()[ident]["value"], self.key.export_public_key("openssh").decode().strip())
        self.assertEqual(oct(os.stat(os.path.join(self.tmp.name, "pins.json")).st_mode & 0o777), "0o600")
        self.assertTrue(self.connect(pin.Pins(self.tmp.name, repin=False)))   # a restarted agent: checked, fine

    def test_a_user_without_a_name_can_log_in(self):
        """A container run as 99:100 (Unraid) or 1026:100 (a Synology): no such user in the image, and no name in the environment."""
        bare = {k: v for k, v in os.environ.items() if k not in ("LOGNAME", "USER", "LNAME", "USERNAME")}
        with mock.patch.dict(os.environ, bare, clear=True), mock.patch("pwd.getpwuid", side_effect=KeyError("uid not found")):
            with self.assertRaises((KeyError, OSError)):
                getpass.getuser()
            self.assertTrue(self.connect(pin.Pins(self.tmp.name, repin=False)))
        self.assertEqual(_Recording.passwords, ["pw"])

    def test_other_host_key_is_refused_before_any_password(self):
        other = asyncssh.generate_private_key("ssh-ed25519").export_public_key("openssh").decode().strip()
        ident = f"ssh 127.0.0.1:{self.port}"
        with open(os.path.join(self.tmp.name, "pins.json"), "w") as fh:
            json.dump({ident: {"value": other, "fingerprint": "SHA256:old", "pinned": "earlier"}}, fh)
        with self.assertLogs("dragoman.pin", "ERROR") as logs:
            with self.assertRaises(pin.PinMismatch):
                self.connect(pin.Pins(self.tmp.name, repin=False))
        self.assertIn("REFUSED", "\n".join(logs.output))
        self.assertEqual(_Recording.passwords, [])
        self.assertEqual(self.stored()[ident]["value"], other)   # the pin is not touched

    def test_repin_replaces_the_key_once(self):
        other = asyncssh.generate_private_key("ssh-ed25519").export_public_key("openssh").decode().strip()
        ident = f"ssh 127.0.0.1:{self.port}"
        with open(os.path.join(self.tmp.name, "pins.json"), "w") as fh:
            json.dump({ident: {"value": other, "fingerprint": "SHA256:old", "pinned": "earlier"}}, fh)
        pins = pin.Pins(self.tmp.name, repin=True)
        with self.assertLogs("dragoman.pin", "WARNING") as logs:
            self.assertTrue(self.connect(pins))
        self.assertIn("RE-PINNED", "\n".join(logs.output))
        self.assertIn("replacing SHA256:old", "\n".join(logs.output))
        self.assertEqual(self.stored()[ident]["value"], self.key.export_public_key("openssh").decode().strip())
        self.assertTrue(self.connect(pins))   # now checked against the new pin

    def test_unreadable_pin_file_does_not_mean_trust_anything(self):
        with open(os.path.join(self.tmp.name, "pins.json"), "w") as fh:
            fh.write("{broken")
        with self.assertRaises(RuntimeError):
            pin.Pins(self.tmp.name, repin=False)


def self_signed(path_dir, name):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    cpath, kpath = os.path.join(path_dir, f"{name}.crt"), os.path.join(path_dir, f"{name}.key")
    with open(cpath, "wb") as fh:
        fh.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(kpath, "wb") as fh:
        fh.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                   serialization.NoEncryption()))
    return cpath, kpath


class _Handler(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        _Handler.seen.append(self.headers.get("Authorization"))
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class _Quiet(http.server.HTTPServer):
    def handle_error(self, request, client_address):
        pass   # the refused client hangs up after the handshake


class TLSPinTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        _Handler.seen = []
        self.httpd = _Quiet(("127.0.0.1", 0), _Handler)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(*self_signed(self.tmp.name, "switch-a"))
        self.httpd.socket = self.ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def rc(self, repin=False):
        return cisco.Restconf(f"127.0.0.1:{self.port}", "admin", "pw", pin.Pins(self.tmp.name, repin=repin))

    def test_first_use_pins_then_checks(self):
        self.assertEqual(self.rc().get("x"), {"ok": True})
        self.assertEqual(self.rc().get("x"), {"ok": True})
        with open(os.path.join(self.tmp.name, "pins.json")) as fh:
            self.assertIn(f"tls 127.0.0.1:{self.port}", json.load(fh))

    def test_new_certificate_is_refused_before_the_password_is_sent(self):
        self.rc().get("x")
        self.ctx.load_cert_chain(*self_signed(self.tmp.name, "switch-b"))   # the same address, another certificate
        _Handler.seen = []
        with self.assertLogs("dragoman.pin", "ERROR") as logs:
            with self.assertRaises(OSError) as err:
                self.rc().get("x")
        self.assertIsInstance(getattr(err.exception, "reason", err.exception), pin.PinMismatch)
        self.assertIn("REFUSED", "\n".join(logs.output))
        self.assertEqual(_Handler.seen, [])
        with self.assertLogs("dragoman.pin", "WARNING"):
            self.assertEqual(self.rc(repin=True).get("x"), {"ok": True})   # CISCO_REPIN=1 accepts the new one
        self.assertEqual(self.rc().get("x"), {"ok": True})


if __name__ == "__main__":
    unittest.main()


class SmallPacketTest(unittest.TestCase):
    def test_a_switch_that_opens_a_channel_with_128_byte_packets_is_accepted(self):
        # Found on a real SG300 (and read on a 3750G): it answers the channel open with a maximum packet size of 128
        # bytes, which asyncssh refuses ("Invalid maximum packet size") below 1 KiB and OpenSSH accepts.
        # The limit is lowered by agent/sg300.py when that backend is loaded, and by no other module.
        import asyncssh.connection
        import sg300  # noqa: F401
        self.assertLessEqual(asyncssh.connection._MIN_ACCEPTED_MAX_PKTSIZE, 128)


class ReconnectGapTest(unittest.TestCase):
    """The SG300 answers a connection that follows the last one too closely with the plain text "Protocol mismatch."
    (found 2026-12-29: about one connect in twenty, none in thirty connects 3 s apart). asyncssh reads the text as a
    packet length and fails with "Max packet size exceeded", before any login."""

    def setUp(self):
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pins = pin.Pins(self.tmp.name)
        self.now = [1000.0]
        self.slept = []

        async def sleep(seconds):
            self.slept.append(seconds)
            self.now[0] += seconds

        self.patches = [mock.patch.object(pin, "_monotonic", lambda: self.now[0]),
                        mock.patch.object(pin.asyncio, "sleep", sleep)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    class Conn:
        def close(self):
            pass

        async def wait_closed(self):
            pass

        def get_server_host_key(self):
            raise AssertionError("pinned already")

    def open(self, outcomes):
        """Run one pinned connect against asyncssh.connect() answering `outcomes` in turn; (result, calls)."""
        from unittest import mock
        calls = []

        async def connect(*args, **kw):
            calls.append(self.now[0])
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        # A pinned identity, so the connection is not asked for its key.
        self.pins.pins["ssh sw:22"] = {"value": "ssh-ed25519 AAAA", "fingerprint": "x", "pinned": "now"}
        with mock.patch.object(pin.asyncssh, "connect", connect), \
                mock.patch.object(pin.asyncssh, "import_public_key", lambda k: object()):
            import asyncio
            try:
                return asyncio.run(self.pins.ssh("sw", 22)._open()), calls
            except Exception as exc:        # noqa: BLE001 - the test reads what was raised
                return exc, calls

    def test_a_connect_that_gets_text_back_is_tried_again(self):
        self.pins.ssh_retries = 3
        conn = self.Conn()
        got, calls = self.open([asyncssh.ProtocolError("Max packet size exceeded"), conn])
        self.assertIs(got, conn)
        self.assertEqual(len(calls), 2)

    def test_the_retries_end_and_the_error_is_raised(self):
        self.pins.ssh_retries = 2
        err = asyncssh.ProtocolError("Max packet size exceeded")
        got, calls = self.open([err, err, err])
        self.assertIsInstance(got, asyncssh.ProtocolError)
        self.assertEqual(len(calls), 3)

    def test_no_retries_by_default(self):
        got, calls = self.open([asyncssh.ProtocolError("Max packet size exceeded"), self.Conn()])
        self.assertIsInstance(got, asyncssh.ProtocolError)
        self.assertEqual(len(calls), 1)

    def test_another_protocol_error_is_not_retried(self):
        self.pins.ssh_retries = 3
        got, calls = self.open([asyncssh.ProtocolError("Bad packet"), self.Conn()])
        self.assertIsInstance(got, asyncssh.ProtocolError)
        self.assertEqual(len(calls), 1)

    def test_two_connections_are_a_gap_apart(self):
        self.pins.ssh_gap = 3.0
        _, calls = self.open([self.Conn()])
        self.assertEqual(self.slept, [])            # the first one waits for nothing
        self.now[0] += 1.0                           # a second connection, one second after the first
        _, calls2 = self.open([self.Conn()])
        self.assertAlmostEqual(calls2[0] - calls[0], 3.0, places=3)

    def test_a_connection_that_follows_after_the_gap_does_not_wait(self):
        self.pins.ssh_gap = 3.0
        self.open([self.Conn()])
        self.now[0] += 10.0
        self.slept.clear()
        self.open([self.Conn()])
        self.assertEqual(self.slept, [])

    def test_the_sg300_backend_asks_for_the_gap_and_the_retries(self):
        import sg300
        self.assertGreaterEqual(sg300.PRODUCTION_SSH_GAP, 3.0)
        self.assertEqual(sg300.SSH_GAP, 0.0, "tests.util turns the gap off for the emulator")
        self.assertGreaterEqual(sg300.SSH_RETRIES, 1)

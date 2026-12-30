"""How the agent reads the answers of the web services it asks: the controller's API, RESTCONF, RouterOS's REST,
EnGenius's EPC, and the web pages of SwOS Lite, TP-Link Easy Smart, Zyxel GS1200, Netgear GS308Ev4, Horaco, Cisco SG200 and RTLPlayground switches (plain HTTP).

The HTTPS ones are trusted peers (a checked or pinned certificate), and still: an answer is read up to a limit, so one that never
ends cannot fill the memory, one that comes a byte at a time cannot hold the agent (deadline(), within()), nor can a read made of
many slow answers (in_time(), left()), and a redirect is an error, as urllib would send the login on to wherever it points.
"""

import contextlib
import functools
import http.client
import socket
import threading
import time
import urllib.request

MAX_ANSWER = 32 * 1024 * 1024   # bytes; the largest real one, a busy controller's device list, is a few MB
ANSWER_TIME = 60                # seconds for a whole answer of a switch's web page
READ_TIME = 120                 # seconds for all the answers of one read, where their number is the switch's to say
MAX_ERROR = 64 * 1024           # of an error's body, which is only read for its message


class AnswerTooBig(OSError):
    """An answer over MAX_ANSWER; to the callers, no answer."""


class AnswerTooSlow(OSError):
    """An answer that was not complete in time."""


@contextlib.contextmanager
def within(socks, seconds=None):
    """End the connections in `socks` when what is done with them takes longer than `seconds` (ANSWER_TIME). The timeout of a
    connection counts from the last byte only."""
    seconds, late = seconds or ANSWER_TIME, threading.Event()

    def cut():
        late.set()
        for sock in socks:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
    timer = threading.Timer(seconds, cut)
    timer.daemon = True
    timer.start()
    try:
        yield
    except (OSError, http.client.HTTPException):
        if not late.is_set():
            raise
    finally:
        timer.cancel()
    if late.is_set():
        raise AnswerTooSlow(f"answer not complete after {seconds} s")


@contextlib.contextmanager
def deadline(conn, seconds=None):
    """Connect the http.client connection `conn`, with within() for what is done with it."""
    conn.connect()
    with within([conn.sock], seconds):   # the connection lets go of its socket once an answer without a length begins
        yield


def in_time(read):
    """A backend's method whose requests, taken together, have READ_TIME seconds: its client gives each one left(self.end)."""
    @functools.wraps(read)
    def run(self, *args):
        if self.client.end:         # part of a longer read
            return read(self, *args)
        self.client.end = time.monotonic() + READ_TIME
        try:
            return read(self, *args)
        except AnswerTooSlow:
            if time.monotonic() < self.client.end:
                raise
            raise AnswerTooSlow(f"read not complete after {READ_TIME} s") from None   # not the answer it ended in
        finally:
            self.client.end = None
    return run


def left(end):
    """The seconds, for deadline() and within(), that the next answer of a read may take which must be over at `end`
    (time.monotonic(); None outside in_time()). AnswerTooSlow once that time is past."""
    if end is None:
        return None
    seconds = end - time.monotonic()
    if seconds <= 0:
        raise AnswerTooSlow(f"read not complete after {READ_TIME} s")
    return min(max(round(seconds, 1), 0.1), ANSWER_TIME)


def watched(handler, socks):
    """The urllib `handler` (HTTP or HTTPS), which puts the socket of every connection it makes in `socks`: for within(), as
    urllib keeps its connections to itself."""
    do_open = handler.do_open

    def watching(http_class, req, **kwargs):
        def connection(*args, **more):
            conn = http_class(*args, **more)
            connect = conn.connect

            def connected():
                connect()
                socks.append(conn.sock)
            conn.connect = connected
            return conn
        return do_open(connection, req, **kwargs)
    handler.do_open = watching
    return handler


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None   # urllib then raises HTTPError with the 30x


def read(response, limit=None):
    """The whole body, or AnswerTooBig when it is over `limit` bytes (MAX_ANSWER)."""
    limit = limit or MAX_ANSWER
    body = response.read(limit + 1)
    if len(body) > limit:
        raise AnswerTooBig(f"answer over {limit} bytes")
    return body

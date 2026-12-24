"""How the agent reads the answers of the web services it asks: the controller's API, RESTCONF, RouterOS's REST, and
the web pages of SwOS Lite, TP-Link Easy Smart and Horaco switches (plain HTTP, all they offer).

The HTTPS ones are trusted peers (a checked or pinned certificate), and still: an answer is read up to a limit, so one that never
ends cannot fill the memory, and a redirect is an error, as urllib would send the login on to wherever it points.
"""

import urllib.request

MAX_ANSWER = 32 * 1024 * 1024   # bytes; the largest real one, a busy controller's device list, is a few MB
MAX_ERROR = 64 * 1024           # of an error's body, which is only read for its message


class AnswerTooBig(OSError):
    """An answer over MAX_ANSWER; to the callers, no answer."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None   # urllib then raises HTTPError with the 30x


def read(response):
    """The whole body, or AnswerTooBig."""
    body = response.read(MAX_ANSWER + 1)
    if len(body) > MAX_ANSWER:
        raise AnswerTooBig(f"answer over {MAX_ANSWER} bytes")
    return body

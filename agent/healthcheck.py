#!/usr/bin/env python3
"""The image's HEALTHCHECK (docs/deploy.md, "Health"): healthy while the agent's inform loop runs and its switch is
served.

The loop writes STATE_DIR/heartbeat once per inform cycle (dragoman.beat), whatever the controller answers. This
fails (exit 1) when the file is missing or older than HEARTBEAT_MAX_AGE seconds (default 300): the loop is stuck or
the agent never got past its start; and when the heartbeat names a problem with the switch behind the agent (out of
reach for longer than CISCO_STALE_MAX, its pinned identity refused). A controller that does not answer leaves the
container healthy; the printed line (shown by `docker inspect`) says how the last inform went and when one was last
answered. With a web page (WEB_PORT) and no switch chosen yet there is no loop: healthy while the page answers.
"""

import json
import os
import socket
import sys
import time

import envfile


def main():
    state = os.environ.get("STATE_DIR", "/state")
    path = os.path.join(state, "heartbeat")
    port = os.environ.get("WEB_PORT")
    if port and not envfile.chosen(os.environ):
        try:
            socket.create_connection(("127.0.0.1", int(port)), 5).close()
        except (OSError, ValueError, OverflowError) as exc:
            print(f"waiting for setup, and the web page does not answer ({exc.__class__.__name__})")
            return 1
        print(f"waiting for setup on the web page, port {port}")
        return 0
    # A process of its own, so the agent's settings file is read here too.
    in_file = envfile.read(os.path.join(state, envfile.NAME))[0].get("HEARTBEAT_MAX_AGE")
    try:
        max_age = int(os.environ.get("HEARTBEAT_MAX_AGE") or in_file or "300")
    except ValueError:
        max_age = 300
    now = time.time()
    try:
        age = now - os.stat(path).st_mtime
        with open(path) as fh:
            beat = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"no heartbeat ({exc.__class__.__name__}: {path})")
        return 1
    last = beat.get("last_answered")
    answered = f"{int(now - last)} s ago" if isinstance(last, int) else "never"
    problem = beat.get("problem")
    print(f"loop {int(age)} s ago, last inform {beat.get('inform')}, last answered {answered}"
          + (f"; PROBLEM: {problem}" if problem else ""))
    return 0 if age <= max_age and not problem else 1


if __name__ == "__main__":
    sys.exit(main())

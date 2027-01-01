#!/usr/bin/env python3
"""What the image starts. Without WEB_PORT it becomes the agent (dragoman.py), and nothing is different from starting that.

With WEB_PORT it serves the web page (web.py, docs/web.md) and runs the agent as a child: it prints what the agent prints and keeps
the last of it for the page, starts the agent again when it ends or when the page asks for it, and passes a stop on. As long as no
switch is chosen it waits for setup on the page.
"""

import collections
import os
import signal
import subprocess
import sys
import threading
import time

import envfile
import settings

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = [sys.executable, os.path.join(HERE, "dragoman.py")]
KEEP = 2000                  # lines of the log
LINE_MAX = 4000              # bytes of one line that are kept
FIRST, MOST = 5, 300         # seconds before the agent is started again, doubling
SETTLED = 600                # seconds after which a run counts as a good one
TRIES = 5                    # starts that end at a wrong setting; some switches lock a login that is refused again and again
GRACE = 8                    # seconds the agent gets to stop; docker stop waits ten


class Supervisor:
    """`base` is the container's own environment: the agent gets it as it is, and reads the settings file itself."""

    def __init__(self, base, command=None, tick=0.3):
        self.base, self.command, self.tick = dict(base), command or AGENT, tick
        self.lines = collections.deque(maxlen=KEEP)
        self.state, self.since, self.code, self.next = "starting", time.time(), None, None
        self.errors = []             # what the settings check said in the last run
        self._again = self._stop = False
        self._once = {}

    # --- for the page (any thread) ---
    def chosen(self):
        return envfile.chosen(self.base)

    def restart(self, once=None):
        """Start the agent anew, this once with these settings as well."""
        self._once = dict(once or {})
        self._again = True

    def stop(self, *_):
        """The signal handler, so it only leaves a note."""
        self._stop = True

    def say(self, text):
        print(f"web: {text}", flush=True)
        self.lines.append(f"web: {text}")

    # --- the loop ---
    def _set(self, state):
        if state != self.state:
            self.state, self.since = state, time.time()

    def _copy(self, pipe):
        for raw in iter(lambda: pipe.readline(65536), b""):
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            self.lines.append(line[:LINE_MAX])
            if line.startswith("settings: error: "):
                self.errors.append(line.removeprefix("settings: error: ")[:LINE_MAX])
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except (OSError, ValueError):       # nobody reads it any more; the agent must not stop for that
                pass
        pipe.close()

    def _end(self, child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(GRACE)
            except subprocess.TimeoutExpired:
                child.kill()
        return child.wait()

    def _run(self):
        """One run of the agent; its exit code, or None when it was ended for a restart."""
        self._again, once, self._once, self.errors = False, self._once, {}, []
        child = subprocess.Popen(self.command, env={**self.base, **once}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self._set("running")
        reader = threading.Thread(target=self._copy, args=(child.stdout,), daemon=True)
        reader.start()
        while child.poll() is None and not self._stop and not self._again:
            time.sleep(self.tick)
        asked = child.poll() is None
        code = self._end(child)
        reader.join(5)
        return None if asked and not self._stop else code

    def _wait(self, seconds):
        """Until then, a restart or a stop; for ever with None."""
        end = None if seconds is None else time.monotonic() + seconds
        while not self._stop and not self._again and (end is None or time.monotonic() < end):
            time.sleep(self.tick)

    def run(self):
        """Until the container is stopped; the exit code."""
        delay, wrong, code = FIRST, 0, 0
        while not self._stop:
            if not self.chosen():
                self._set("setup")
                self._wait(None)
                self._again, delay, wrong = False, FIRST, 0
                continue
            started = time.monotonic()
            code = self._run()
            if self._stop:
                break
            if code is None:             # the page asked
                delay, wrong = FIRST, 0
                continue
            if time.monotonic() - started > SETTLED:
                delay, wrong = FIRST, 0
            self.code, wrong = code, wrong + 1 if code == settings.EX_CONFIG else 0
            if wrong >= TRIES:
                self._set("stopped")
                self.say("the agent ended at its settings again and again; it waits for a restart from the web page")
                self._wait(None)
                delay, wrong = FIRST, 0
                continue
            self._set("waiting")
            self.next = time.time() + delay
            self.say(f"the agent ended with exit code {code}; started again in {delay} s")
            self._wait(delay)
            self.next, delay = None, min(delay * 2, MOST)
            if self._again:
                delay, wrong = FIRST, 0
        return code if code and code > 0 else 0


def main():
    env = dict(os.environ)
    if not env.get("WEB_PORT"):
        os.execv(AGENT[0], AGENT)        # the same process: the same signals and exit codes as ever
    for name in ("WEB_PORT", "WEB_HOSTS"):
        try:
            if env.get(name):
                settings.BY_NAME[name].check(env[name])
        except ValueError as exc:
            print(f"settings: error: {name}={env[name]!r}: {exc}", file=sys.stderr)
            return settings.EX_CONFIG
    os.umask(0o077)
    problem = settings.check_state_dir(env.get("STATE_DIR") or "/state")
    if problem:
        print(f"settings: error: {problem}", file=sys.stderr)
        return settings.EX_CONFIG
    import web
    supervisor = Supervisor(env)
    signal.signal(signal.SIGTERM, supervisor.stop)
    signal.signal(signal.SIGINT, supervisor.stop)
    try:
        web.start(supervisor, int(env["WEB_PORT"]))
    except OSError as exc:
        if not supervisor.chosen():
            print(f"web: port {env['WEB_PORT']} cannot be opened ({exc})", file=sys.stderr)
            return 1
        supervisor.say(f"no web page: port {env['WEB_PORT']} cannot be opened ({exc})")
    return supervisor.run()


if __name__ == "__main__":
    sys.exit(main())

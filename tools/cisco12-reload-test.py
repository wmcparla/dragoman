#!/usr/bin/env python3
"""Prove the 3750's dead-man timer (`reload in N`) on the real switch, through the agent's own code.

Run it from the checkout, with the serial console attached. It uses the agent's SSH session and the agent's own
`schedule_reload` (agent/cisco12_cli.py), so what it proves is what a push does. The questions IOS 12.2 asks after
`reload in` were taken from Cisco's documentation and were never captured on this switch: this prints them.

  arm    1. refuses if a reload is already scheduled (`show reload`);
         2. refuses if the running config differs from the startup config (the switch's own self-signed certificate
            block is left out of the comparison): the revert of a push is a reload into
            the STARTUP config, which would throw the difference away. Save it on the console first (`write memory`;
            the agent never saves). Only the number of differing lines and their first words are printed: the
            configs hold password hashes;
         3. arms a 5-minute reload with the agent's `schedule_reload` and prints everything the switch said;
         4. checks `show reload` says it is scheduled;
         5. ALWAYS cancels it (`reload cancel`, as the agent's `_cancel_reload` does) and checks that `show reload`
            says no reload is scheduled. If the first session broke it cancels over a new one.
         NOTHING IS CHANGED and the switch does not reload. If the cancel fails the switch reloads in 5 minutes into
         its startup config: on the console type `reload cancel`.

    python3 tools/cisco12-reload-test.py arm --env ../scratch/secrets/cs3750.env --host 192.0.2.1 --port 2201 \\
        --user dragoman --pins <a pins.json that holds the switch's host key>

Exit status 0 only when the timer was seen scheduled AND was seen cancelled.
"""

import argparse
import asyncio
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))

import cisco12 as c12  # noqa: E402
import cisco12_cli as cli  # noqa: E402
import pin  # noqa: E402

MINUTES = 5
NO_RELOAD = re.compile(r"no reload is scheduled", re.I)
# The comparison of the two configs is the agent's own (agent/cisco12_cli.py): the tool tests what the agent does.
normalise, difference = cli.normalise, cli.difference


async def cancel(switch, sess, say):
    """`reload cancel`, over the session if it still answers, over a new one if not. True when `show reload` then
    says that no reload is scheduled."""
    for attempt in (1, 2):
        conn = None
        try:
            if attempt == 2:
                say("the first session no longer answers: cancelling over a new one")
                conn, sess = await switch._session()
            r = await sess.run("reload cancel")
            say(f"reload cancel said: {cli.clean(r.output).strip()!r}" + (f"  ERRORS {r.errors()}" if r.errors() else ""))
            r = await sess.run("show reload")
            say(f"show reload after the cancel: {cli.clean(r.output).strip()!r}")
            return bool(NO_RELOAD.search(r.output))
        except (OSError, cli.SessionError, asyncio.TimeoutError) as exc:
            say(f"cancel attempt {attempt} failed: {type(exc).__name__}: {exc}")
        finally:
            if conn is not None:
                conn.close()
    return False


async def run_arm(switch, say=print, minutes=MINUTES):
    conn, sess = await switch._session()
    try:
        r = await sess.run("show reload")
        say(f"show reload before: {cli.clean(r.output).strip()!r}")
        if not NO_RELOAD.search(r.output):
            say("REFUSED: a reload is already scheduled (or `show reload` was not understood). Nothing was done.")
            return 1
        running = (await sess.run("show running-config")).output
        startup = (await sess.run("show startup-config")).output
        diff = difference(running, startup)
        if diff:
            first = sorted({line.split()[0] for _, line in diff if line.split()})[:8]
            say(f"REFUSED: the running config differs from the startup config in {len(diff)} lines (first words: "
                f"{', '.join(first)}). A reload would throw them away. On the console: `write memory`, then run this "
                "again. Nothing was done.")
            return 1
        say("precheck: no reload is scheduled and the running config is the startup config")

        scheduled = False
        try:
            seen = await cli.schedule_reload(sess, minutes)
            say("the agent's schedule_reload answered, and the switch said (in order):")
            say("    " + cli.clean(seen).strip().replace("\n", "\n    "))
        except cli.SessionError as exc:
            say(f"schedule_reload RAISED: {exc}")
            say(f"    the end of what the switch sent: {cli.clean(exc.tail)!r}")
            say("    (the reload may be armed anyway: it is cancelled below)")
        try:
            r = await sess.run("show reload")
            say(f"show reload while armed: {cli.clean(r.output).strip()!r}")
            scheduled = not NO_RELOAD.search(r.output) and bool(r.output.strip())
        except (OSError, cli.SessionError, asyncio.TimeoutError) as exc:
            say(f"show reload failed: {type(exc).__name__}: {exc}")

        cancelled = await cancel(switch, sess, say)
        say("")
        say(f"RESULT: scheduled={scheduled} cancelled={cancelled}")
        if not cancelled:
            say("THE RELOAD MAY STILL BE ARMED: on the console type `reload cancel` (it fires in "
                f"{minutes} minutes).")
        return 0 if scheduled and cancelled else 1
    finally:
        conn.close()


def load_env(path):
    env = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip("'\"")
    return env


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("arm",))
    ap.add_argument("--env", required=True, help="an env file with CISCO12_PW")
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=22)
    ap.add_argument("--user", default="dragoman")
    ap.add_argument("--pins", help="a pins.json that holds the switch's SSH host key (else it is pinned on first use)")
    args = ap.parse_args()
    state = tempfile.mkdtemp(prefix="dragoman-cisco12-reload-")
    if args.pins:
        with open(args.pins) as src, open(os.path.join(state, "pins.json"), "w") as dst:
            dst.write(src.read())
    switch = c12.Switch(args.host, args.port, args.user, load_env(args.env)["CISCO12_PW"], pin.Pins(state))
    return asyncio.run(run_arm(switch))


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Prove the SG300's watchdog (`reload in N`) on the real switch, through the agent's own code.

Run it from the checkout, with the serial console attached. It uses the agent's SSH session (agent/sg300.py), so what
it proves is what a push does. The syntax of `reload in N`, `reload cancel` and `show reload` on firmware 1.4.11.4 is
ASSUMED (docs/sg300.md): this finds out.

  probe  READ-ONLY. Nothing is armed and nothing is changed.
         1. asks the switch for help on `reload ?` and `reload in ?`: the `?` is typed WITHOUT Enter, so the switch
            shows the valid words and nothing is executed; the half-typed line is erased and the session closed;
         2. runs `show reload` and prints what it says (or that the switch refused it);
         3. compares the running config with the startup config: the watchdog reloads the switch into the STARTUP
            config, which would throw a difference away. Only the number of differing lines and their first words
            are printed: the configs hold password hashes.

  arm    Run `probe` first. It arms the watchdog the way a push does, sees it, and ALWAYS takes it off:
         1. refuses if a reload is already scheduled (`show reload`) or if the running config differs from the
            startup config (a reload would throw the difference away; save it on the console first);
         2. arms 5 minutes with the agent's own `_arm()` (`reload in 5`, the question "Do you want to continue?" is
            answered `y`) and prints everything the switch said;
         3. reads `show reload` in a new session: it must say something is scheduled;
         4. takes it off with the agent's own `_disarm()` (`reload cancel`), and if `show reload` still says it is
            scheduled cancels once more over a new session;
         5. reads `show reload` again: "Scheduled-reload is not configured." is the pass.
         NOTHING IS CHANGED and the switch does not reload. If the cancel fails the switch reloads in 5 minutes into
         its startup config: on the console type `reload cancel`. Exit status 0 only when the watchdog was seen
         scheduled AND seen cancelled.

    python3 tools/sg300-reload-test.py arm --env ../scratch/secrets/sg300.env --host 192.0.2.1 --port 2202 \\
        --user dragoman --pins <a pins.json that holds the switch's host key>
"""

import argparse
import asyncio
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))

import sg300  # noqa: E402

# The comparison of the two configs is the agent's own (agent/sg300.py): the tool tests what the agent does.
normalise, difference = sg300.normalise, sg300.difference


async def idle_read(cli, seconds):
    """Whatever the switch sends until it has been quiet for `seconds`."""
    got = ""
    while True:
        try:
            chunk = await asyncio.wait_for(cli.proc.stdout.read(65536), seconds)
        except asyncio.TimeoutError:
            return sg300.clean(got)
        if not chunk:
            return sg300.clean(got)
        got += chunk


async def help_for(cli, words):
    """The switch's help for `words ?`. No Enter is sent: the line is erased again."""
    cli.proc.stdin.write(words + " ?")
    out = await idle_read(cli, 3)
    cli.proc.stdin.write("\x15" + "\x7f" * (len(words) + 4))      # kill the line, then backspaces to be sure
    await idle_read(cli, 1)
    return out


async def run_probe(backend, say=print):
    result = {}

    async def work(cli):
        for words in ("reload", "reload in"):
            result[f"help {words}"] = await help_for(cli, words)
            say(f"--- help for `{words} ?` (typed without Enter):\n{result[f'help {words}'].strip()}\n")
        try:
            result["show reload"] = await cli.run("show reload")
            say(f"--- show reload: {result['show reload'].strip()!r}\n")
        except sg300.CliError as exc:
            result["show reload"] = None
            say(f"--- show reload: REFUSED by the switch: {exc}\n")
        running = await cli.run("show running-config")
        try:
            startup = await cli.run("show startup-config")
        except sg300.CliError as exc:
            say(f"--- show startup-config: REFUSED: {exc}")
            return
        diff = difference(running, startup)
        result["diff"] = diff
        if diff:
            first = sorted({line.split()[0] for _, line in diff if line.split()})[:8]
            say(f"--- running vs startup: {len(diff)} differing lines (first words: {', '.join(first)})")
        else:
            say("--- running vs startup: identical")

    await backend._session(work)
    return result


NOT_CONFIGURED = re.compile(r"not configured", re.I)


def is_scheduled(show_reload):
    """`show reload` said that a reload is waiting: anything but the switch's "Scheduled-reload is not configured." """
    return bool(show_reload and show_reload.strip() and not NOT_CONFIGURED.search(show_reload))


async def show_reload(backend):
    """`show reload` over a session of its own; None when the switch refused it or did not answer."""
    out = []

    async def work(cli):
        out.append(await cli.run("show reload"))
    try:
        await backend._session(work)
    except (OSError, ConnectionError, sg300.CliError, asyncio.TimeoutError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return out[0], None


async def run_arm(backend, say=print):
    log = []
    real_run = sg300.Cli.run

    async def recording(self, command, allow_write=False, ask=None):
        try:
            out = await real_run(self, command, allow_write=allow_write, ask=ask)
        except Exception as exc:          # noqa: BLE001 - recorded, then raised again
            log.append((command, f"RAISED {type(exc).__name__}: {exc}"))
            raise
        log.append((command, out))
        return out

    sg300.Cli.run = recording
    try:
        before, why = await show_reload(backend)
        say(f"show reload before: {before!r}" + (f" ({why})" if why else ""))
        if before is None or is_scheduled(before):
            say("REFUSED: a reload is already scheduled, or `show reload` could not be read. Nothing was done.")
            return 1
        state = {}

        async def configs(cli):
            state["running"] = await cli.run("show running-config")
            state["startup"] = await cli.run("show startup-config")
        await backend._session(configs)
        diff = difference(state["running"], state["startup"])
        if diff:
            first = sorted({line.split()[0] for _, line in diff if line.split()})[:8]
            say(f"REFUSED: the running config differs from the startup config in {len(diff)} lines (first words: "
                f"{', '.join(first)}). A reload would throw them away. On the console: `copy running-config "
                "startup-config`, then run this again. Nothing was done.")
            return 1
        say("precheck: no reload is scheduled and the running config is the startup config")

        scheduled = cancelled = False
        try:
            armed = await asyncio.to_thread(backend._arm)         # the agent's own arming, in a thread of its own
            say(f"the agent's _arm() returned {armed}; the switch said:")
            for command, out in log:
                if command.startswith("reload"):
                    say(f"    {command!r} -> {out!r}")
            during, why = await show_reload(backend)
            say(f"show reload while armed: {during!r}" + (f" ({why})" if why else ""))
            scheduled = is_scheduled(during)
        finally:
            await asyncio.to_thread(backend._disarm, True)         # the agent's own disarming
            for command, out in log:
                if command == "reload cancel":
                    say(f"    {command!r} -> {out!r}")
            after, why = await show_reload(backend)
            say(f"show reload after the cancel: {after!r}" + (f" ({why})" if why else ""))
            if after is None or is_scheduled(after):
                say("still scheduled (or unreadable): cancelling once more over a new session")
                try:
                    await backend._exec(sg300.sg300_cli.config_reload_cancel(), ask="y")
                except (OSError, ConnectionError, sg300.CliError, asyncio.TimeoutError) as exc:
                    say(f"the second cancel failed: {type(exc).__name__}: {exc}")
                after, why = await show_reload(backend)
                say(f"show reload after the second cancel: {after!r}" + (f" ({why})" if why else ""))
            cancelled = after is not None and not is_scheduled(after)
        say("")
        say(f"RESULT: scheduled={scheduled} cancelled={cancelled}")
        if not cancelled:
            say(f"THE RELOAD MAY STILL BE ARMED: on the console type `reload cancel` (it fires in {backend.rollback} minutes).")
        return 0 if scheduled and cancelled else 1
    finally:
        sg300.Cli.run = real_run


def load_env(path):
    env = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip("'\"")
    return env


def make_backend(args):
    env = load_env(args.env)
    state = tempfile.mkdtemp(prefix="dragoman-sg300-reload-")
    if args.pins:
        with open(args.pins) as src, open(os.path.join(state, "pins.json"), "w") as dst:
            dst.write(src.read())
    os.environ.update({"SG300_HOST": args.host, "SG300_PORT": str(args.port), "SG300_USER": args.user,
                       "SG300_PW": env["SG300_PW"], "SG300_ROLLBACK": "5", "STATE_DIR": state})
    if env.get("SG300_ENABLE_PW"):
        os.environ["SG300_ENABLE_PW"] = env["SG300_ENABLE_PW"]
    return sg300.Sg300Backend(state, mac="02:00:00:00:ee:02")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("probe", "arm"))
    ap.add_argument("--env", required=True, help="an env file with SG300_PW")
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=22)
    ap.add_argument("--user", default="dragoman")
    ap.add_argument("--pins", help="a pins.json that holds the switch's SSH host key (else it is pinned on first use)")
    args = ap.parse_args()
    backend = make_backend(args)
    if args.mode == "arm":
        return asyncio.run(run_arm(backend))
    asyncio.run(run_probe(backend))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Write a hardware report for the project, from what the agent kept (facts.py) and three questions (docs/report.md).

    docker exec -it <container> python report.py

It prints the report and a link that opens it as a new issue on GitHub, filled in. It connects to nothing: whoever
runs it reads the report and decides whether to send it.
"""

import json
import os
import re
import sys
import urllib.parse

import facts

ISSUES = "https://github.com/wmcparla/dragoman/issues/new"
LINK_MAX = 7000          # characters; GitHub refuses a link much over 8000
ANSWER_MAX = 600
KINDS = {"GE": "copper", "2P5GE": "2.5G copper", "10GE": "10G copper", "SFP+": "SFP+"}
QUESTIONS = (("controller", "UniFi Network's version, and what it runs on (such as 10.6.109 on a UDM Pro)"),
             ("right", "Do the ports, speeds and clients look right in UniFi? If not, what is wrong"),
             ("odd", "Anything else: what you tried, what did not work, what surprised you"))


def load(state_dir):
    with open(os.path.join(state_dir, facts.NAME)) as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("not a report file")
    return data


def answer(text):
    """What somebody typed, on one line."""
    return re.sub(r"\s+", " ", "".join(c for c in text if c.isprintable() or c.isspace())).strip()[:ANSWER_MAX]


def port_words(ports):
    out = []
    for kind, speed, n in ports:
        out.append(f"{n} x {KINDS.get(kind, kind or 'port')} " + (f"at {speed} Mbit/s" if speed else "without a link"))
    return ", ".join(out) or "none"


def change_lines(f):
    if f.get("changes"):
        return [f"- {kind}: {n} time{'s' if n != 1 else ''}, read back from the switch as right" for kind, n in sorted(f["changes"].items())]
    if not f.get("counts"):
        return ["- not counted for this kind of switch; see the answers below"]
    return ["- none: changes are " + ("on, and none was needed yet" if f.get("applies") else "off")]


def test_lines(test):
    """What the guided test on the web page saw (guided.py), or nothing without one."""
    if not test:
        return []
    words = {"worked": "read back from the switch as right", "skipped": "not tried", "no": "did not arrive on the switch"}
    return ["", "**Guided test on a port without a link:**",
            *(f"- {what}: {words.get(test.get(key), 'not tried')}" for key, what in (("name", "the port's name"), ("vlan", "its VLANs"), ("back", "its VLANs put back; a port without a name keeps the new one" if test.get("left") else "both put back")))]


def write(f, answers, test=None):
    """(title, body) in Markdown. The words from the switch went through facts.clean()."""
    model, firmware = (f.get("switch") or ["", ""])[:2]
    model, firmware = answers.get("model") or model or "(model?)", answers.get("firmware") or firmware or "(firmware?)"
    given = [k for k, yes in f["readings"].items() if yes]
    missing = [k for k, yes in f["readings"].items() if not yes]
    days = f["clean"] / 86400
    lines = [
        f"**Switch:** {model}, firmware {firmware}",
        f"**dragoman:** {f['version']}, `{f['backend']}` backend, shown as `{f['shown_as']}`",
        f"**Switched on:** {', '.join(f'`{o}`' for o in f['options']) or 'nothing (dry run or show only)'}",
        f"**UniFi:** {answers.get('controller') or '(not answered)'}; adopted: {'yes' if f['adopted'] else 'no'}",
        "",
        f"**Ports:** {port_words(f['ports'])}",
        f"**Read from the switch:** {', '.join(given) or 'nothing'}",
        f"**Not seen:** {', '.join(missing) or 'nothing'} (the switch may not have it, or nothing uses it)",
        f"**Running without a problem:** {f'{days:.0f} days' if days >= 2 else f'{days * 24:.0f} hours'}; "
        f"problems before that: {f['problems']}",
        "",
        "**Changes from UniFi that worked:**",
        *change_lines(f),
        *test_lines(test),
        "",
        f"**Looks right in UniFi?** {answers.get('right') or '(not answered)'}",
        "",
        f"**Anything else:** {answers.get('odd') or '(not answered)'}",
        "",
        "*Written by dragoman (docs/report.md).*"]
    # Markdown joins lines that follow each other; two spaces at the end keep them apart.
    return f"Hardware report: {model} on {firmware}, {f['backend']} backend", "\n".join(
        l + "  " if l.startswith("**") else l for l in lines) + "\n"


def link(title, body):
    """The address of a filled-in new issue, or None when it would be too long."""
    url = ISSUES + "?" + urllib.parse.urlencode({"title": title, "body": body}, quote_via=urllib.parse.quote)
    return url if len(url) <= LINK_MAX else None


def questions(f):
    """[(name, words)] to ask: what the switch does not say of itself, and what only its owner knows."""
    return [(name, f"The switch's {name}") for i, name in enumerate(("model", "firmware")) if not (f.get("switch") or ["", ""])[i]] + list(QUESTIONS)


def ask(f):
    out = {}
    print("Press Enter to skip a question. Leave out names, addresses and passwords: the report is public.\n")
    for name, words in questions(f):
        try:
            out[name] = answer(input(f"{words}:\n> "))
        except EOFError:
            break
    return out


def main():
    try:
        f = load(os.environ.get("STATE_DIR") or "/state")
        answers = ask(f) if sys.stdin.isatty() else {}
        title, body = write(f, answers)
    except FileNotFoundError:
        print("Nothing to report yet: the agent has not read a real switch since it started. Look at its log.")
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"The agent's facts cannot be read ({type(exc).__name__}). Restart it, wait a minute and try again.")
        return 1
    url = link(title, body)
    print(f"\n----- the report -----\n{title}\n\n{body}----- end -----\n\nNothing has been sent. Read it first; it will be public.")
    if url:
        print(f"To send it, open this link, change what you like and press Create:\n\n{url}")
    else:
        print(f"It is too long for a link. To send it, copy it into a new issue:\n\n{ISSUES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

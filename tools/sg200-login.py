#!/usr/bin/env python3
"""Make a private SG200 login file using the switch's own English login page (docs/sg200.md).

Only this tool needs Playwright and Chromium. The only requests to the switch are for its public page and
scripts. The browser fills in the form offline. The agent checks the login when it first reads the switch.
"""

import argparse
import getpass
import hashlib
import ipaddress
import json
import os
import sys
import urllib.parse
import warnings

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent"))
import sg200_web as web  # noqa: E402

ORIGIN = "http://sg200.invalid"


def resources(host, port):
    html = web.public(host, port, "/")
    if not all(word in html for word in (b"Cisco", b"nikola_login.html", b"nikola_main2.html")):
        raise ValueError("unexpected login page")
    return {"/": html, **{p: web.public(host, port, p) for p in web.SCRIPTS if p.encode() in html}}


def login_form(pages, user, password):
    from playwright.sync_api import sync_playwright

    form = None

    def respond(route):
        nonlocal form
        request = route.request
        path = request.url.removeprefix(ORIGIN)
        if request.method == "GET" and path in pages:
            return route.fulfill(body=pages[path], content_type="text/html" if path == "/" else "text/javascript")
        if form is None and request.method == "POST" and path == web.LOGIN:
            form = request.post_data
            return route.fulfill(body="<html></html>", content_type="text/html")
        route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            ctx = browser.new_context(offline=True, service_workers="block")
            ctx.route("**/*", respond)
            ctx.route_web_socket("**/*", lambda ws: ws.close())
            page = ctx.new_page()
            page.set_default_timeout(8000)
            page.goto(ORIGIN + "/")
            page.locator('input[name="uname"]').fill(user)
            page.locator('input[name="pwd"]').fill(password)
            page.locator('input[name="pwd"]').press("Enter")
            page.wait_for_url(ORIGIN + web.LOGIN)
        finally:
            browser.close()
    web.login_form(form, user)
    if urllib.parse.parse_qs(form)["pwd2"] == [password]:
        raise ValueError("unexpected plaintext password")
    return form


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", type=ipaddress.IPv4Address)
    parser.add_argument("user")
    parser.add_argument("file", help="a new file outside the repository")
    parser.add_argument("--port", type=int, default=80)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1-65535")
    if not args.user or args.user != args.user.strip():
        parser.error("provide a login name without surrounding spaces")
    if os.path.lexists(args.file):
        parser.error("file already exists, choose a new one")
    if os.environ.get("DEBUG") or os.environ.get("PWDEBUG"):
        parser.error("unset DEBUG and PWDEBUG before handling a password")
    host = str(args.host)
    step = "read the switch's public login page and scripts"
    try:
        pages = resources(host, args.port)
        step = "read a password on the terminal or one line on stdin"
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            secret = getpass.getpass("Switch password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\r\n")
        if not secret:
            raise ValueError("empty password")
        step = "prepare the English login form (check Playwright and Chromium)"
        form = login_form(pages, args.user, secret)
        data = dict(host=host, port=args.port, sha256=hashlib.sha256(pages["/"]).hexdigest(), form=form)
        step = "create a new private login file"
        with os.fdopen(os.open(args.file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
            json.dump(data, out)
            out.write("\n")
    except Exception:   # Playwright errors may contain what it typed
        sys.exit(f"Could not {step}. No login sent to the switch.")
    print("Login file created. Protect it like the password. The agent checks it on the first read.")


if __name__ == "__main__":
    main()
